"""Reserve and settle provider costs in the run or planning journal."""

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from math import inf, isfinite, nextafter
from pathlib import Path
from typing import Literal, Self
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, model_validator

from relay.config import (
    NonemptyStr,
    NonnegativeMoney,
    PriceConfig,
    RelayConfig,
    RoleConfig,
)
from relay.providers.base import (
    Capabilities,
    ChatRequest,
    ChatResponse,
    DefinitivelyUnbilledError,
    Provider,
    Usage,
)
from relay.state.events import append_ledger_record
from relay.state.io import JournalCorruptionError, TrailingTruncation, read_jsonl
from relay.state.models import Count, TaskId

RoleName = Literal["mapper", "architect", "builder", "builder_escalated", "auditor"]
Scope = Literal["plan", "build", "audit"]
Cap = Literal[
    "plan_usd",
    "run_usd",
    "task_usd",
    "attempt_usd",
    "escalated_attempt_usd",
    "audit_usd",
]


def estimate_tokens(text: str) -> int:
    return (len(text.encode("utf-8")) + 2) // 3


def _scope(role: RoleName) -> Scope:
    if role in {"architect", "mapper"}:
        return "plan"
    return "audit" if role == "auditor" else "build"


class _CallAddress(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", frozen=True, validate_default=True
    )

    session_id: NonemptyStr
    role: RoleName
    task: TaskId | None = None
    attempt: PositiveInt | None = None

    @model_validator(mode="after")
    def validate_address(self) -> Self:
        if _scope(self.role) == "plan":
            if self.attempt is not None:
                raise ValueError("Planning calls cannot belong to a build attempt")
        elif self.task is None or self.attempt is None:
            raise ValueError("Build and audit calls require a task and attempt")
        return self

    @property
    def address(self) -> tuple[RoleName, str | None, int | None]:
        return self.role, self.task, self.attempt


class CallSession(_CallAddress):
    """Reuse a session only within one role invocation; create a new one for a retry."""

    session_id: NonemptyStr = Field(default_factory=lambda: uuid4().hex)
    # Records a retry when the first audit ended before anything was dispatched.
    audit_retry: bool = False

    @model_validator(mode="after")
    def validate_retry(self) -> Self:
        if self.audit_retry and self.role != "auditor":
            raise ValueError("Only audit sessions can set audit_retry")
        return self

    @property
    def scope(self) -> Scope:
        return _scope(self.role)


class LedgerRecord(_CallAddress):
    schema_version: Literal[1] = 1
    call_id: NonemptyStr
    status: Literal["pending", "settled"]
    scope: Scope
    reserved_usd: NonnegativeMoney
    local_input_estimate: Count
    input: Count | None = None
    cached_input: Count | None = None
    cache_write: Count | None = None
    output: Count | None = None
    cost_usd: NonnegativeMoney | None = None

    @model_validator(mode="after")
    def validate_record(self) -> Self:
        if self.scope != _scope(self.role):
            raise ValueError("Ledger scope does not match role")
        counts = (self.input, self.cached_input, self.cache_write, self.output)
        if self.status == "pending":
            if self.cost_usd is not None or any(count is not None for count in counts):
                raise ValueError("Pending records cannot contain actual usage or cost")
        elif self.cost_usd is None or (
            any(count is None for count in counts)
            and (self.cost_usd != 0 or any(count is not None for count in counts))
        ):
            raise ValueError(
                "Settled records require complete usage or a zero unbilled cost"
            )
        return self

    @property
    def charged_usd(self) -> Decimal:
        return Decimal(
            str(self.reserved_usd if self.cost_usd is None else self.cost_usd)
        )

    @property
    def total_input(self) -> int | None:
        if self.input is None or self.cached_input is None or self.cache_write is None:
            return None
        return self.input + self.cached_input + self.cache_write


@dataclass(frozen=True, slots=True)
class LedgerSnapshot:
    """One charge per call in dispatch order, using actuals when settled."""

    calls: tuple[LedgerRecord, ...]
    trailing_truncation: TrailingTruncation | None

    def spend(
        self,
        *,
        scope: Scope | None = None,
        task: str | None = None,
        session_id: str | None = None,
    ) -> Decimal:
        return sum(
            (
                call.charged_usd
                for call in self.calls
                if (scope is None or call.scope == scope)
                and (task is None or call.task == task)
                and (session_id is None or call.session_id == session_id)
            ),
            Decimal(0),
        )


