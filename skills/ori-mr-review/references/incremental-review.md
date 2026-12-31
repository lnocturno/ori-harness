# Review a changed MR version

Take OLD_BASE and OLD from the claim's `previous_version` (merge base and
head), and NEW_BASE and NEW from the pinned current version. If a required
Git object is unavailable after fetching, or the new series replaces the
reviewed feature, run `ori mr review promote-full IID --token TOKEN` and
follow the full review procedure. Run comparisons from the repository root.

- **Same base.** Review
  `git diff --no-relative --ignore-submodules=none OLD NEW`, including after an amend, squash
  or several pushes. If the head trees match, select `empty` only when the
  monitor accepts it. Use the appropriate file scope when coverage is
  outstanding, even on an empty amend. With an accepted empty plan, reconcile open threads and finish.
- **Changed base.** Give the reviewers both pinned ranges. Compare the MR's
  combined diffs
  (`git diff --no-relative --ignore-submodules=none OLD_BASE OLD` and
  `git diff --no-relative --ignore-submodules=none NEW_BASE NEW`).
  Use `git range-diff --no-relative --ignore-submodules=none OLD_BASE..OLD NEW_BASE..NEW`
  to locate rewritten, added and dropped patches. Inspect conflict resolutions and changes between
  the bases that affect the series' callers or assumptions at NEW. Target-only
  edits stay outside the findings unless their interaction with the series
  creates a defect. Even matching patches can behave differently on the new base.

Run the [independent file reviewers](full-review.md) and any assigned
Threads reviewer together. Choose kernel scope on updates using the same
criteria as on the initial review. Give each file reviewer the complete
current range and both versions. Focus on the update, including removed
changes, while looking for previously missed defects throughout the series.
Distinguish issues introduced by the update from those already present on
the earlier head. Attribute findings against the pinned MR base.
The monitor reuses equivalent patches before scheduling. A changed SHA
alone cannot authorize reusing reports or posting to old coordinates.
Use the returned plan and current pinned SHA for every write.

**`threads`** reads the full discussions and `seen_at` values for its assigned
`thread_ids` from the assignment journal using `show` with each `T-` ID. The coordinator handles late
registrations and reopenings in `recheck_threads` separately. Reassess
each original trigger at NEW, including fixes outside the commented lines.
Return one verdict per thread (fixed, withdrawn, partial, unchanged or
unverified), the evidence and any remaining trigger. Use `withdrawn`
when you can demonstrate that the original finding
was mistaken. Check the author's argument independently against the code.
A disagreement alone leaves the finding open.

Process the assigned IDs in order. Save each verdict immediately with
`ori journal --assignment FILE verdict ID --json` using the bare discussion
ID. Pipe one JSON object with `status`, `evidence` (pinned code and reasoning),
`remaining` (trigger or uncertainty, null for fixed or withdrawn) and the
inspected discussion's `seen_at`. Use `unverified` for insufficient evidence.
If the assignment itself is unreadable, stop and report the error.
Return only `ids` with the observation receipts for this attempt.

Reconcile the thread verdicts with the file reviewers' observations before
completing the review.
