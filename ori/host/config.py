"""Show the same local inventory used by both runners."""

from dataclasses import asdict

from ori.check.hosts import load_config
from ori.common.git import CheckError


def config(args):
    data = load_config(args.config)
    return dict(status="PASS", config=str(args.config.expanduser()), default_host=data.default_host,
                kunit=data.kunit, hosts=[asdict(host) for host in data.hosts.values()])


def select_hosts(args):
    data = load_config(args.config)
    if args.host is None:
        return data, list(data.hosts.values())
    if args.host not in data.hosts:
        raise CheckError(f"unknown host {args.host!r}")
    return data, [data.hosts[args.host]]
