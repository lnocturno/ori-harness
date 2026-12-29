# Accept the SCST workflow

Use this procedure to accept a new harness revision. Record
the harness commit, OSA-K pin, SCST branch, merge base and checked head.
For each step record the result and its evidence. Mark skipped work as
untested. Delivery alone leaves acceptance open.

## Exercise an isolated installation

Run `make test` in the harness checkout. These scenarios use disposable repositories.

| Scenario | Evidence |
| --- | --- |
| [Installed commands](../tests/cli/test_scst_project.py) | Setup links both maintenance skills. The installed runner plans SCST checks and the review and publication guides target the same GitHub repository. |
| [Collection and reuse](../tests/check/test_scst_history.py) | Missing stages, damaged evidence and newer failures block a full PASS. |
| [Publication](../tests/cli/test_mr_github_publish.py) | A full report reaches a local origin and a simulated GitHub PR. A later KUnit failure during preparation stops the push. |
| Mixed queues and reviews | A disabled project stays out of scheduled work. Review receipts and discussion changes survive subsequent polls. |

## Check the workstation and worker

After integration, refresh the installation from the harness main checkout
with `python3 install.py setup`. Follow [SCST setup](SCST.md)
and keep `review = "off"` and `autofix = false` in the registry.
Start a fresh chat in the bound clone.

1. Inspect `ori project doctor scst --json`, including the `review`, `publish` and
   `check` entries under `projects.scst.readiness`. Check the branch prefix and SCS wrapper. Confirm
   `ori audit projects` points to the intended primary checkout and branch.
2. Use `$ori-dev` and `$ori-series` for a local change. Confirm the
   prepared tree matches the delivered tree, the branch points to the
   prepared head and the caller's edits are intact. Save the new head
   after any rewrite.
3. Set `branch` to the prepared local branch and `host` to the name of
   a configured worker with the SCST Smatch variant. From the bound clone,
   preview that commit and run the requested checks.

```sh
head=$(git rev-parse --verify "refs/heads/$branch^{commit}")
base=$(git merge-base master "$head")
ori check plan --ref "$head" --base "$base" --format json
ori check --fresh --ref "$head" --base "$base" --host "$host"
```

Save the directory as `report`. Inspect the SCST stages,
including Conform, SCS, the Checkpatch diff under `scripts/policy`, the
userspace and KUnit builds, guest suites, KTAP and teardown. GitHub PR
CI builds production modules in the Debian packaging job. Confirm that
all local check stages name the same worker. Verify the saved verdict
with the exact base and tip.

```sh
ori report verify "$report" --branch "$branch" --head "$head" --base "$base"
ori check --reuse --base "$base" --ref "$head" --host "$host"
```

Exercise `ori osak` separately when validating analyzer changes.
Inspect the shared compiler export and native reports.

## Check integrations

- For maintenance, request a read-only
  kernel inventory and a QLogic import plan. Verify publication sources,
  release pins and the upstream range. For audit,
  follow a scoped finding through assessment and, when requested, local
  repair. Keep the audit ID, finding ID and resulting branch.
- For a GitHub review, inspect the queue with `ori mr review status`.
  Run `ori mr review show IID` on a known fork PR, then request drafts only.
  Check the pinned repositories, range and thread states.
  Record live writes only on an authorized task. Verify an English header
  and a distinct receipt for each finding. Check that the PR has no summary
  alongside findings and that the next push schedules a new assignment.
  Verify one status comment when all agent threads are clear.
- For an authorized publication, use `$ori-mr-publish` with the checked
  head and full report. Confirm the origin branch tip, target, PR URL and
  state. If creation is interrupted, keep the plan and attempt file for
  `ori mr publish verify --plan PLAN --json`.

## Scheduled monitoring

Keep monitoring disabled until explicitly authorized. Review `review`, `autofix`,
`review_existing` and the permissions of each scheduled chat before
enabling automation. Queue membership grants no publication rights.
