"""Shared tables and ordered comparisons across narrow screens."""

from dataclasses import dataclass

from rich import box
from rich.table import Table
from rich.text import Text

from .console import text


def table(*headers, compact=False):
    """Fit columns to their contents and leave unused space after the table."""
    return Table(*headers, box=box.SIMPLE, expand=False, show_edge=False, pad_edge=False,
                 header_style="heading", border_style="muted", padding=(0, 0 if compact else 1),
                 highlight=False)


@dataclass(frozen=True)
class Row:
    label: str
    cells: list[Text]
    total: Text | None = None
    section: bool = False


def comparison(out, heading, names, rows, *, summary=None):
    """Keep row labels and machine order fixed when a wide table needs several blocks."""
    labels = [text(row.label, "label") for row in rows]
    # SIMPLE has one separator cell between columns, plus padding on both sides.
    gap = 3
    fixed = max([len(heading), *(label.cell_len for label in labels)])
    if summary:
        fixed += gap + max([len(summary), *(row.total.cell_len for row in rows if row.total)])
    headers = [text(name) for name in names]
    start = 0
    while start < len(names):
        used = fixed
        stop = start
        while stop < len(names):
            size = max([headers[stop].cell_len, *(row.cells[stop].cell_len for row in rows)])
            if stop > start and used + gap + size > out.width:
                break
            used += gap + size
            stop += 1
        view = table()
        view.add_column(heading)
        for header in headers[start:stop]:
            view.add_column(header, justify="center")
        if summary:
            view.add_column(summary, justify="right")
        for label, row in zip(labels, rows):
            if row.section:
                view.add_section()
            values = row.cells[start:stop]
            if summary:
                values.append(row.total or Text())
            view.add_row(label, *values)
        if start:
            out.print()
        out.print(view)
        start = stop


def grid(headers, rows, *, right=(), width=None, sections=()):
    """Keep numeric columns aligned and use small gaps before wrapping values."""
    cells = [[value if isinstance(value, Text) else text(value, "label" if i == 0 else "")
              for i, value in enumerate(row)] for row in rows]
    natural = sum(max([len(header), *(row[i].cell_len for row in cells)])
                  for i, header in enumerate(headers)) + 3 * (len(headers) - 1)
    view = table(compact=width is not None and natural > width)
    for i, header in enumerate(headers):
        view.add_column(header, justify="right" if i in right else "left")
    for i, row in enumerate(cells):
        if i in sections:
            view.add_section()
        view.add_row(*row)
    return view


def grouped(headers, groups, *, width):
    """Size all groups together, including headings and indented row labels."""
    rows, breaks = [], []
    for heading, items in groups.items():
        if not items:
            continue
        if rows:
            breaks.append(len(rows))
        rows.append((text(heading, "heading"), *([""] * (len(headers) - 1))))
        for label, *values in items:
            cell = label if isinstance(label, Text) else text(label, "label")
            rows.append((Text("  ") + cell, *values))
    return grid(headers, rows, width=width, sections=breaks)
