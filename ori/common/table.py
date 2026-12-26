"""Plain text tables shared by terminal and redirected output."""

import unicodedata


def clean(text):
    return "".join(char if char.isprintable() else " " for char in text)


def cell_width(char):
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in "WF" else 1


def width(text):
    return sum(map(cell_width, text))


def fit(text, limit):
    """Fit printable text to a number of terminal cells."""
    size = width(text)
    if size <= limit:
        return text + " " * (limit - size)
    if limit <= 0:
        return ""
    used = 0
    for index, char in enumerate(text):
        cells = cell_width(char)
        if used + cells >= limit:
            return text[:index] + "…" + " " * (limit - used - 1)
        used += cells


def render_table(rows):
    cells = [[clean(str(value)) for value in row] for row in rows]
    widths = [max(map(width, column)) for column in zip(*cells)]
    return "\n".join(
        "  ".join(fit(value, size) for value, size in zip(row, widths)).rstrip()
        for row in cells
    )


def table(rows):
    if len(rows) > 1:
        print(render_table(rows))