def read_ledger(path: Path) -> LedgerSnapshot:
    """Read the effective charges without configuration or a writer lock."""
    journal = read_jsonl(path, validate=LedgerRecord.model_validate)
    calls: dict[str, LedgerRecord] = {}
    addresses: dict[str, tuple[RoleName, str | None, int | None]] = {}
    for line, entry in enumerate(journal.records, 1):
        previous = calls.get(entry.call_id)
        if addresses.setdefault(entry.session_id, entry.address) != entry.address:
            raise JournalCorruptionError(
                f"{path}: session address changed at line {line}"
            )
        if entry.status == "pending":
            if previous is not None:
                raise JournalCorruptionError(
                    f"{path}: duplicate reservation at line {line}"
                )
        elif (
            previous is None
            or previous.status != "pending"
            or entry.session_id != previous.session_id
            or entry.address != previous.address
            or entry.reserved_usd != previous.reserved_usd
            or entry.local_input_estimate != previous.local_input_estimate
        ):
            raise JournalCorruptionError(f"{path}: unmatched settlement at line {line}")
        calls[entry.call_id] = entry
    return LedgerSnapshot(tuple(calls.values()), journal.trailing_truncation)


class CapExceeded(ValueError):
    """The next reservation would exceed an applicable cap before dispatch."""

    def __init__(
        self, cap: Cap, spent: Decimal, reserved: Decimal, limit: Decimal
    ) -> None:
        self.cap = cap
        self.spent_usd = spent
        self.reserved_usd = reserved
        self.limit_usd = limit
        super().__init__(
            f"caps.{cap} would be exceeded: ${spent} spent + ${reserved} reserved > ${limit}"
        )


def _usd(tokens: int, rate: float) -> Decimal:
    return tokens * Decimal(str(rate)) / 1_000_000


def journal_usd(value: Decimal) -> float:
    """Keep JSON numbers without rounding down and reopening budget on replay."""
    stored = float(value)
    return nextafter(stored, inf) if Decimal(str(stored)) < value else stored


def reservation_cost(
    price: PriceConfig,
    request: ChatRequest,
    capabilities: Capabilities,
    *,
    local_input_estimate: int,
    prev_total_input: int | None = None,
    delta_local_estimate: int | None = None,
    max_output_tokens: int | None = None,
) -> Decimal:
    """Quote a call using the role's effective capabilities and UTF-8 estimates."""
    if (
        local_input_estimate < 0
        or (
            delta_local_estimate is not None
            and not 0 <= delta_local_estimate <= local_input_estimate
        )
        or (prev_total_input is not None and prev_total_input < 0)
    ):
        raise ValueError("Invalid local or prior input token estimate")
    input_rate = price.input
    if request.has_cache_breakpoint and capabilities.caching:
        input_rate = max(input_rate, price.cache_write)
    output_limit = (
        request.max_output_tokens if max_output_tokens is None else max_output_tokens
    )
    output_cost = _usd(output_limit, price.output)
    if prev_total_input is None or delta_local_estimate is None:
        return _usd(local_input_estimate, input_rate) + output_cost
    warm_rate = (
        max(price.input, price.cached_input) if capabilities.caching else price.input
    )
    return (
        _usd(prev_total_input, warm_rate)
        + _usd(delta_local_estimate, input_rate)
        + output_cost
    )


def _addition(amount: NonnegativeMoney) -> Decimal:
    if amount < 0 or not isfinite(amount):
        raise ValueError("Added budget must be finite and non-negative")
    return Decimal(str(amount))


def _check_cap(cap: Cap, spent: Decimal, reserved: Decimal, limit: Decimal) -> None:
    if spent + reserved > limit:
        raise CapExceeded(cap, spent, reserved, limit)


