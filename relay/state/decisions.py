"""The durable Markdown representation of a recorded decision."""

from datetime import UTC

from relay.state.events import DecisionNoted


def format_decision(event: DecisionNoted) -> str:
    day = event.ts.astimezone(UTC).date().isoformat()
    return f"- [{day}][{event.task}] {event.text} ({', '.join(event.files)})"
