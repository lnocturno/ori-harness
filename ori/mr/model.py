"""Review data shared by forge adapters, the local journal and reviewers."""

import hashlib
import json
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Literal, NotRequired, Protocol, TypedDict

Identifier = str | int


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


class DiffRefs(TypedDict):
    """Platform coordinates used to fetch a patch and place a comment."""

    id: Identifier
    base: str
    start: NotRequired[str]
    created_at: NotRequired[str]
    head: str


def diff_identity(refs: DiffRefs):
    """Only the version and commit coordinates pin a comment to a patch."""
    return refs["id"], refs["base"], refs.get("start"), refs["head"]


class Revision(TypedDict):
    """Identity of the code under review, independent of platform diff numbering."""

    id: str
    source_repository: str
    source_branch: str
    target_repository: str
    target_branch: str
    base: str
    head: str


LINEAGE = ("source_repository", "source_branch", "target_repository", "target_branch")


def revision(data, base) -> Revision:
    fields = {key: data[key] for key in LINEAGE}
    fields.update(head=data["head"], base=base)
    if not all(fields.values()):
        raise ValueError("incomplete review revision")
    return Revision(id=digest(fields), **fields)


def older(current, previous) -> bool:
    return ("order" in current and "order" in previous
            and current["order"] < previous["order"])


class Patch(TypedDict):
    """One side is absent for a creation or deletion. Missing hunks cannot anchor a quote."""

    old_path: str | None
    new_path: str | None
    patch: str | None


class GitLabPosition(TypedDict):
    old_path: str
    new_path: str
    base: str
    head: str
    old_line: NotRequired[int]
    new_line: NotRequired[int]


class GitHubPosition(TypedDict):
    path: str
    head: str
    side: NotRequired[Literal["LEFT", "RIGHT"]]
    line: NotRequired[int]


Position = GitLabPosition | GitHubPosition


class Author(TypedDict):
    id: Identifier
    username: NotRequired[str]
    name: NotRequired[str]


class Note(TypedDict):
    id: Identifier
    author: Author
    body: str
    system: NotRequired[bool]
    position: NotRequired[dict]
    url: NotRequired[str]
    review_id: NotRequired[str]
    review_state: NotRequired[str]
    commit: NotRequired[str]
    updated_at: NotRequired[str]
    created_at: NotRequired[str]
    resolved: NotRequired[bool]
    resolved_at: NotRequired[str | None]
    resolved_by: NotRequired[Author | None]


class Discussion(TypedDict):
    id: str
    status: Literal["open", "resolved", "comment"]
    outdated: NotRequired[bool]
    notes: list[Note]  # Root first.


class CheckResult(TypedDict):
    commit: str | None
    state: Literal["pending", "running", "passed", "failed", "cancelled", "skipped", "unknown"]
    url: str | None
    evidence: NotRequired[list[dict]]


class CI(CheckResult):
    current: bool


class MergeCI(CI):
    parents: NotRequired[list[str]]
    error: NotRequired[str]


class Request(TypedDict):
    iid: int
    draft: bool


class ListedRequest(Request):
    author: Author
    created_at: NotRequired[str]
    title: str
    web_url: str


class Snapshot(ListedRequest):
    description: str | None
    state: Literal["open", "closed", "merged"]
    version: Revision | None
    ci: CI | None
    diff: NotRequired[DiffRefs]
    order: NotRequired[int]
    target_tip: NotRequired[str]
    synthetic_ci: NotRequired[MergeCI]
    labels: NotRequired[list[str]]
    milestone: NotRequired[str]
    discussions: NotRequired[list[Discussion]]


class Finding(TypedDict):
    body: str
    position: NotRequired[Position]


class BranchRequest(Request):
    web_url: str
    source_project_id: Identifier | None
    target_project_id: Identifier
    source_branch: str
    target_branch: str


class PublishedRequest(BranchRequest):
    state: str
    title: str
    description: str
    head: str | None
    base: str | None
    squash: NotRequired[bool]


class PublicationForge(Protocol):
    repo: Path
    scope: str
    host: str
    project: str
    project_id: Identifier
    diff_wait: int
    draft_prefix: re.Pattern[str] | None

    def matches_origin(self, url: str) -> bool: ...
    def source_requests(self, source: str) -> Iterable[BranchRequest]: ...
    def publication(self, iid: int, target_tip: str) -> PublishedRequest: ...
    def create_mr(self, source: str, target: str, title: str, description: str,
                  draft: bool) -> dict: ...
    def update_text(self, row: PublishedRequest, changes: dict[str, str]) -> None: ...
    def set_draft(self, iid: int, draft: bool) -> None: ...


class InventoryForge(Protocol):
    """Submit independent reads for a project to the caller's bounded pool."""

    repo: Path
    scope: str
    project: str
    user_id: Identifier

    def reference(self, iid: int) -> str: ...
    def list_open(self) -> list[ListedRequest]: ...
    def batch(self, rows, submit, bases) -> Iterable[tuple]: ...
    def approved(self, item: Snapshot) -> bool: ...


class ReviewForge(Protocol):
    """Return the same discussion and note shapes on reads and acknowledged writes."""

    repo: Path
    scope: str  # Forge, host, target repository and authenticated account.
    project: str
    user_id: Identifier

    def reference(self, iid: int) -> str: ...
    def list_open(self) -> list[ListedRequest]: ...
    def pin_revision(self, iid: int) -> Snapshot: ...
    def discussion_snapshot(self, iid: int) -> Snapshot: ...
    def author_snapshot(self, iid: int) -> Snapshot | None: ...
    def review_snapshot(self, iid: int, *, pin: Snapshot | None = None) -> Snapshot: ...
    def diff(self, iid: int, diff_id: Identifier) -> tuple[DiffRefs, list[Patch]]: ...
    def reply(self, iid: int, discussion_id: str, body: str) -> Note: ...
    def resolve(self, iid: int, discussion_id: str) -> Discussion: ...
    def placement(self, anchor: dict | None, refs: DiffRefs | None,
                  patches: list[Patch]) -> tuple[Position | None, dict | None]: ...
    def create_thread(self, iid: int, refs: DiffRefs, finding: Finding) -> Discussion: ...
    def post_note(self, iid: int, body: str) -> Note: ...
    def edit_note(self, iid: int, note_id: Identifier, body: str) -> Note: ...
    def delete_note(self, iid: int, note_id: Identifier) -> None: ...


def model_ids(models):
    if not isinstance(models, list) or not all(
        isinstance(m, str) and re.fullmatch(r"[a-zA-Z0-9._:/-]+", m) for m in models
    ):
        raise ValueError("expected a list of model IDs")
    return list(dict.fromkeys(models))


class ReviewMessages(Protocol):
    language: str

    def format_finding(self, finding: dict, *, location: dict | None = None) -> str: ...
    def format_reply(self, body: str, *, model: str | None = None) -> str: ...
    def verification_notice(self, exhausted: bool) -> str: ...
    def superseded(self, body: str) -> str: ...
    def review_note(self, version: Revision, reviewed_from: str | None, *, passes: dict,
                    published: set[str], threads: dict[str, str | None],
                    pending: dict[str, str] | None = None,
                    automatic: bool = False, budget: dict | None = None) -> str | None: ...
