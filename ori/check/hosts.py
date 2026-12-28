"""Read the workstation inventory and pin the destination of a single run."""

import os
import re
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path


@dataclass(frozen=True)
class Budget:
    cpus: int
    ram_gib: int
    reserve_gib: int


@dataclass(frozen=True)
class Host:
    name: str
    target: str
    max_cpus: int | None = None
    max_memory_gib: int | None = None

    def resolve(self, caps):
        cpus = min(self.max_cpus or caps["cpus"], caps["cpus"])
        total = caps["ram_gib"]
        reserve = max(2, (total + 15) // 16)
        if total <= reserve:
            raise ValueError(f"{self.target}: {total} GiB cannot cover the host RAM reserve")
        return Budget(cpus, min(self.max_memory_gib or total, total - reserve), reserve)


@dataclass(frozen=True)
class Config:
    default_host: str
    hosts: dict[str, Host]
    kunit: dict[str, int]


def config_path():
    root = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return root / "ori-check/config.toml"


def settings(name, data, allowed):
    if not isinstance(data, dict):
        raise ValueError(f"expected a table for {name}")
    unknown = data.keys() - allowed
    if unknown:
        raise ValueError(f"unknown settings in {name}: {sorted(unknown)}")
    for key, value in data.items():
        if key != "ssh" and (type(value) is not int or value < 1):
            raise ValueError(f"{name}.{key} must be a positive integer")


def load_config(path):
    data = tomllib.loads(path.expanduser().read_text())
    unknown = data.keys() - {"default_host", "hosts", "kunit"}
    if unknown:
        raise ValueError(f"unknown settings in {path}: {sorted(unknown)}")
    entries = data.get("hosts")
    if not isinstance(entries, dict) or not entries:
        raise ValueError(f"no configured hosts in {path}")
    hosts = {}
    targets = set()
    for name, spec in entries.items():
        if not re.fullmatch(r"[a-zA-Z0-9_][\w.-]*", name):
            raise ValueError(f"invalid host name {name!r}")
        settings(f"hosts.{name}", spec, {"ssh", "max_cpus", "max_memory_gib"})
        target = spec.get("ssh")
        if not isinstance(target, str) or not re.fullmatch(r"[a-zA-Z0-9_][\w.@-]*", target):
            raise ValueError(f"invalid SSH target {target!r} for {name!r}")
        if target in targets:
            raise ValueError(f"duplicate SSH target {target!r}")
        targets.add(target)
        hosts[name] = Host(name, target, spec.get("max_cpus"), spec.get("max_memory_gib"))
    default = data.get("default_host")
    if not isinstance(default, str) or default not in hosts:
        raise ValueError(f"default_host must name a configured host in {path}")
    size = data.get("kunit", {})
    settings("kunit", size, {"cpus", "memory_gib"})
    return Config(default, hosts, {"cpus": 8, "memory_gib": 8, **size})


def ceiling(configured, requested):
    if configured is None or requested is None:
        return configured or requested
    return min(configured, requested)


def run_settings(args, project):
    config = load_config(args.config)
    name = config.default_host if args.host is None else args.host
    if name not in config.hosts:
        raise ValueError(f"unknown host {name!r}")
    host = config.hosts[name]
    host = replace(host, max_cpus=ceiling(host.max_cpus, args.max_cpus),
                   max_memory_gib=ceiling(host.max_memory_gib, args.max_memory_gib))
    options = dict(only=args.only, timeout=args.timeout, parallel=args.parallel,
                   max_cpus=host.max_cpus, max_memory_gib=host.max_memory_gib)
    if not args.osak and project.checks.kunit:
        options["kunit"] = dict(cpus=args.kunit_cpus or config.kunit["cpus"],
                                memory_gib=args.kunit_memory_gib or config.kunit["memory_gib"])
    elif not args.osak and (args.kunit_cpus or args.kunit_memory_gib):
        raise ValueError(f"{project.name} has no KUnit guest")
    return host, options
