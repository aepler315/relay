"""Select the next runnable task in plan order."""

from relay.config import RetriesConfig
from relay.state.events import AttemptFailureReason
from relay.state.models import Task, Tier
from relay.state.replay import ReplayState


def next_tier(
    task: Task, retries: RetriesConfig, reason: AttemptFailureReason
) -> Tier | None:
    """Select the tier that will be recorded for the next counted retry."""
    if task.tier == "escalated":
        return (
            "escalated"
            if task.cycle_escalated + 1 < retries.escalated_attempts
            else None
        )
    rejections = task.audit_rejections + (reason == "audit_rejected")
    if (
        task.cycle_standard + 1 < retries.fresh_attempts
        and rejections < retries.audit_rounds
    ):
        return "standard"
    return "escalated" if retries.escalated_attempts else None


class Scheduler:
    def next_tasks(self, state: ReplayState, max_n: int) -> tuple[Task, ...]:
        if max_n < 1:
            return ()
        completed = {task.id for task in state.tasks.tasks if task.status == "merged"}
        for task in state.tasks.tasks:
            if task.status == "pending" and completed.issuperset(task.depends_on):
                return (task,)
        return ()
