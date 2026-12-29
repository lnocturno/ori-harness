"""Semantic colors shared by workstation commands."""

from rich.theme import Theme

COLORS = {
    "heading": "bold cyan",
    "label": "bold",
    "running": "blue",
    "active": "bold blue",
    "waiting": "cyan",
    "link": "cyan",
    "ready": "green",
    "blocked": "bold red",
    "warning": "yellow",
    "partial": "dark_orange",
    "muted": "dim",
}

PALETTE = Theme(COLORS)
MONOCHROME = Theme(dict.fromkeys(COLORS, "none"))
