## Attribute and rank findings

Compare the pinned base and head. When the claim supplies a list in
`allowed_attributions`, each public finding must name one of those causes.
Keep all other findings private.

- `introduced` means the defect appeared in the series. Show what triggers
  it at head and what prevented it at base.
- `worsened` means the series made an existing problem worse. Show which
  change added a caller, relaxed a precondition or made the outcome more
  severe. A claim about frequency needs evidence.
- `preexisting` means the same failure was reachable under the same
  conditions at base in code touched by the series.
- `unrelated` identifies a separate defect found while tracing the series.
  Keep these private where the project requires it.

If the origin is unclear, explain the uncertainty and omit attribution
where project policy permits it. Keep hypotheses among open questions.

Use `high` priority for a reachable failure with serious consequences,
`medium` for a material correctness or coverage gap and `low` for a defect
with limited impact. Set `blocker` only when a fix is needed before merge.
Explain what would break if merged as-is. Assess this independently of
priority and whether the defect is new. Set `test` for a defect in the
test itself.

Rate the likelihood of hitting the defect in one execution of the affected
operation under normal operating conditions. For a test defect, consider one
execution of the affected test. Use one of these values for `likelihood`:

- `high` when an ordinary invocation is sufficient or most invocations hit the defect.
- `medium` when it takes a particular input or state known to occur regularly.
- `low` when evidence shows that the triggering condition is rare.
- `unknown` when the path is reachable but its frequency is unknown. An error
  path or a race alone does not establish that the defect is rare.

## Publish new findings

After consolidating the passes, publish blockers first. Within each group,
order by priority, putting production defects before test-only defects at equal
priority. Write in the project language and use a collegial tone. Use the
same language for replies and any public coverage gaps. Open with the concrete
conditions and observable consequence. Identify the input, failure or order
of events the defect requires. Support any likelihood estimate with the
evidence for those conditions. Explain the series' role and a supported fix.
Indicate when it belongs in a separate MR.

Supply unsigned prose in `body`. The formatter builds the bold header in
this order using `review_language`. It includes the optional blocker flag,
priority, attribution when known, optional test label and likelihood.
The default likelihood is unknown. Put any supporting evidence in the body.

```json
{"priority":"medium","attribution":"introduced","test":true,"likelihood":"unknown","body":"If cleanup finishes before the scan begins, this test passes without exercising the overlap."}
```

Pipe this object to `ori mr review format-finding` for an offline draft.
For an anchored draft, use `preview-thread` below. For drafts only, include
verified model IDs in `models`. Publication signs a finding with its recorded
reviewer evidence. Return the formatted Markdown and any resolved position.

## Reviewer models

Pass the returned UUID or full agent path. The CLI reads the completed
turn of the unique direct child or the current chat's active turn for a
reply. A runtime reroute takes precedence. Saving observations and recording
interruptions also capture available model metadata for the issued reviewer.
This never counts as a completed pass.
If local evidence is unavailable, supply `--model ID` only with independent
verification. Omit unknown models. Do not search session logs manually.

## Reconcile a cause with the discussion history

Before publishing new findings, read the latest open and resolved discussions
from all authors and compare their causes with the candidates. If a new reply
or reopening changes a decision, read that discussion again before acting.

- An open thread already describing the cause, trigger and consequence covers
  the finding. An unchanged risk accepted or deferred in a closed thread stays
  closed, including when its author gave no reason.
- For a recurrence, cite the intervening fix and the change that brought the
  defect back. For a known defect with a newly reachable path or materially
  worse consequence, show what the earlier decision covered and what changed
  since. Link the old discussion and publish the distinct change. For example,
  an extra scan previously accepted during recovery may now run on each I/O.
- Within an authorized open agent thread, resolve a verified fix or
  withdraw a mistaken finding once its questions are answered. Explain the
  evidence for a withdrawal. A decision to accept risk or defer work does
  not disprove a finding. For a partial fix, reply with the remaining
  trigger and location when this adds information. An uncertain verdict stays
  open. Human-created and resolved discussions remain under their owners.

## Publish one thread

Place one independently verified finding under `finding`.
Use `anchor` to quote consecutive full source lines verbatim, including
indentation and omitting diff prefixes. Use the head path by default, or
the base path and `"side":"old"` for removed code. Give the symbol when known.

```json
{
  "finding": {
    "priority": "high",
    "attribution": "introduced",
    "body": "The last put can free the command before the following access. Save the result before dropping the reference."
  },
  "anchor": {"path": "src/example.c", "quote": "\tput_cmd(cmd);", "symbol": "finish_cmd"}
}
```

