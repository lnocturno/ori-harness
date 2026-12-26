"""Show the runner's ordered routes and distinguish limits from host observations."""

import os
import time

from ori.check.profile import configured_host, routes
from ori.common.git import CheckError
from ori.common.table import table

from . import doctor, history, live


def describe(name, host):
    image = host.image
    return dict(name=name, target=host.target, cpus=host.cpus, ram_gib=host.ram_gib,
                guest_cpus=host.guest_cpus, guest_mib=host.guest_mib,
                image=str(image) if image else None,
                readable=image.is_file() and os.access(image, os.R_OK) if image else None)


def config(args):
    data, names = live.configured_hosts(args.config)
    default = data.get("default")
    profiles = data.get("profiles", {})
    if not isinstance(profiles, dict) or (default is not None and (
            not isinstance(default, str) or default not in profiles)):
        raise ValueError(f"invalid profiles or default in {args.config}")
    if args.profile and args.profile not in profiles:
        raise CheckError(f"unknown host profile {args.profile!r}")
    selected = [args.profile] if args.profile else profiles
    plans = {name: routes(data, name) for name in selected}
    labels = {label for hosts, _ in plans.values() for label, _ in hosts}
    hosts = []
    for name in names:
        if args.profile and name not in labels:
            continue
        try:
            hosts.append(describe(name, configured_host(data["hosts"][name])))
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(f"invalid host {name!r}: {error}") from error

    targets = {h.target: label for entries, _ in plans.values() for label, h in entries}
    if not args.profile:
        targets.update({target: name for name, target in names.items()})
    if args.extended:
        live_hosts = doctor.inspect_hosts(targets)
        facts = {target: row["machine"] for target, row in live_hosts.items() if "machine" in row}
        issues = [f"{target}: {row['error']}" for target, row in live_hosts.items()
                  if "error" in row]
    else:
        facts = history.capacities(targets)
        issues = []

    results = []
    for profile, (entries, parallel) in plans.items():
        candidates = []
        for label, host in entries:
            row = describe(label, host)
            if host.target in facts:
                try:
                    effective = host.resolve(facts[host.target])
                    row["budget"] = dict(cpus=effective.cpus, ram_gib=effective.ram_gib)
                except ValueError as error:
                    issues.append(f"{profile}: {error}")
            candidates.append(row)
        results.append(dict(name=profile, parallel=parallel, hosts=candidates))

    all_rows = hosts + [row for plan in results for row in plan["hosts"]]
    missing = {row["image"] for row in all_rows if row["readable"] is False}
    issues.extend(f"unreadable image {path}" for path in sorted(missing))
    return dict(status="INCOMPLETE" if issues else "PASS", config=str(args.config.expanduser()),
                default=default, hosts=hosts, profiles=results, issues=issues,
                source="live" if args.extended else "reports", capacity=facts)


def limits(row):
    if not row:
        return "-"
    return f"{row['cpus'] or 'auto'}/{row['ram_gib'] or 'auto'}"


def guest(row):
    return f"{row['guest_cpus'] or '-'}/{row['guest_mib'] or '-'}"


def mode(row):
    return "native" if not row["image"] else "container" if row["readable"] else "missing image"


def display(result):
    print(f"Config  {result['config']}    Default  {result['default'] or '-'}")
    online = result["source"] == "live"
    print("Capacity, limits and budgets in CPUs/GiB    Guest in vCPUs/MiB")
    print()
    hosts = [("HOST", "SSH TARGET", "MODE", "LIMIT", "GUEST",
              "LIVE" if online else "LAST SEEN", "KERNEL" if online else "REPORT TIME")]
    images = set()
    for host in result["hosts"]:
        facts = result["capacity"].get(host["target"])
        detail = "-"
        if facts:
            detail = facts["kernel"] if online else time.strftime(
                "%Y-%m-%d %H:%M", time.localtime(facts["at"]))
        hosts.append((host["name"], host["target"], mode(host), limits(host), guest(host),
                      limits(facts), detail))
        if host["image"]:
            images.add(host["image"])
    table(hosts)
    print("\nRoutes in selection order   * default")
    rows = [("PROFILE", "PARALLEL", "#", "HOST", "SSH TARGET", "LIMIT", "GUEST",
             "LIVE BUDGET" if online else "EST. BUDGET")]
    for profile in result["profiles"]:
        mark = "* " if profile["name"] == result["default"] else "  "
        for index, row in enumerate(profile["hosts"], 1):
            rows.append((mark + profile["name"], profile["parallel"], index, row["name"],
                         row["target"], limits(row), guest(row), limits(row.get("budget"))))
            if row["image"]:
                images.add(row["image"])
    table(rows)
    if images:
        print()
        table([("CONTAINER IMAGE",), *((path,) for path in sorted(images))])
    if result["issues"]:
        print()
        table([("DIAGNOSTIC",), *((issue,) for issue in result["issues"])])
