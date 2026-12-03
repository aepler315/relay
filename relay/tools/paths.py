"""Normalize repository paths, compile globs, and classify confined paths."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISDIR

_HIDDEN_NAMES = frozenset({".git", ".relay"})
_DEVICE_NAMES = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"{prefix}{n}" for prefix in ("com", "lpt") for n in range(1, 10)}
)
_TEST_ARGUMENT_PATH = re.compile(r"[A-Za-z0-9_./-]+")


def is_test_argument_path(path: str) -> bool:
    """Check whether a normalized path uses only acceptance argument characters."""
    return _TEST_ARGUMENT_PATH.fullmatch(path) is not None


def is_hidden_path(path: str) -> bool:
    """Check a normalized repository path for Relay or Git metadata directories."""
    return not _HIDDEN_NAMES.isdisjoint(path.casefold().split("/"))


def normalize_path(path: str) -> str:
    """Return the portable relative spelling of a path or raise ValueError."""
    normalized = path.replace("\\", "/").removeprefix("./")
    segments = normalized.split("/")
    if any(segment in {"", ".", ".."} for segment in segments):
        raise ValueError(
            f"Expected a non-empty relative path without dot segments: {path!r}"
        )
    if ":" in normalized or any(
        ord(char) < 32 or char == "\x7f" for char in normalized
    ):
        raise ValueError(f"Path contains a colon or control character: {path!r}")
    for segment in segments:
        if (
            segment.endswith((".", " "))
            or segment.partition(".")[0].casefold() in _DEVICE_NAMES
        ):
            raise ValueError(f"Path contains a non-portable segment: {segment!r}")
    return normalized


def normalize_glob(pattern: str) -> str:
    """Normalize a pattern's separators and directory suffix for Git and Python."""
    normalized = pattern.replace("\\", "/").removeprefix("./")
    if normalized.endswith("/"):
        return normalized + "**"
    return normalized


def _compile_class(segment: str, start: int) -> tuple[str, int]:
    first = start + 1
    negated = segment[first : first + 1] in {"!", "^"}
    if negated:
        first += 1
    # A closing bracket in the first member position is a literal.
    end = segment.find("]", first + (segment[first : first + 1] == "]"))
    if end == -1:
        raise ValueError(f"Unclosed character class: {segment!r}")
    members = "".join(
        char if char == "-" else re.escape(char) for char in segment[first:end]
    )
    prefix = "^" if negated else ""
    return f"(?!/)[{prefix}{members}]", end + 1


def _compile_segment(segment: str) -> str:
    parts: list[str] = []
    index = 0
    while index < len(segment):
        char = segment[index]
        if char == "[":
            character_class, index = _compile_class(segment, index)
            parts.append(character_class)
            continue
        if char == "*":
            if segment[index : index + 2] == "**":
                raise ValueError(
                    f"Recursive '**' must be a full path segment: {segment!r}"
                )
            parts.append("[^/]*")
        elif char == "?":
            parts.append("[^/]")
        else:
            parts.append(re.escape(char))
        index += 1
    return "".join(parts)


def compile_glob(pattern: str) -> re.Pattern[str]:
    """Compile a recursive glob for matching normalized, case-folded paths."""
    segments = normalize_glob(pattern).casefold().split("/")
    parts: list[str] = []
    separator = ""
    for index, segment in enumerate(segments):
        if segment != "**":
            parts.extend((separator, _compile_segment(segment)))
            separator = "/"
        elif index == len(segments) - 1:
            parts.append("(?:/.*)?" if separator else ".*")
        elif segments[index + 1] != "**":
            parts.extend((separator, "(?:.*/)?"))
            separator = ""
    try:
        return re.compile(r"\A" + "".join(parts) + r"\Z")
    except re.error as exc:
        raise ValueError(f"Invalid glob {pattern!r}: {exc}") from exc


@dataclass(frozen=True, slots=True)
class PathInspection:
    lexical: str
    resolved: str
    path: Path
    hidden: bool
    configured_protected: bool
    protected: bool
    runner_config: bool
    excluded: bool


class PathPolicy:
    """Resolve paths within a checkout and report policy matches on both spellings."""

    def __init__(
        self,
        root: Path,
        *,
        protected_paths: Iterable[str] = (),
        runner_config_paths: Iterable[str] = (),
        exclude: Iterable[str] = (),
        historical_tests: Iterable[str] = (),
    ) -> None:
        self.root = root.resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError(f"Repository root is not a directory: {root}")
        self._protected = tuple(map(compile_glob, protected_paths))
        self._runner_config = tuple(map(compile_glob, runner_config_paths))
        self._excluded = tuple(map(compile_glob, exclude))
        self._historical_tests = frozenset(
            normalize_path(path).casefold() for path in historical_tests
        )

    def is_configured_protected(self, path: str) -> bool:
        """Check whether one spelling matches the configured protected globs."""
        return _matches(self._protected, (normalize_path(path).casefold(),))

    def inspect(self, path: str, *, deleted: bool = False) -> PathInspection:
        lexical = normalize_path(path)
        try:
            target = self._resolve_target(self.root / lexical, deleted=deleted)
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"Cannot resolve path {path!r}: {exc}") from exc
        if not target.is_relative_to(self.root):
            raise ValueError(f"Path is outside the repository: {path!r}")
        resolved = normalize_path(target.relative_to(self.root).as_posix())
        candidates = (lexical.casefold(), resolved.casefold())
        configured_protected = _matches(self._protected, candidates)
        return PathInspection(
            lexical=lexical,
            resolved=resolved,
            path=target,
            hidden=is_hidden_path(lexical) or is_hidden_path(resolved),
            configured_protected=configured_protected,
            protected=configured_protected
            or any(name in self._historical_tests for name in candidates),
            runner_config=_matches(self._runner_config, candidates),
            excluded=_matches(self._excluded, candidates),
        )

    def _resolve_target(self, target: Path, *, deleted: bool) -> Path:
        missing: list[str] = []
        ancestor = target
        while True:
            try:
                ancestor.lstat()
            except (FileNotFoundError, NotADirectoryError) as exc:
                if ancestor == self.root or (
                    not deleted and isinstance(exc, NotADirectoryError)
                ):
                    raise
                missing.append(ancestor.name)
                ancestor = ancestor.parent
            else:
                break
        # lstat recognizes dangling links. Strict resolution rejects them instead
        # of treating the link as a missing segment that a write may create.
        resolved = ancestor.resolve(strict=True)
        # A now-deleted Git path may have been beneath a directory replaced by a file.
        if missing and not deleted and not S_ISDIR(resolved.stat().st_mode):
            raise ValueError(f"Path has an ancestor that is not a directory: {target}")
        return resolved.joinpath(*reversed(missing))


def _matches(
    patterns: tuple[re.Pattern[str], ...], candidates: tuple[str, ...]
) -> bool:
    return any(
        pattern.fullmatch(name) is not None
        for pattern in patterns
        for name in candidates
    )
