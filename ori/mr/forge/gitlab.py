"""Access GitLab merge requests through the checkout's origin."""

import json
import os
import re
import shutil
import subprocess
import sys
import time
from http.client import responses
from urllib.parse import quote, urlencode, urlsplit

from ori.common.git import CheckError
from ori.mr.forge.origin import project_from_origin
from ori.mr.forge.pages import requests
from ori.mr.model import CheckResult, DiffRefs, Discussion, Finding, Note, Patch
from ori.mr.review.anchors import locate
from ori.mr.snapshot import ReviewSnapshots, attach_ci, describe_request

OPEN_REQUESTS = """
query Inventory($path: ID!, $after: String) {
  currentUser { id }
  project(fullPath: $path) {
    id fullPath
    mergeRequests(first: 30, after: $after, state: opened, sort: CREATED_ASC) {
      pageInfo { hasNextPage endCursor }
      nodes {
        iid title webUrl draft createdAt author { id username name }
        sourceProject { id } targetProject { id } sourceBranch targetBranch
        diffHeadSha diffRefs { baseSha startSha headSha }
        headPipeline { sha status path mergeRequestEventType }
        approvedBy(first: 2) { nodes { id } }
      }
    }
  }
}
"""


def read_failure(error):
    """Return a cacheable reason and whether a second read could help."""
    if isinstance(error, subprocess.TimeoutExpired):
        return f"timed out after {error.timeout}s", True

    # glab can echo arbitrary response text, URLs and credentials. Only keep
    # the HTTP status or a known transport error, never a partial page.
    message = " ".join((error.stderr or b"").decode(errors="replace").split())
    statuses = re.findall(r"\bHTTP ([45][0-9]{2})\b", message)
    if statuses:
        code = int(statuses[-1])
        return f"HTTP {code} {responses.get(code, '')}".rstrip(), code in {
            408, 429, 500, 502, 503, 504,
        }
    for reason in ("connection reset by peer", "connection refused", "unexpected EOF",
                   "TLS handshake timeout", "i/o timeout", "context deadline exceeded",
                   "connection timed out", "temporary failure in name resolution"):
        if reason in message:
            return reason, True
    if re.search(r"\bEOF\.?$", message):
        return "unexpected EOF", True
    for reason in ("no such host", "certificate signed by unknown authority",
                   "certificate has expired", "failed to read configuration"):
        if reason in message:
            return reason, False
    return f"exit status {error.returncode}", False


def numeric_id(node, kind):
    prefix = f"gid://gitlab/{kind}/"
    value = node["id"]
    if (not isinstance(value, str) or not value.startswith(prefix)
            or not value[len(prefix):].isdecimal()):
        raise ValueError(f"invalid GitLab {kind} ID")
    return int(value[len(prefix):])


def listed(row, host, project_id):
    if numeric_id(row["targetProject"], "Project") != project_id:
        raise ValueError("unexpected GitLab target project")
    source = row["sourceProject"]
    author = dict(row["author"], id=numeric_id(row["author"], "User"))
    return dict(
        iid=int(row["iid"]), title=row["title"], web_url=row["webUrl"], draft=row["draft"],
        created_at=row["createdAt"], author=author, state="open", description=None,
        source_repository=(f"gitlab/{host}/{numeric_id(source, 'Project')}" if source else None),
        target_repository=f"gitlab/{host}/{project_id}",
        source_branch=row["sourceBranch"], target_branch=row["targetBranch"],
        head=row["diffHeadSha"], refs=row["diffRefs"], approvals=row.get("approvedBy"),
        pipeline=row["headPipeline"],
    )


