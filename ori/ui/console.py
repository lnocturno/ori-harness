"""Keep rendering out of command discovery, JSON responses and worker archives."""

import os
import shutil
import sys

from rich.console import Console
from rich.text import Text

from ori.common.table import clean

from .theme import PALETTE


def console():
    terminal = sys.stdout.isatty() and os.environ.get("TERM") != "dumb"
    colors = terminal and "NO_COLOR" not in os.environ
    columns = shutil.get_terminal_size().columns if terminal else 110
    return Console(file=sys.stdout, width=columns, theme=PALETTE, markup=False, highlight=False,
                   force_terminal=terminal, force_jupyter=False, color_system="auto" if colors
                   else None)


def text(value, style=""):
    """Never interpret values from a remote host as markup or terminal commands."""
    return Text(clean(str(value)), style=style, overflow="fold")


def context(out, *fields):
    line = Text()
    for key, value in fields:
        if not value:
            continue
        if line:
            line.append("    ")
        if key:
            line.append(text(key, "muted"))
            line.append("  ")
        line.append(value if isinstance(value, Text) else text(value, "label"))
    if line:
        out.print(line)
        out.print()
