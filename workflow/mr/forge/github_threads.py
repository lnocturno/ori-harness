"""Join GitHub thread state to the full paginated inventory of inline comments."""

PAGE = "pageInfo { hasNextPage endCursor }"
THREADS = """
query($owner:String!, $name:String!, $number:Int!, $cursor:String) {
  repository(owner:$owner, name:$name) {
    pullRequest(number:$number) {
      reviewThreads(first:100, after:$cursor) {
        PAGE nodes {
          id isResolved isOutdated
          comments(first:100) { PAGE nodes { id } }
        }
      }
    }
  }
}""".replace("PAGE", PAGE)
REPLIES = """
query($id:ID!, $cursor:String!) {
  node(id:$id) { ... on PullRequestReviewThread {
    comments(first:100, after:$cursor) { PAGE nodes { id } }
  } }
}""".replace("PAGE", PAGE)
RESOLVE = """
mutation($id:ID!) {
  resolveReviewThread(input:{threadId:$id}) { thread { id isResolved } }
}"""


def author(user):
    if not user:
        return {"id": "deleted"}
    return dict(id=user["node_id"], username=user["login"])


def comment(row):
    note = dict(id=row["id"], author=author(row["user"]), body=row["body"],
                url=row["html_url"], created_at=row["created_at"], updated_at=row["updated_at"],
                review_id=str(row["pull_request_review_id"]), commit=row["original_commit_id"])
    if row.get("path"):
        note["position"] = dict(path=row["path"], head=row["original_commit_id"])
        if row.get("subject_type") != "file":
            note["position"].update(side=row.get("side"), line=row.get("original_line"))
        note["current_line"] = row.get("line")
    return note


def nodes(page, fetch):
    seen = set()
    while True:
        if not page or not isinstance(page.get("nodes"), list) or not all(page["nodes"]):
            raise ValueError("incomplete GitHub discussion page")
        yield from page["nodes"]
        info = page["pageInfo"]
        if not info["hasNextPage"]:
            return
        cursor = info["endCursor"]
        if not cursor or cursor in seen:
            raise ValueError("incomplete GitHub pagination")
        seen.add(cursor)
        page = fetch(cursor)


class GitHubThreads:
    def __init__(self, client):
        self.client = client
        self.roots = {}

    def query(self, document, **variables):
        result = self.client.api("graphql", payload=dict(query=document, variables=variables))
        if result.get("errors") or not result.get("data"):
            raise ValueError(f"GitHub discussion query failed: {result.get('errors')}")
        return result["data"]

    def batch(self, numbers):
        """Share a GraphQL round trip across PRs. Keep native comment IDs for receipts."""
        owner, name = self.client.project.split("/")
        selections = []
        for number in numbers:
            selections.append("pr%d: pullRequest(number:%d) { ...Inventory }" % (number, number))
        query = """
        query($owner:String!, $name:String!) {
          repository(owner:$owner, name:$name) { SELECTIONS }
        }
        fragment Inventory on PullRequest {
          number headRefOid baseRefName headRefName
          reviewThreads(first:50) {
            PAGE nodes { id isResolved isOutdated comments(first:50) { PAGE nodes { id } } }
          }
          comments(first:50) {
            PAGE nodes { databaseId body createdAt author { ... on Node { id } } }
          }
          reviews(first:50) {
            PAGE nodes { id state author { ... on Node { id } } }
          }
        }
        """.replace("PAGE", PAGE).replace("SELECTIONS", " ".join(selections))
        return self.query(query, owner=owner, name=name)["repository"]

    def list(self, iid, *, first=None):
        owner, name = self.client.project.split("/")

        def threads(cursor):
            result = self.query(THREADS, owner=owner, name=name, number=iid, cursor=cursor)
            pr = (result.get("repository") or {}).get("pullRequest")
            if not pr:
                raise ValueError("GitHub omitted the pull request")
            return pr["reviewThreads"]

        rows = self.client.pages(f"pulls/{iid}/comments")
        comments = {row["node_id"]: row for row in rows}
        if len(comments) != len(rows):
            raise ValueError("duplicate GitHub comment, refresh the inventory")
        result = []
        roots = {}
        for thread in nodes(first if first is not None else threads(None), threads):
            tid = thread["id"]

            def replies(cursor, tid=tid):
                result = self.query(REPLIES, id=tid, cursor=cursor)
                return (result.get("node") or {}).get("comments")

            ordered = []
            for entry in nodes(thread["comments"], replies):
                row = comments.pop(entry["id"], None)
                if not row:
                    raise ValueError("GitHub comment inventory changed, refresh the review")
                ordered.append(row)
            if (not ordered or ordered[0].get("in_reply_to_id") or (iid, tid) in roots
                    or any(r.get("in_reply_to_id") != ordered[0]["id"] for r in ordered[1:])):
                raise ValueError("incomplete GitHub review thread")
            roots[iid, tid] = ordered[0]["id"]
            result.append(dict(id=tid, status="resolved" if thread["isResolved"] else "open",
                               outdated=thread["isOutdated"], notes=[comment(r) for r in ordered]))
        if comments:
            raise ValueError("GitHub omitted review threads, refresh the inventory")
        if first is None:
            self.roots = roots
        return result

    def reply(self, iid, tid, body):
        root = self.roots[iid, tid]
        path = f"{self.client.prefix}/pulls/{iid}/comments/{root}/replies"
        row = self.client.api(path, payload=dict(body=body))
        if row.get("in_reply_to_id") != root:
            raise ValueError("GitHub did not confirm the reply parent")
        return comment(row)

    def resolve(self, iid, tid):
        if (iid, tid) not in self.roots:
            raise ValueError("unknown GitHub thread")
        result = self.query(RESOLVE, id=tid)["resolveReviewThread"]["thread"]
        if result["id"] != tid or not result["isResolved"]:
            raise ValueError("GitHub did not confirm the requested resolution")
        for thread in self.list(iid):
            if thread["id"] == tid:
                return thread
        raise ValueError("GitHub omitted the resolved thread")
