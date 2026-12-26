"""Status symbols carry meaning even without color."""

from .console import text

STATES = {
    "ONLINE": ("●", "ready"),
    "OFFLINE": ("●", "blocked"),
    "FAILED": ("✗", "blocked"),
    "PASSED": ("✓", "ready"),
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
