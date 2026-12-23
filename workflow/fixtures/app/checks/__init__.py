from ori_check.checks import KernelCheckPlanner
from ori_check.kunit import KUnit
from ori_check.project import ProjectChecks
from ori_check.scans import ScanPolicy


def unused(*args, **kwargs):
    raise AssertionError("this fixture only plans a guest")


def verify_export(data):
    if not data["userspace_commands"] or not data["kernel_commands"]:
        raise ValueError("incomplete export")


OSAK = ProjectChecks(
    scans=ScanPolicy(check_export=verify_export, export_tools=("codec", "make", "gcc")),
    gitlinks={"lib": "app/lib"},
    packages={"codec": ("sample-core", "sample-io")},
)
CHECKS = ProjectChecks(planner=KernelCheckPlanner, gitlinks=OSAK.gitlinks,
                       kunit=KUnit(unused, unused, unused, unused))