class GitLab(ReviewSnapshots):
    diff_wait = 30
    draft_prefix = re.compile(r"^(?:draft:|\[draft\]|\(draft\))\s*", re.IGNORECASE)

    def __init__(self, repo, *, inventory=False):
        url = subprocess.check_output(
            ["git", "-C", repo, "remote", "get-url", "origin"], text=True
        ).strip()
        self.host, self.project = project_from_origin(url)
        self.repo = repo
        self.merge_bases = {}
        if not shutil.which("glab"):
            raise ValueError("install the GitLab CLI (glab) to read merge requests")
        self.scope = None
        if not inventory:
            project = self.get("/projects/" + quote(self.project, safe=""))
            self.squash_option = project.get("squash_option")
            self.identify(project["id"], self.get("/user")["id"])

    def identify(self, project_id, user_id):
        scope = f"gitlab/{self.host}/{project_id}/{user_id}"
        if self.scope and self.scope != scope:
            raise ValueError("GitLab project or account changed during inventory")
        self.scope = scope
        self.project_id = project_id
        self.user_id = user_id
        self.mrs = f"/projects/{project_id}/merge_requests"

    def environment(self):
        # glab keys credentials by hostname and configures the API port separately.
        origin = urlsplit("//" + self.host)
        env = {**os.environ, "GITLAB_HOST": origin.hostname}
        if origin.port is not None:
            env["GITLAB_API_HOST"] = self.host
        return env

    def get(self, path, *, paginate=False, **params):
        if paginate:
            params.setdefault("per_page", 100)
        endpoint = path.lstrip("/")
        if params:
            endpoint += "?" + urlencode(params)
        return self.read_api(endpoint, paginate=paginate)

    def read_api(self, endpoint, *, paginate=False, variables=None):
        command = ["glab", "api", "--method"]
        if endpoint == "graphql":
            command.extend(["POST", endpoint, "--input", "-"])
            payload = json.dumps(dict(query=OPEN_REQUESTS, variables=variables)).encode()
        else:
            command.append("GET")
            if paginate:
                command.extend(["--paginate", "--output", "ndjson"])
            command.append(endpoint)
            payload = b""

        for attempt in (1, 2):
            try:
                output = subprocess.check_output(
                    command, cwd=self.repo, env=self.environment(), input=payload,
                    stderr=subprocess.PIPE, timeout=120 if paginate else 30,
                )
                break
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
                reason, transient = read_failure(error)
                if not transient or attempt == 2:
                    path = endpoint.partition("?")[0]
                    suffix = " after two attempts" if attempt == 2 else ""
                    raise subprocess.SubprocessError(f"glab {path}{suffix}: {reason}") from None
                time.sleep(1)

        if paginate:
            return [json.loads(line) for line in output.splitlines()]
        return json.loads(output)

    def reference(self, iid):
        return f"!{iid}"

    def list_open(self):
        def page(cursor):
            result = self.read_api("graphql", variables=dict(path=self.project, after=cursor))
            if result.get("errors") or not result.get("data"):
                raise ValueError(f"GitLab inventory query failed: {result.get('errors')}")
            data = result["data"]
            project = data["project"]
            if not project or project["fullPath"].lower() != self.project.lower():
                raise ValueError("unexpected GitLab repository")
            self.identify(numeric_id(project, "Project"), numeric_id(data["currentUser"], "User"))
            return project["mergeRequests"]

        return [listed(row, self.host, self.project_id) for row in requests(page)]

    def batch(self, rows, submit, bases):
        tips = {branch: submit(self.branch_tip, branch)
                for branch in dict.fromkeys(r["target_branch"] for r in rows)}

        def merge_base(tip, head):
            return bases.get((tip, head)) or self.merge_base(tip, head)

        def revision(row):
            refs = row["refs"] or {}
            mr = dict(iid=row["iid"], diff_refs={k + "_sha": refs.get(k + "Sha")
                                                 for k in ("base", "head", "start")})
            item = describe_request(row, lambda branch: tips[branch].result(),
                                    lambda: self.diff_refs(row, mr), merge_base)
            item["approvals"] = row["approvals"]
            pipeline = row["pipeline"]
            if pipeline:
                report = pipeline_result(pipeline)
                if path := pipeline["path"]:
                    report["url"] = f"https://{self.host}{path}"
                synthetic = pipeline["mergeRequestEventType"] in ("MERGED_RESULT", "MERGE_TRAIN")
                attach_ci(item, None if synthetic else report,
                          report["commit"] if synthetic else None,
                          self.parents_of, lambda sha: report)
            return item

        for row in rows:
            yield row, submit(revision, row), submit(self.discussions, row["iid"])

    def approved(self, item):
        # Two distinct approvers suffice even if the request author is one of them.
        approvers = item["approvals"]
        if not approvers or not isinstance(approvers.get("nodes"), list):
            raise ValueError("GitLab omitted approvers")
        return any(numeric_id(user, "User") != item["author"]["id"] for user in approvers["nodes"])

    def discussion_path(self, iid, discussion_id):
        return f"{self.mrs}/{iid}/discussions/{quote(discussion_id, safe='')}"

    def discussion(self, iid, discussion_id):
        data = self.get(self.discussion_path(iid, discussion_id))
        return discussion_item(data)

    def discussions(self, iid):
        rows = self.get(f"{self.mrs}/{iid}/discussions", paginate=True)
        return [discussion_item(d) for d in rows]

    def post_note(self, iid, body):
        return note_item(self.post(f"{self.mrs}/{iid}/notes", {"body": body}))

    def edit_note(self, iid, note_id, body):
        note = self.post(f"{self.mrs}/{iid}/notes/{note_id}", {"body": body}, method="PUT")
        return note_item(note)

    def placement(self, anchor, refs, patches):
        position = locate(anchor, refs, patches, self.repo) if anchor is not None else None
        return position, None if position else anchor

    def create_thread(self, iid, refs: DiffRefs, finding: Finding) -> Discussion:
        payload = {"body": finding["body"]}
        if pos := finding.get("position"):
            if pos["base"] != refs["base"] or pos["head"] != refs["head"]:
                raise ValueError("inline position does not match the claimed diff")
            payload["position"] = dict(
                position_type="text", base_sha=refs["base"],
                start_sha=refs["start"], head_sha=refs["head"],
                old_path=pos["old_path"], new_path=pos["new_path"],
                **{k: pos[k] for k in ("old_line", "new_line") if k in pos},
            )
        return discussion_item(self.post(f"{self.mrs}/{iid}/discussions", payload))

    def reply(self, iid, discussion_id, body):
        path = self.discussion_path(iid, discussion_id)
        return note_item(self.post(path + "/notes", {"body": body}))

    def resolve(self, iid, discussion_id):
        path = self.discussion_path(iid, discussion_id)
        return discussion_item(self.post(path, {"resolved": True}, method="PUT"))

    def diff(self, iid, diff_id) -> tuple[DiffRefs, list[Patch]]:
        number = str(diff_id)
        if not number.isascii() or not number.isdecimal():
            raise ValueError("expected a GitLab diff version number")
        detail = self.get(f"{self.mrs}/{iid}/versions/{number}")
        if str(detail["id"]) != number:
            raise ValueError("unexpected GitLab diff version")
        refs = DiffRefs(id=detail["id"], base=detail["base_commit_sha"],
                        start=detail["start_commit_sha"], head=detail["head_commit_sha"])
        return refs, [
            Patch(old_path=None if d.get("new_file") else d["old_path"],
                  new_path=None if d.get("deleted_file") else d["new_path"],
                  patch=None if d.get("too_large") or d.get("collapsed") else d.get("diff"))
            for d in detail["diffs"]
        ]

    def post(self, path, payload, *, method="POST"):
        output = subprocess.check_output(
            ["glab", "api", "--method", method, path.lstrip("/"), "--input", "-"],
            cwd=self.repo,
            env=self.environment(),
            input=json.dumps(payload).encode(),
            timeout=30,
        )
        return json.loads(output)

    def read(self, iid):
        return self.metadata(iid, self.get(f"{self.mrs}/{iid}"))

    def metadata(self, iid, mr):
        if mr["iid"] != iid or mr["target_project_id"] != self.project_id:
            raise ValueError("merge request does not belong to the selected repository")
        source = mr["source_project_id"]
        return dict(
            iid=iid, title=mr["title"], description=mr.get("description"), web_url=mr["web_url"],
            author=author_item(mr["author"]), draft=mr["draft"], head=mr.get("sha"),
            state={"opened": "open", "merged": "merged"}.get(mr["state"], "closed"),
            source_repository=f"gitlab/{self.host}/{source}" if source else None,
            target_repository=f"gitlab/{self.host}/{self.project_id}",
            source_branch=mr["source_branch"], target_branch=mr["target_branch"],
            labels=mr.get("labels"), milestone=(mr.get("milestone") or {}).get("title"),
        ), mr

    def branch_tip(self, branch):
        path = f"/projects/{self.project_id}/repository/branches/{quote(branch, safe='')}"
        ref = self.get(path)
        if ref["name"] != branch:
            raise ValueError("unexpected GitLab branch reference")
        return ref["commit"]["id"]

    def compare(self, target_tip, head):
        path = f"/projects/{self.project_id}/repository/merge_base"
        return self.get(f"{path}?refs[]={target_tip}&refs[]={head}")["id"]

    def diff_refs(self, data, mr):
        versions = self.get(f"{self.mrs}/{mr['iid']}/versions", per_page=1)
        latest = versions[0] if versions else {}
        refs = mr.get("diff_refs") or {}
        if all(latest.get(k + "_commit_sha") and latest[k + "_commit_sha"] == refs.get(k + "_sha")
               for k in ("base", "start", "head")):
            diff = DiffRefs(id=latest["id"], base=refs["base_sha"], start=refs["start_sha"],
                            head=refs["head_sha"])
            if latest.get("created_at"):
                diff["created_at"] = latest["created_at"]
            return diff, latest["id"]
        return None, None

    def ci_evidence(self, mr, head, *, summary):
        pipeline = mr.get("head_pipeline")
        report = pipeline_result(pipeline)
        if (not summary and report and head and report["commit"] != head
                and pipeline.get("source") == "merge_request_event"):
            return report, report["commit"]
        return report, None

    def author_snapshot(self, iid):
        # GitLab includes the head pipeline in the MR response.
        return self.review_snapshot(iid)

    def parents_of(self, merge):
        commit = self.get(f"/projects/{self.project_id}/repository/commits/{merge}")
        return commit["parent_ids"]

    def merge_checks(self, mr, merge):
        return pipeline_result(mr["head_pipeline"])

    def matches_origin(self, url):
        return project_from_origin(url) == (self.host, self.project)

    def source_requests(self, source):
        if self.squash_option not in {"never", "default_off", "default_on"}:
            raise CheckError(f"project cannot confirm optional squash: {self.squash_option}")
        return self.get(
            self.mrs, paginate=True, state="opened", source_branch=source, scope="all"
        )

    def create_mr(self, source, target, title, description, draft):
        return self.post(self.mrs, dict(
            source_branch=source, target_branch=target,
            title=("Draft: " if draft else "") + title, description=description, squash=False,
        ))

    def update_text(self, row, changes):
        payload = changes.copy()
        if "title" in payload and row["draft"]:
            payload["title"] = "Draft: " + payload["title"]
        if "lock_version" in row:
            payload["lock_version"] = row["lock_version"]
        self.post(f"{self.mrs}/{row['iid']}", payload, method="PUT")

    def disable_squash(self, iid):
        self.post(f"{self.mrs}/{iid}", {"squash": False}, method="PUT")

    def set_draft(self, iid, draft):
        subprocess.run(
            ["glab", "mr", "update", str(iid), "-R", f"https://{self.host}/{self.project}",
             "--draft" if draft else "--ready", "--yes"],
            cwd=self.repo, env=self.environment(), check=True, stdout=sys.stderr, timeout=30,
        )

    def publication(self, iid, target_tip):
        mr = self.get(f"{self.mrs}/{iid}")
        refs = mr.get("diff_refs") or {}
        title = self.draft_prefix.sub("", mr["title"]) if mr["draft"] else mr["title"]
        return dict(mr, state="open" if mr["state"] == "opened" else "closed",
                    head=mr["sha"] if refs.get("head_sha") == mr["sha"] else None,
                    base=refs.get("base_sha"), squash=mr["squash_on_merge"],
                    title=title, description=mr["description"] or "")


