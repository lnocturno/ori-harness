"""Access pull requests in the bound GitHub target, including contributions from forks."""

import json
import subprocess
from urllib.parse import quote

from git_ops import CheckError

from mr.forge.github_threads import GitHubThreads, author
from mr.forge.origin import github_project
from mr.model import CheckResult, Patch
from mr.review.anchors import locate
from mr.snapshot import ReviewSnapshots, describe_request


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


def public_note(row):
    return dict(id=row["id"], author=author(row["user"]), body=row["body"] or "",
                url=row["html_url"], created_at=row.get("submitted_at", row.get("created_at")),
                updated_at=row.get("updated_at"))


class GitHub(ReviewSnapshots):
    host = "github.com"
    diff_wait = 0

    def __init__(self, repo, project):
        self.repo = repo
        self.project = project
        self.prefix = f"repos/{project}"
        target = self.api(self.prefix)
        if target["full_name"].lower() != project.lower():
            raise ValueError("GitHub repository differs from the configured target")
        self.target = target
        self.user_id = self.api("user")["node_id"]
        self.scope = f"github/github.com/{target['node_id']}/{self.user_id}"
        self.threads = GitHubThreads(self)
        self.merge_bases = {}

    def api(self, path, *, payload=None, paginate=False, method="POST"):
        command = ["gh", "api", "--hostname", "github.com", path]
        if paginate:
            command.extend(["--paginate", "--slurp"])
        if payload is not None:
            command.extend(["--method", method, "--input", "-"])
        result = subprocess.run(
            command, cwd=self.repo, capture_output=True, text=True, timeout=120,
            input=json.dumps(payload) if payload is not None else "",
        )
        if result.returncode:
            raise ValueError(result.stderr.strip() or f"GitHub request failed for {path}")
        return json.loads(result.stdout)

    def pages(self, path, field=None):
        sep = "&" if "?" in path else "?"
        batches = self.api(f"{self.prefix}/{path}{sep}per_page=100", paginate=True)
        return [row for page in batches for row in (page[field] if field else page)]

    def reference(self, iid):
        return f"#{iid}"

    def open_rows(self):
        return self.pages("pulls?state=open&sort=created&direction=asc")

    def list_open(self):
        return [dict(iid=row["number"], draft=row["draft"], author=author(row["user"]),
                     title=row["title"], web_url=row["html_url"], raw=row)
                for row in self.open_rows()]

    def batch(self, rows, submit):
        tips = {branch: submit(self.branch_tip, branch)
                for branch in dict.fromkeys(r["raw"]["base"]["ref"] for r in rows)}

        def revision(row):
            raw = row["raw"]
            data = metadata(raw, self.project, row["iid"])
            return describe_request(data, lambda branch: tips[branch].result(),
                                    lambda: self.diff_refs(data, raw), self.merge_base)

        for start in range(0, len(rows), 10):
            group = rows[start:start + 10]
            page = submit(self.threads.batch, [r["iid"] for r in group])
            for row in group:
                yield row, submit(revision, row), submit(self.feedback, row, page), None

    def feedback(self, row, page):
        iid = row["iid"]
        raw = row["raw"]
        pr = page.result()[f"pr{iid}"]
        if (not pr or pr["number"] != iid or pr["headRefOid"] != raw["head"]["sha"]
                or pr["headRefName"] != raw["head"]["ref"]
                or pr["baseRefName"] != raw["base"]["ref"]):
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

    def reply(self, iid, discussion_id, body):
        return self.threads.reply(iid, discussion_id, body)

    def resolve(self, iid, discussion_id):
        return self.threads.resolve(iid, discussion_id)


def rollup(states):
    if states & {"failure", "error", "timed_out", "action_required", "startup_failure"}:
        return "failed"
    if "in_progress" in states:
        return "running"
    if states & {"pending", "queued", "requested", "waiting"}:
        return "pending"
    if "cancelled" in states:
        return "cancelled"
    if states and states <= {"success", "neutral", "skipped"}:
        return "passed" if "success" in states else "skipped"
    return "unknown"
