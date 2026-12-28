"""Status symbols carry meaning even without color."""

from .console import text

STATES = {
    "ONLINE": ("●", "ready"),
    "OFFLINE": ("●", "blocked"),
    "CONNECTING": ("◷", "muted"),
    "TIMEOUT": ("◷", "warning"),
    "ERROR": ("✗", "blocked"),
    "FAILED": ("✗", "blocked"),
    "PASSED": ("✓", "ready"),
    "SKIPPED": ("⊘", "muted"),
    "CANCELLED": ("⊘", "muted"),
    "PENDING": ("◷", "warning"),
    "RUNNING": ("↻", "running"),
    "READY": ("✓", "ready"),
    "BLOCKED": ("✗", "blocked"),
    "UNKNOWN": ("?", "muted"),
}


def mark(state, *, full=False):
    symbol, style = STATES[state]
    return text(f"{symbol} {state.title()}" if full else symbol, style)


def ratio(count, total):
    style = "ready" if count == total else "warning" if count else "blocked"
    return text(f"{count}/{total}", style)


def outcome(value):
    state = {"PASS": "PASSED", "FAIL": "FAILED", "INCOMPLETE": "UNKNOWN"}.get(value, value)
    symbol, style = STATES.get(state, ("?", "muted"))
    return text(f"{symbol} {value}", style)
