"""Access pull requests in the bound GitHub target, including contributions from forks."""

import json
import subprocess
from urllib.parse import quote

from ori.common.git import CheckError
from ori.mr.forge.github_threads import GitHubThreads, author
from ori.mr.forge.origin import github_project
from ori.mr.forge.pages import requests
from ori.mr.forge.reads import run_read
from ori.mr.model import CheckResult, Patch
from ori.mr.review.anchors import locate
from ori.mr.snapshot import ReviewSnapshots, attach_ci, describe_request

REQUEST = """
fragment Request on PullRequest {
  iid: number title url isDraft createdAt author { login ... on Node { id } }
  baseRefName baseRefOid baseRef { name target { oid } }
  headRefName headRefOid headRepository { nameWithOwner }
  commits(last: 1) { nodes { commit { oid statusCheckRollup { state } } } }
  potentialMergeCommit {
    oid statusCheckRollup { state }
    parents(first: 3) { nodes { oid } }
  }
}
"""
OPEN_REQUESTS = """
query OpenRequests($owner: String!, $name: String!, $after: String) {
  viewer { id }
  repository(owner: $owner, name: $name) {
    id nameWithOwner
    pullRequests(states: OPEN, first: 50, after: $after,
                 orderBy: {field: CREATED_AT, direction: ASC}) {
      pageInfo { hasNextPage endCursor }
      nodes { ...Request }
    }
  }
}
""" + REQUEST
STACK_MEMBER = """
query StackMember($owner: String!, $name: String!, $number: Int!) {
  viewer { id }
  repository(owner: $owner, name: $name) {
    id nameWithOwner
    pullRequest(number: $number) { state ...Request }
  }
}
""" + REQUEST


def branch_request(pr):
    return dict(iid=pr["number"], draft=pr["draft"], web_url=pr["html_url"],
                source_branch=pr["head"]["ref"], target_branch=pr["base"]["ref"],
                source_project_id=(pr["head"].get("repo") or {}).get("id"),
                target_project_id=pr["base"]["repo"]["id"])


def metadata(pr, project, iid):
    base, head = pr["base"], pr["head"]
    if pr["number"] != iid or base["repo"]["full_name"].lower() != project.lower():
        raise ValueError("unexpected GitHub pull request or target repository")
    return dict(
        iid=iid, title=pr["title"], description=pr["body"], web_url=pr["html_url"],
        state="merged" if pr.get("merged") else pr["state"], draft=pr["draft"],
        author=author(pr["user"]),
        labels=[label["name"] for label in pr["labels"]],
        milestone=(pr.get("milestone") or {}).get("title"),
        source_repository=("github.com/" + head["repo"]["full_name"].lower()
                           if head.get("repo") else None),
        target_repository="github.com/" + base["repo"]["full_name"].lower(),
        source_branch=head["ref"], target_branch=base["ref"], head=head["sha"],
    )


def check_summary(commit, project):
    checks = commit.get("statusCheckRollup")
    if not checks:
        return None
    sha = commit["oid"]
    return CheckResult(commit=sha, state=rollup({checks["state"].lower()}),
                       url=f"https://github.com/{project}/commit/{sha}/checks")


def listed(pr, project):
    source = pr["headRepository"]
    branch = pr["baseRef"]
    if branch and branch["name"] != pr["baseRefName"]:
        raise ValueError("unexpected GitHub branch reference")
    user = pr["author"]
    commits = pr["commits"]["nodes"]
    merge = pr["potentialMergeCommit"] or {}
    return dict(
        iid=pr["iid"], title=pr["title"], web_url=pr["url"], draft=pr["isDraft"],
        created_at=pr["createdAt"],
        author=dict(id=user["id"], username=user["login"]) if user else dict(id="deleted"),
        state="open", description=None,
        source_repository="github.com/" + source["nameWithOwner"].lower() if source else None,
        target_repository="github.com/" + project.lower(),
        source_branch=pr["headRefName"], target_branch=pr["baseRefName"],
        head=pr["headRefOid"], advertised=pr["baseRefOid"],
        tip=branch["target"]["oid"] if branch else None,
        checks=check_summary(commits[0]["commit"], project) if commits else None,
        merge_checks=check_summary(merge, project),
        parents=[node["oid"] for node in merge["parents"]["nodes"]] if merge else [],
    )