def pipeline_result(pipeline) -> CheckResult | None:
    if not pipeline:
        return None
    status = (pipeline.get("status") or "").lower()
    state = {
        "success": "passed", "failed": "failed", "canceled": "cancelled", "skipped": "skipped",
        "running": "running", "created": "pending", "preparing": "pending", "pending": "pending",
        "waiting_for_resource": "pending", "scheduled": "pending", "manual": "pending",
        "waiting_for_callback": "pending", "canceling": "running",
    }.get(status, "unknown")
    return CheckResult(commit=pipeline.get("sha"), state=state, url=pipeline.get("web_url"))


def author_item(author):
    return {key: author[key] for key in ("id", "username", "name") if key in author}


def note_item(raw) -> Note:
    fields = ("id", "body", "system", "resolved", "resolved_at", "created_at", "updated_at")
    note = {key: raw[key] for key in fields if key in raw}
    note["author"] = author_item(raw["author"])
    if raw.get("resolved_by"):
        note["resolved_by"] = author_item(raw["resolved_by"])
    if pos := raw.get("position"):
        note["position"] = {
            k: pos[k] for k in ("old_path", "new_path", "old_line", "new_line")
            if pos.get(k) is not None
        }
        note["position"].update(
            {key: pos[key + "_sha"] for key in ("base", "head") if pos.get(key + "_sha")}
        )
    return note


def discussion_item(discussion) -> Discussion:
    resolvable = [n for n in discussion["notes"] if n.get("resolvable")]
    status = "comment"
    if resolvable:
        status = "resolved" if all(n["resolved"] for n in resolvable) else "open"
    return Discussion(id=discussion["id"], status=status,
                      notes=[note_item(n) for n in discussion["notes"]])
