from ori_check.checks import KernelCheckPlanner
from ori_check.kunit import KUnit
from ori_check.project import ProjectChecks


def unused(*args, **kwargs):
    raise AssertionError("this fixture only plans a guest")


OSAK = ProjectChecks()
CHECKS = ProjectChecks(planner=KernelCheckPlanner, gitlinks=OSAK.gitlinks,
                       kunit=KUnit(unused, unused, unused, unused))
