# Prepare SCST patches

Use local `master` for mainline work. Use an explicitly requested target
for other series. Read the selected revision's `CONTRIBUTING.md` and the
applicable component instructions. Write English kernel-style subjects
with the most specific registered prefix. Preserve attribution and explain
the motivation and observable effect of each change.

Keep upstream qla2xxx imports separate, retaining the original author, date,
attribution and upstream commit markers. Keep SCST adaptations and merge
resolutions distinct. Never squash these boundaries to simplify the series.

Local series preparation preserves the final tree. During `ori-check` the
worker runs Conform on every non-merge message in the series. A failure
blocks publication.

Keep the minimum test adaptation required by a changed interface with its
implementation. Group new KUnit coverage and helpers in one patch near the
end, followed by Ginkgo changes and then documentation. Keep coupled tool,
caller and documentation changes together where the component requires it.
