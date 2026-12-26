# Develop SCST patches

Read the selected tree's `AGENTS.md`, the affected component guides and
`CONTRIBUTING.md`. Track SCST contracts across the core, handlers, transports
and user-space consumers. Respect the live-host restrictions. Keep module
signing keys private and generated outputs out of patches.

Before each commit run `gofmt -w` on changed regular Go files, including new
files and rename destinations. Inspect the result and stage only the intended
hunks. Add focused regression coverage for behavior changes. Follow the
component guidance for KUnit and Ginkgo. Running tests or building SCST
requires an explicit request.

Follow the [series rules](series.md) for individual commits.
`ori-check` runs SCS and validates the diff and all non-merge commit messages.
