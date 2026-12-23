"""Validate native KUnit case counts, suite inventory and KTAP completions."""


def case_counts(group, examples):
    """Count leaf cases, including parameterized tests, without counting their parents."""
    if not isinstance(group, dict):
        raise ValueError("invalid KUnit group")
    cases, children = group.get("test_cases"), group.get("sub_groups")
    if not isinstance(cases, list) or not isinstance(children, list):
        raise ValueError("incomplete KUnit test tree")
    if not isinstance(group.get("name"), str) or not group["name"]:
        raise ValueError("missing KUnit group name")
    counts = dict(passed=0, failed=0, skipped=0, crashed=0, errors=0)
    outcomes = {"PASS": "passed", "FAIL": "failed", "SKIP": "skipped"}
    for case in cases:
        if (not isinstance(case, dict) or not isinstance(case.get("name"), str)
                or not case["name"] or case.get("status") not in ("PASS", "FAIL", "SKIP")):
            raise ValueError("incomplete KUnit case")
        counts[outcomes[case["status"]]] += 1
        if case["status"] == "FAIL" and examples is not None and len(examples) < 12:
            examples.append(case["name"])
    for child in children:
        for key, count in case_counts(child, examples).items():
            counts[key] += count
    total = sum(counts.values())
    if not total or not same_counts(group.get("misc"), dict(tests=total, **counts)):
        raise ValueError(f"inconsistent KUnit counts in {group.get('name')}")
    return counts


def same_counts(actual, expected):
    return actual == expected and all(type(value) is int for value in actual.values())


def verify_suites(result, directory, examples=None):
    tree = result.get("tests")
    counts = case_counts(tree, examples)
    verdict = "FAIL" if counts["failed"] else "PASS" if counts["passed"] else "SKIP"
    if (not same_counts(result.get("counts"), counts) or verdict != result.get("test_status")
            or (result["status"] == "PASS" and counts["skipped"])):
        raise ValueError("KUnit totals disagree with the test tree")
    suites = result.get("suites")
    if (not isinstance(suites, list) or not suites or tree["test_cases"]
            or not all(isinstance(s, str) and s for s in suites)
            or len(suites) != len(set(suites)) or type(result.get("suite_count")) is not int
            or len(suites) != result["suite_count"]
            or sorted(suites) != sorted(child["name"] for child in tree["sub_groups"])):
        raise ValueError("KUnit suite inventory differs from the test tree")
    files = list((directory / "ktap").glob("*.ktap"))
    if {p.stem for p in files} != set(suites):
        raise ValueError("KTAP inventory differs from the KUnit suites")
    failed = {child["name"] for child in tree["sub_groups"] if child["misc"]["failed"]}
    for path in files:
        lines = path.read_text().splitlines()
        prefix = "not ok" if path.stem in failed else "ok"
        if not lines or lines[-1].strip() != f"{prefix} 1 {path.stem}":
            raise ValueError(f"missing matching KTAP completion for {path.stem}")
