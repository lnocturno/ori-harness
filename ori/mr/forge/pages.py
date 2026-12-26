"""Read GraphQL connections without accepting truncated or looping pages."""


def nodes(page, fetch):
    seen = set()
    while True:
        if not page or not isinstance(page.get("nodes"), list) or not all(page["nodes"]):
            raise ValueError("incomplete GraphQL page")
        yield from page["nodes"]
        info = page["pageInfo"]
        if not info["hasNextPage"]:
            return
        cursor = info["endCursor"]
        if not cursor or cursor in seen:
            raise ValueError("incomplete GraphQL pagination")
        seen.add(cursor)
        page = fetch(cursor)


def requests(fetch):
    """A changing page boundary must not introduce duplicate queue entries."""
    seen = set()
    for row in nodes(fetch(None), fetch):
        number = row["iid"]
        if number in seen:
            raise ValueError("duplicate request during pagination, refresh the inventory")
        seen.add(number)
        yield row
