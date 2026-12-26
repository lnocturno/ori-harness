"""Show the runner's ordered routes and distinguish limits from host observations."""

from ori.check.profile import configured_host, routes
from ori.common.git import CheckError

from . import history, inspection, live


def describe(name, host):
    return dict(name=name, target=host.target, cpus=host.cpus, ram_gib=host.ram_gib,
                guest_cpus=host.guest_cpus, guest_mib=host.guest_mib)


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
        live_hosts = inspection.inspect_hosts(targets)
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

    return dict(status="INCOMPLETE" if issues else "PASS", config=str(args.config.expanduser()),
                default=default, hosts=hosts, profiles=results, issues=issues,
                source="live" if args.extended else "reports", capacity=facts)
