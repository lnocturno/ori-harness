"""The checkout suite exercises the pinned OSA-K CLI."""

from ori.check.commands import CommandHooks
from ori.check.project import ProjectChecks
from ori.check.readiness import require_zstd

CHECKS = ProjectChecks(hooks={"python": CommandHooks(probe=require_zstd)})
