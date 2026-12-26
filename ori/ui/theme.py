"""Semantic colors shared by workstation commands."""

from rich.theme import Theme

PALETTE = Theme({
    "heading": "bold cyan",
    "label": "bold",
    "running": "blue",
    "link": "cyan",
    "ready": "green",
    "blocked": "bold red",
    "warning": "yellow",
    "muted": "dim",
})
