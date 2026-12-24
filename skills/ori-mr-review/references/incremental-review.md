# Review a changed MR version

Take OLD_BASE and OLD from the claim's `previous_version` (merge base and
head), and NEW_BASE and NEW from the pinned current version. If a required
Git object is unavailable after fetching, or the new series replaces the
reviewed feature, run `ori mr monitor promote-full IID --token TOKEN` and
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

Run only the reviewers in `ready_roles`. When there are open agent threads
at assignment, `threads` runs alongside `delta`. Otherwise only `delta` runs. Give each
the shared MR context without the kernel guides.

**Verify thread fixes.** Use the plan's `thread_ids`. Give the reviewer their
replies and `seen_at` values from the same claimed snapshot. The
coordinator handles later reopenings and late registrations of older threads
listed in `recheck_threads` without
expanding the pass assignment. Trace each original trigger at NEW, including
fixes outside the commented lines. Return one verdict per thread (fixed,
withdrawn, partial, unchanged or unverified), the evidence and any remaining
trigger. Use `withdrawn` when you can demonstrate that the original finding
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

**Review new changes.** Supply the comparison above. Examine the change in
the series, including tests and changes unrelated to discussions. Follow
affected callers, failure paths and consumers. Return defects the update
introduced, reintroduced or worsened, with the old and new behavior and
concrete impact. Give this reviewer the plan's path inventory. For each
`carried_paths` entry inspect the **entire current series change** to that
file
(`git diff --no-relative --ignore-submodules=none NEW_BASE NEW -- PATH`), even if
the latest push left it untouched or one of the two original rounds read it. Report defects from
these changes with their original attribution.
Account for every path under `coverage` in the delta pass report. List
examined paths in `reviewed` and map all others to reasons in `skipped`.
A path only counts as examined after the
reviewer has covered its assigned range.

Once the assigned results are available, reconcile the thread verdicts with the delta
findings and finish.