def revision(row, merge_base):
    def refs():
        base = row["advertised"]
        head = row["head"]
        if not base:
            return None, None
        return dict(base=merge_base(base, head), head=head), None

    item = describe_request(row, lambda branch: row["tip"], refs, merge_base)
    merge = row["merge_checks"]
    attach_ci(item, row["checks"], merge and merge["commit"],
              lambda sha: row["parents"], lambda sha: merge)
    return item


def public_note(row):
    return dict(id=row["id"], author=author(row["user"]), body=row["body"] or "",
                url=row["html_url"], created_at=row.get("submitted_at", row.get("created_at")),
                updated_at=row.get("updated_at"))


class GitHub(ReviewSnapshots):
    host = "github.com"
    diff_wait = 0
    draft_prefix = None

    def __init__(self, repo, project, *, inventory=False):
        self.repo = repo
        self.project = project
        self.prefix = f"repos/{project}"
        self.threads = GitHubThreads(self)
        self.merge_bases = {}
        self.scope = None
        if not inventory:
            self.target = self.api(self.prefix)
            if self.target["full_name"].lower() != project.lower():
                raise ValueError("GitHub repository differs from the configured target")
            self.identify(self.target["node_id"], self.api("user")["node_id"])

    def identify(self, repo_id, viewer):
        scope = f"github/github.com/{repo_id}/{viewer}"
        if not repo_id or not viewer or (self.scope and self.scope != scope):
            raise ValueError("GitHub repository or account changed during inventory")
        self.scope = scope
        self.user_id = viewer

    def api(self, path, *, payload=None, paginate=False, method="POST"):
        command = ["gh", "api", "--hostname", "github.com", path]
        if paginate:
            command.extend(["--paginate", "--slurp"])
        if payload is not None:
            command.extend(["--method", method, "--input", "-"])
        body = json.dumps(payload) if payload is not None else ""
        # GraphQL sends both queries and mutations over POST. Only replay
        # explicit query documents emitted by the adapter.
        if payload is None or (path == "graphql" and method == "POST"
                               and payload["query"].lstrip().startswith(("query ", "query("))):
            output = run_read(command, path, cwd=self.repo, payload=body.encode(), timeout=120)
            return json.loads(output)
        result = subprocess.run(
            command, cwd=self.repo, capture_output=True, text=True, timeout=120, input=body,
        )
        if result.returncode:
            raise ValueError(result.stderr.strip() or f"GitHub request failed for {path}")
        if method != "DELETE":
            return json.loads(result.stdout)

    def pages(self, path, field=None):
        sep = "&" if "?" in path else "?"
        batches = self.api(f"{self.prefix}/{path}{sep}per_page=100", paginate=True)
        return [row for page in batches for row in (page[field] if field else page)]

    def reference(self, iid):
        return f"#{iid}"

    def repository(self, query, **variables):
        owner, name = self.project.split("/")
        result = self.threads.query(query, owner=owner, name=name, **variables)
        repo = result["repository"]
        if not repo or repo["nameWithOwner"].lower() != self.project.lower():
            raise ValueError("unexpected GitHub repository")
        self.identify(repo["id"], result["viewer"]["id"])
        return repo

    def list_open(self):
        def page(cursor):
            return self.repository(OPEN_REQUESTS, after=cursor)["pullRequests"]

        return [listed(pr, self.project) for pr in requests(page)]

    def author_snapshot(self, iid):
        """Use dispatch's check rollups on both sides of one live discussion read."""
        def read():
            pr = self.repository(STACK_MEMBER, number=iid)["pullRequest"]
            if not pr or pr["iid"] != iid:
                raise ValueError("missing or unexpected GitHub pull request")
            if pr["state"] != "OPEN":
                return None
            return revision(listed(pr, self.project), self.merge_base)

        item = read()
        if item:
            notes = self.discussions(iid)
            if read() != item:
                raise ValueError("pull request changed during author snapshot")
            item["discussions"] = notes
        return item

    def batch(self, rows, submit, bases):
        # The advertised base and the live ref can differ. Compare both to
        # the same head concurrently, once per distinct pair.
        pairs = {}

        def merge_base(tip, head):
            if (tip, head) in bases:
                return bases[tip, head]
            return pairs[tip, head].result()

        for start in range(0, len(rows), 10):
            group = rows[start:start + 10]
            page = submit(self.threads.batch, [r["iid"] for r in group])
            for row in group:
                head = row["head"]
                if row["source_repository"] and head:
                    for tip in (row["advertised"], row["tip"]):
                        if tip and (tip, head) not in bases and (tip, head) not in pairs:
                            pairs[tip, head] = submit(self.compare, tip, head)
            for row in group:
                yield row, submit(revision, row, merge_base), submit(self.feedback, row, page)

    def feedback(self, row, page):
        iid = row["iid"]
        pr = page.result()[f"pr{iid}"]
        if (not pr or pr["number"] != iid or pr["headRefOid"] != row["head"]
                or pr["headRefName"] != row["source_branch"]
                or pr["baseRefName"] != row["target_branch"]):
            raise ValueError("PR changed during inventory")
        if any(pr[k]["pageInfo"]["hasNextPage"] for k in ("reviews", "comments")):
            return self.discussions(iid)
        page = pr["reviewThreads"]
        rows = []
        if page["nodes"] or page["pageInfo"]["hasNextPage"]:
            rows = self.threads.list(iid, first=page)
        for group in ("comments", "reviews"):
            for node in pr[group]["nodes"]:
                user = dict(id=(node["author"] or {}).get("id", "deleted"))
                if group == "reviews":
                    if node["state"] == "PENDING":
                        continue
                    note = dict(id=node["id"], author=user, body="", review_state=node["state"])
                else:
                    if not node["databaseId"]:
                        return self.discussions(iid)
                    note = dict(id=node["databaseId"], author=user, body=node["body"],
                                created_at=node["createdAt"])
                rows.append(dict(id=f"{group}:{note['id']}", status="comment", notes=[note]))
        return rows

    def approved(self, item):
        # Reviews arrive oldest first. A later comment leaves a decision intact.
        decisions = {}
        for thread in item["discussions"]:
            for note in thread["notes"]:
                state = note.get("review_state")
                reviewer = note["author"]["id"]
                if (state in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")
                        and reviewer not in ("deleted", item["author"]["id"])):
                    decisions[reviewer] = state
        return "APPROVED" in decisions.values()

    @property
    def project_id(self):
        return self.target["id"]

    def matches_origin(self, url):
        return github_project(url) == self.project.lower()

    def source_requests(self, source):
        owner = self.project.split("/")[0]
        query = quote(f"{owner}:{source}", safe="")
        for pr in self.pages(f"pulls?state=open&head={query}"):
            yield branch_request(pr)

    def create_mr(self, source, target, title, description, draft):
        request = dict(head=source, base=target, title=title, body=description, draft=draft)
        return dict(iid=self.api(f"{self.prefix}/pulls", payload=request)["number"])

    def update_text(self, row, changes):
        payload = changes.copy()
        if "description" in payload:
            payload["body"] = payload.pop("description")
        self.api(f"{self.prefix}/pulls/{row['iid']}", payload=payload, method="PATCH")

    def set_draft(self, iid, draft):
        _, pr = self.read(iid)
        action = "convertPullRequestToDraft" if draft else "markPullRequestReadyForReview"
        query = ("mutation($id:ID!) { " + action +
                 "(input:{pullRequestId:$id}) { pullRequest { id isDraft } } }")
        result = self.api("graphql", payload=dict(query=query, variables={"id": pr["node_id"]}))
        if result.get("errors") or not result.get("data"):
            raise CheckError(f"could not change draft state of {pr['html_url']}")
        updated = result["data"][action]["pullRequest"]
        if updated["id"] != pr["node_id"] or updated["isDraft"] != draft:
            raise CheckError(f"unexpected draft state of {pr['html_url']}")

    def publication(self, iid, target_tip):
        data, pr = self.read(iid)
        # Compare the pinned target with the PR head even when base.sha lags.
        return dict(branch_request(pr), state=data["state"], head=data["head"],
                    base=self.merge_base(target_tip, data["head"]),
                    title=data["title"], description=data["description"] or "")

    def read(self, iid):
        pr = self.api(f"{self.prefix}/pulls/{iid}")
        return metadata(pr, self.project, iid), pr

    def branch_tip(self, branch):
        ref = self.api(f"{self.prefix}/git/ref/heads/{quote(branch, safe='/')}")
        if ref["ref"] != f"refs/heads/{branch}" or ref["object"]["type"] != "commit":
            raise ValueError("unexpected GitHub branch reference")
        return ref["object"]["sha"]

    def compare(self, target_tip, head):
        result = self.api(f"{self.prefix}/compare/{target_tip}...{head}?per_page=1")
        return result["merge_base_commit"]["sha"]

    def diff_refs(self, data, pr):
        # base.sha belongs to the advertised PR diff and may lag the live ref.
        if pr["base"]["sha"]:
            base = self.merge_base(pr["base"]["sha"], data["head"])
            return dict(base=base, head=data["head"]), None
        return None, None

    def ci_evidence(self, pr, head, *, summary):
        if summary or not head:
            return None, None
        return self.commit_checks(head), pr.get("merge_commit_sha")

    def parents_of(self, merge):
        commit = self.api(f"{self.prefix}/git/commits/{merge}")
        return [parent["sha"] for parent in commit["parents"]]

    def merge_checks(self, pr, merge):
        return self.commit_checks(merge)

    def commit_checks(self, sha) -> CheckResult:
        endpoint = f"commits/{sha}"
        evidence = []
        states = set()
        try:
            checks = self.pages(f"{endpoint}/check-runs?filter=latest", "check_runs")
            for run in checks:
                if run["head_sha"] != sha:
                    raise ValueError("GitHub returned checks for a different SHA")
                status = run["conclusion"] or run["status"]
                states.add(status)
                evidence.append(dict(kind="check", name=run["name"], state=status,
                                     url=run["html_url"]))
            # Statuses arrive newest first. Superseded attempts do not decide the rollup.
            contexts = set()
            for row in self.pages(f"{endpoint}/statuses"):
                if row["context"] in contexts:
                    continue
                contexts.add(row["context"])
                states.add(row["state"])
                evidence.append(dict(kind="status", name=row["context"], state=row["state"],
                                     url=row["target_url"]))
            workflows = set()
            for run in self.pages(f"actions/runs?head_sha={sha}", "workflow_runs"):
                if run["head_sha"] != sha:
                    raise ValueError("GitHub returned a workflow run for a different SHA")
                key = (run["workflow_id"], run["event"])
                if key not in workflows:
                    workflows.add(key)
                    states.add(run["conclusion"] or run["status"])
                    evidence.append(dict(kind="workflow", name=run["name"],
                                         state=run["conclusion"] or run["status"],
                                         url=run["html_url"]))
        except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
            evidence.append(dict(kind="unavailable", error=str(error)))
            states.add("unknown")
        return CheckResult(commit=sha, evidence=evidence, state=rollup(states),
                           url=f"https://github.com/{self.project}/commit/{sha}/checks")

    def diff(self, iid, diff_id):
        item, pr = self.observe_request(iid)
        version = item["version"]
        if not version or version["id"] != diff_id:
            raise ValueError("GitHub no longer serves the pinned pull request diff")
        files = self.pages(f"pulls/{iid}/files")
        if self.observe_request(iid)[0] != item:
            raise ValueError("pull request changed while reading files")
        if (len(files) != pr["changed_files"]
                or len({row["filename"] for row in files}) != len(files)):
            raise ValueError("incomplete GitHub file list, inspect the pinned diff locally")
        patches = []
        for row in files:
            path, status = row["filename"], row["status"]
            patches.append(Patch(
                old_path=None if status == "added" else row.get("previous_filename", path),
                new_path=None if status == "removed" else path, patch=row.get("patch"),
            ))
        return item["diff"], patches

    def discussions(self, iid):
        rows = self.threads.list(iid)
        sources = (("issue", f"issues/{iid}/comments"), ("review", f"pulls/{iid}/reviews"))
        for group, path in sources:
            for row in self.pages(path):
                if group == "review" and row["state"] == "PENDING":
                    continue
                note = public_note(row)
                if group == "review":
                    note.update(id=row["node_id"], commit=row["commit_id"],
                                review_state=row["state"], review_id=str(row["id"]))
                rows.append(dict(id=group + ":" + row["node_id"], notes=[note], status="comment"))
        return rows

    def placement(self, anchor, refs, patches):
        if anchor is None:
            raise ValueError("GitHub findings require a quote anchor in a changed file")
        pos = locate(anchor, refs, patches, self.repo)
        if pos:
            # GitHub uses the destination path for both sides of a rename.
            right = "new_line" in pos
            return dict(path=pos["new_path"], head=refs["head"], side="RIGHT" if right else "LEFT",
                        line=pos["new_line" if right else "old_line"]), None
        side = anchor.get("side", "new")
        matches = [p for p in patches if p[side + "_path"] == anchor["path"]]
        if len(matches) != 1:
            raise ValueError("GitHub findings require a unique changed file on the selected side")
        path = matches[0]["new_path"] or matches[0]["old_path"]
        return dict(path=path, head=refs["head"]), anchor

    def create_thread(self, iid, refs, finding):
        position = finding["position"]
        if position["head"] != refs["head"]:
            raise ValueError("GitHub finding targets a different commit")
        payload = dict(body=finding["body"], commit_id=refs["head"], path=position["path"])
        if "line" in position:
            payload.update(line=position["line"], side=position["side"])
        else:
            payload["subject_type"] = "file"
        root = self.api(f"{self.prefix}/pulls/{iid}/comments", payload=payload)
        # REST returns a comment ID. Resolution needs the GraphQL thread ID.
        for thread in self.threads.list(iid):
            if thread["notes"][0]["id"] == root["id"]:
                return thread
        raise ValueError("GitHub thread not confirmed yet, refresh discussions")

    def post_note(self, iid, body):
        return public_note(self.api(f"{self.prefix}/issues/{iid}/comments", payload={"body": body}))

    def edit_note(self, iid, note_id, body):
        return public_note(self.api(f"{self.prefix}/issues/comments/{note_id}",
                                    payload={"body": body}, method="PATCH"))

    def delete_note(self, iid, note_id):
        self.api(f"{self.prefix}/issues/comments/{note_id}", payload={}, method="DELETE")

    def reply(self, iid, discussion_id, body):
        return self.threads.reply(iid, discussion_id, body)

    def resolve(self, iid, discussion_id):
        return self.threads.resolve(iid, discussion_id)


def rollup(states):
    if states & {"failure", "error", "timed_out", "action_required", "startup_failure"}:
        return "failed"
    if "in_progress" in states:
        return "running"
    if states & {"pending", "queued", "requested", "waiting", "expected"}:
        return "pending"
    if "cancelled" in states:
        return "cancelled"
    if states and states <= {"success", "neutral", "skipped"}:
        return "passed" if "success" in states else "skipped"
    return "unknown"
