# Review a changed MR version

Take OLD_BASE and OLD from the claim's `previous_version` (merge base and
head), and NEW_BASE and NEW from the pinned current version. If a required
Git object is unavailable after fetching, or the new series replaces the
reviewed feature, run `ori mr review promote-full IID --token TOKEN` and
follow the full review procedure. Run comparisons from the repository root.

- **Same base.** Review
  `git diff --no-relative --ignore-submodules=none OLD NEW`, including after an amend, squash
  or several pushes. If the head trees match, select `empty` only when the
  monitor accepts it. Outstanding coverage requires `standard` even on an
  empty amend. With an accepted empty plan, reconcile open threads and finish.
- **Changed base.** Give the reviewers both pinned ranges. Compare the MR's
  combined diffs
  (`git diff --no-relative --ignore-submodules=none OLD_BASE OLD` and
  `git diff --no-relative --ignore-submodules=none NEW_BASE NEW`).
  Use `git range-diff --no-relative --ignore-submodules=none OLD_BASE..OLD NEW_BASE..NEW`
  to locate rewritten, added and dropped patches. Inspect conflict resolutions and changes between
  the bases that affect the series' callers or assumptions at NEW. Target-only
  edits stay outside the findings unless their interaction with the series
  creates a defect. Even matching patches can behave differently on the new base.

Run only `ready_roles` with the [shared brief](../SKILL.md#shared-reviewer-brief).
Run `series` and `threads` independently in parallel when the plan assigns both.
With no open agent threads, run only `series` for a nonempty comparison.
The previous version tracks the last accepted Series across partial reviews.
If Series has never succeeded, examine the entire current range as well as
the update, including any removed changes.

**`threads`** reads the full discussions and `seen_at` values for the plan's
`thread_ids` from the assignment journal using `show` with each `T-` ID. The coordinator handles late
registrations and reopenings in `recheck_threads` separately. Reassess
each original trigger at NEW, including fixes outside the commented lines.
Return one verdict per thread (fixed, withdrawn, partial, unchanged or
unverified), the evidence and any remaining trigger. Use `withdrawn`
when you can demonstrate that the original finding
was mistaken. Check the author's argument independently against the code.
A disagreement alone leaves the finding open.
For the `threads` receipt include `thread_verdicts` keyed by every discussion
ID in the plan's `thread_ids`. Include `status`, `evidence` (pinned code
and reasoning), `remaining` (trigger or uncertainty, null for fixed or withdrawn) and the
inspected discussion's `seen_at`. If an assigned thread is missing from
that `show`, return `unverified`, describe the missing evidence and omit
`seen_at`.
On resume read these decisions from the receipt and reconcile newer replies
or reopens before acting.

**`series`** gets the comparison above and the plan's path inventory.
Review the changes since the previous review, including tests and changes
unrelated to discussions. Report what the update introduced, reintroduced
or worsened with evidence of the old and new behavior and impact.
For each `carried_paths` entry inspect the **entire current series change**
to that file
(`git diff --no-relative --ignore-submodules=none NEW_BASE NEW -- PATH`), even if
the latest push left it untouched or one of the original rounds read it.
Preserve the original attribution. Under `coverage` list paths examined
over their full assigned range in `reviewed` and map all others to reasons
in `skipped`.

Once the assigned results are available, reconcile the thread verdicts with the Series
findings and finish.
