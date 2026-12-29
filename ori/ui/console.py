"""Keep rendering out of command discovery, JSON responses and worker archives."""

import os
import shutil
import sys
from pathlib import Path

from rich.console import Console
from rich.style import Style
from rich.text import Text

from .theme import MONOCHROME, PALETTE


def console(*, stderr=False):
    file = sys.stderr if stderr else sys.stdout
    terminal = file.isatty() and os.environ.get("TERM") != "dumb"
    colors = terminal and "NO_COLOR" not in os.environ
    columns = shutil.get_terminal_size().columns if terminal else 110
    return Console(file=file, width=columns, theme=PALETTE if colors else MONOCHROME,
                   markup=False, highlight=False, emoji=False, force_terminal=terminal,
                   force_jupyter=False, color_system="auto" if terminal else None)


def clean(value):
    return "".join(char if char.isprintable() else " " for char in str(value))


def link(label, url):
    """Attach the URL after formatting so it never consumes display columns."""
    if url and url.isprintable():
        label.stylize(Style(link=url))
    return label


def text(value, style=""):
    """Never interpret values from a remote host as markup or terminal commands."""
    return Text(clean(value), style=style, overflow="fold")


def path(value):
    location = Path(value).absolute()
    home = Path.home()
    label = "~" / location.relative_to(home) if location.is_relative_to(home) else location
    return link(text(label, "link"), location.as_uri())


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