class Ledger:
    """Read or meter calls. The orchestrator holds its repository lock while writing."""

    def __init__(
        self, path: Path, config: RelayConfig, *, events_path: Path | None = None
    ) -> None:
        self.path = path
        self.config = config
        self.events_path = (
            events_path if events_path is not None else path.with_name("events.jsonl")
        )
        if self.events_path.resolve() == self.path.resolve():
            raise ValueError("Ledger and event journals must use different files")

    def snapshot(self) -> LedgerSnapshot:
        return read_ledger(self.path)

    def _append(self, record: LedgerRecord) -> None:
        append_ledger_record(
            self.path,
            record.model_dump(mode="json"),
            self.events_path,
            validate=LedgerRecord.model_validate,
        )

    def _check_caps(
        self,
        snapshot: LedgerSnapshot,
        session: CallSession,
        reserved: Decimal,
        run_added: Decimal,
        task_added: Decimal,
    ) -> None:
        caps = self.config.caps
        plan_spend = snapshot.spend(scope="plan")
        if session.scope == "plan":
            _check_cap("plan_usd", plan_spend, reserved, Decimal(str(caps.plan_usd)))
            return

        run_spend = snapshot.spend() - plan_spend
        _check_cap(
            "run_usd", run_spend, reserved, Decimal(str(caps.run_usd)) + run_added
        )
        if session.scope == "audit":
            first_audit = next(
                (
                    entry
                    for entry in snapshot.calls
                    if entry.scope == "audit" and entry.address == session.address
                ),
                None,
            )
            check_task = session.audit_retry or (
                first_audit is not None and first_audit.session_id != session.session_id
            )
            session_cap: Cap = "audit_usd"
        else:
            check_task = True
            session_cap = (
                "escalated_attempt_usd"
                if session.role == "builder_escalated"
                else "attempt_usd"
            )
        session_limit: float = getattr(caps, session_cap)
        _check_cap(
            session_cap,
            snapshot.spend(session_id=session.session_id),
            reserved,
            Decimal(str(session_limit)),
        )
        if check_task:
            task_spend = snapshot.spend(
                scope="build", task=session.task
            ) + snapshot.spend(scope="audit", task=session.task)
            _check_cap(
                "task_usd",
                task_spend,
                reserved,
                Decimal(str(caps.task_usd)) + task_added,
            )

    def complete(
        self,
        provider: Provider,
        request: ChatRequest,
        session: CallSession,
        *,
        local_input_estimate: int,
        delta_local_estimate: int | None = None,
        run_added_usd: NonnegativeMoney = 0,
        task_added_usd: NonnegativeMoney = 0,
        on_dispatch: Callable[[], None] | None = None,
    ) -> ChatResponse:
        """Durably reserve, dispatch once, and settle only when billing is known.

        Notify on_dispatch after the reservation is written, just before the call.
        """
        role: RoleConfig = getattr(self.config.roles, session.role)
        if (
            request.model != role.model
            or request.max_output_tokens > role.max_output_tokens
        ):
            raise ValueError(
                "Request model or output limit does not match role configuration"
            )
        price = self.config.price_for(role)
        snapshot = self.snapshot()
        previous = next(
            (
                entry
                for entry in reversed(snapshot.calls)
                if entry.session_id == session.session_id
            ),
            None,
        )
        if previous is not None and previous.address != session.address:
            raise ValueError(
                "Cannot reuse an existing session for a different role, task or attempt"
            )

        capabilities = provider.capabilities().with_overrides(role)
        dispatch_request = request.for_capabilities(
            capabilities, cache_ttl=self.config.providers[role.provider].cache_ttl
        )
        reserved = reservation_cost(
            price,
            dispatch_request,
            capabilities,
            local_input_estimate=local_input_estimate,
            prev_total_input=previous.total_input if previous is not None else None,
            delta_local_estimate=delta_local_estimate,
            max_output_tokens=role.max_output_tokens,
        )
        pending = LedgerRecord(
            call_id=uuid4().hex,
            session_id=session.session_id,
            role=session.role,
            scope=session.scope,
            task=session.task,
            attempt=session.attempt,
            status="pending",
            reserved_usd=journal_usd(reserved),
            local_input_estimate=local_input_estimate,
        )
        self._check_caps(
            snapshot,
            session,
            pending.charged_usd,
            _addition(run_added_usd),
            _addition(task_added_usd),
        )
        self._append(pending)
        if on_dispatch is not None:
            try:
                on_dispatch()
            except KeyboardInterrupt:
                self._settle(pending, price, None)
                raise
        try:
            response = provider.complete(dispatch_request)
        except DefinitivelyUnbilledError:
            self._settle(pending, price, None)
            raise
        if response.usage is not None:
            self._settle(pending, price, response.usage)
        return response

    def _settle(
        self, pending: LedgerRecord, price: PriceConfig, usage: Usage | None
    ) -> None:
        fields = pending.model_dump()
        fields.update(status="settled", cost_usd=0.0)
        if usage is not None:
            fields.update(
                input=usage.input,
                cached_input=usage.cached_input,
                cache_write=usage.cache_write,
                output=usage.output,
            )
            fields["cost_usd"] = journal_usd(
                _usd(usage.input, price.input)
                + _usd(usage.cached_input, price.cached_input)
                + _usd(usage.cache_write, price.cache_write)
                + _usd(usage.output, price.output)
            )
        self._append(LedgerRecord.model_validate(fields))
