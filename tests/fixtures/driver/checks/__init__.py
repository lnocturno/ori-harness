from ori.check.checks import KernelCheckPlanner
from ori.check.common import read_object
from ori.check.kunit import KUnit
from ori.check.kunit_tree import verify_suites
from ori.check.project import ProjectChecks
from ori.osak.plan import ScanPolicy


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
                       kunit=KUnit(unused, unused, verify))