Pipe the envelope to `ori mr review preview-thread IID DIFF_ID` for
read-only placement. Take `DIFF_ID` from `diff.id`. GitHub serves the
current PR patch. For a historical GitHub review use an offline draft
and verify both endpoints locally.
An inline position requires a unique match in the entire pinned file on
the same line as the diff hunk.

- GitLab falls back to a general thread with the supplied location.
  For an intentionally general finding omit `anchor` and give the location
  in the body.
- GitHub requires an anchor in a changed file. A missing or ambiguous
  line opens a file thread with the supplied location. If the file cannot
  be verified, keep the finding pending and find a supported anchor. Never
  fall back to a PR summary or guess a line.

Before each confirmation read `ori mr review show IID --token TOKEN`.
Compare the pinned proof with current code and all discussions. Handle
`recheck_threads` first. Group duplicates. Confirm one pending candidate
with the envelope on stdin and the top-level `discussion_at` from that read.

```sh
ori mr review confirm IID CANDIDATE --token TOKEN --discussion-at DIGEST --reason "Evidence checked"
ori mr review publish-ready IID --token TOKEN
```

Explain the verification in the private reason. Confirmation saves the exact
draft, location and inspected revision locally. Delivery records the
published decision. Refresh after each write. Link to the root URL on
GitHub or `<MR URL>#note_<root_note>` on GitLab.

Publish the verified threads first. If `note_due` is true, run
`publish-ready` once more after the batch, with no confirmed finding
waiting. This places one progress report after the findings. On resume,
finish the outstanding batch before dispatch. Completion shows a report
for partial coverage or a full review with no open agent findings.

When `publication_due` is set, inspect the saved decision and current
permissions. Use `publish-ready` to finish unchanged authorized work.
It can also retire a previous revision's report before the first pass.
Refresh after any write before confirming a new finding. For a
changed snapshot, reassess and confirm again or record another decision.
For `pending_publications`, refresh to reconcile markers before any retry.
Only after verifying a write was unsent and still applies, use
`publish-ready IID --token TOKEN --retry MARKER`. Discard a verified unsent
obsolete intent with `ori mr review discard-publication IID MARKER --token TOKEN`.
Leave uncertain outcomes pending. Never transfer authorization across pushes.

## Account for candidates

For a claimed code review, settle every ID in the claimed `show.pending_candidates`
before completion. After reconciling publications, pipe a batch of decisions
to `ori mr review decide IID --token TOKEN`. Copy each exact ID from
`show.pending_candidates` for undecided observations. For a duplicate of
an already decided primary, look up its `candidate` ID in
`show.review_plan.passes.decisions`. Journal numbers can span multiple requests.

```json
{
  "O-1": {"status":"published","discussion":"discussion-id-from-receipt"},
  "O-2": {"status":"duplicate","candidate":"O-1"},
  "O-3": {"status":"duplicate","discussion":"existing-discussion-id","discussion_at":"inspected-digest"},
  "O-4": {"status":"rejected","reason":"The caller already checks lag."},
  "O-5": {"status":"deferred","reason":"Need the pinned caller contract."}
}
```

For `published`, use the confirmed publication receipt on this version even
if the discussion has since disappeared. Completion reports missing threads.
For `duplicate`, use a decided primary candidate or a visible discussion with
non-system messages. Copy its `id` and `discussion_at` from the same claimed
`show` that you read. If the discussion changes or disappears before
completion, inspect the current messages and reassess the affected IDs in
claimed `show` before resubmitting the decision.
Explain each rejection or deferral.
A deferred ID stays pending until replaced with a final decision. If blocked,
release the claim and report what evidence is missing.

For an authorized reply, pipe unsigned Markdown to
`ori mr review reply IID THREAD --token TOKEN --seen-at SEEN_AT [--model ID]`.
[Model attribution](#reviewer-models) is automatic. The monitor always signs the reply
and never inherits the original reviewers' models.

For an authorized resolution, run `ori mr review resolve IID THREAD --token TOKEN`.
Resolution requires a current `fixed` or `withdrawn` verdict. For an author
objection, check the exact trigger on the pinned version. Use `withdrawn` with
evidence and null `remaining` only if that check disproves the finding. If
the objection leaves a real trigger, explain it and leave the thread open.
The monitor binds the threads
reviewer's verdicts to the discussions assigned to that pass. For each ID in
the claimed `show` output's `recheck_threads`, inspect the pinned code and discussion.
Pipe the reviewed verdict object (`status`, `evidence`,
`remaining`) to `ori mr review thread-verdict IID THREAD --seen-at SEEN_AT
--token TOKEN` using that discussion's `seen_at`. A confirmed monitor reply
by itself preserves an existing verdict. If the discussion changed while
drafting a reply, read it again before responding. After an uncertain
response, retry with the original text, model option and `seen_at` to recover its receipt.
