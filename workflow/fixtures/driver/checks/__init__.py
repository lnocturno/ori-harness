from ori_check.checks import KernelCheckPlanner
from ori_check.common import read_object
from ori_check.kunit import KUnit
from ori_check.kunit_tree import verify_suites
from ori_check.project import ProjectChecks
from ori_check.scans import ScanPolicy


def unused(*args, **kwargs):
    raise AssertionError("the fixture has no live guest")


def verify(directory, manifest, status, *, fields):
    guest = directory / "guest"
    result = read_object(guest / "result.json")
    if result["status"] != ("FAIL" if status else "PASS"):
        raise ValueError("guest verdict differs from its exit status")
    verify_suites(result, guest)


OSAK = ProjectChecks(scans=ScanPolicy(variants=(("smatch", "scripts/variant.patch"),)))
CHECKS = ProjectChecks(planner=KernelCheckPlanner, gitlinks=OSAK.gitlinks,
                       kunit=KUnit(unused, unused, unused, verify))
