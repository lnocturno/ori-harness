"""SCST KUnit in QEMU and standalone source analysis."""

from ori_check.checks import KernelCheckPlanner
from ori_check.project import ProjectChecks
from ori_check.scans import ScanPolicy

from . import kunit


class Plan(KernelCheckPlanner):
    built_in = True


ANALYSIS = {"KUNIT_TEST": "y", "KUNIT_LABEL": "ALL"}


def environment(_kernel):
    return ANALYSIS.copy()


def verify_export(result):
    if not result["kernel_commands"] or not result["userspace_commands"]:
        raise ValueError("SCST requires both kernel and userspace compilation commands")
    variables = result["producer"]["variables"]
    if not ANALYSIS.items() <= variables.items():
        raise ValueError("SCST requires an export with all KUnit suites enabled")


OSAK = ProjectChecks(
    kernel_tree_env=("KDIR", "KVER"),
    scans=ScanPolicy(
        environment=environment,
        check_export=verify_export,
        variants=(("smatch", "scripts/sparse_smatch/patches/typeof-address-space.patch"),),
    ),
)

CHECKS = ProjectChecks(kernel_tree_env=OSAK.kernel_tree_env,
                       planner=Plan, kunit=kunit.POLICY)
