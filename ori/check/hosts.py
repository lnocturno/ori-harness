"""Read the workstation inventory and pin the destination of a single run."""

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .resources import Budget


def cpu_percent(value):
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]*%", value):
        raise ValueError("CPUQuota must be a positive whole percentage, e.g. 800%")
    return int(value[:-1])


def memory_bytes(value):
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]*[MGT]", value):
        raise ValueError("MemoryMax must be a positive integer followed by M, G or T")
    return int(value[:-1]) << {"M": 20, "G": 30, "T": 40}[value[-1]]


def validate_systemd(values):
    settings("systemd", values, {"CPUQuota", "MemoryMax", "CPUWeight"})
    if "CPUQuota" in values:
        cpu_percent(values["CPUQuota"])
    if "MemoryMax" in values:
        memory_bytes(values["MemoryMax"])
    weight = values.get("CPUWeight", 100)
    if type(weight) is not int or not 1 <= weight <= 10000:
        raise ValueError("CPUWeight must be an integer from 1 to 10000")


@dataclass(frozen=True)
class Host:
    name: str
    target: str
    systemd: dict = field(default_factory=dict)

    def resolve(self, caps):
        parent = caps.get("slice_limits") or {}
        total = caps["ram_gib"]
        reserve = max(2, (total + 15) // 16)
        if total <= reserve:
            raise ValueError(f"{self.target}: {total} GiB cannot cover the host RAM reserve")
        cpu = caps["cpus"] * 100
        memory = (total - reserve) << 30
        if "CPUQuota" in self.systemd:
            cpu = min(cpu, cpu_percent(self.systemd["CPUQuota"]))
        if "MemoryMax" in self.systemd:
            memory = min(memory, memory_bytes(self.systemd["MemoryMax"]))
        return Budget(min(cpu, parent.get("cpu_percent", cpu)),
                      min(memory, parent.get("memory_bytes", memory)),
                      self.systemd.get("CPUWeight", 100))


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
        settings(f"hosts.{name}", spec, {"ssh", "systemd"})
        target = spec.get("ssh")
        if not isinstance(target, str) or not re.fullmatch(r"[a-zA-Z0-9_][\w.@-]*", target):
            raise ValueError(f"invalid SSH target {target!r} for {name!r}")
        if target in targets:
            raise ValueError(f"duplicate SSH target {target!r}")
        targets.add(target)
        systemd = spec.get("systemd", {})
        validate_systemd(systemd)
        hosts[name] = Host(name, target, systemd)
    default = data.get("default_host")
    if not isinstance(default, str) or default not in hosts:
        raise ValueError(f"default_host must name a configured host in {path}")
    size = data.get("kunit", {})
    settings("kunit", size, {"cpus", "memory_gib"})
    for key, value in size.items():
        if type(value) is not int or value < 1:
            raise ValueError(f"kunit.{key} must be a positive integer")
    return Config(default, hosts, {"cpus": 8, "memory_gib": 8, **size})


def run_settings(args, project):
    config = load_config(args.config)
    name = config.default_host if args.host is None else args.host
    if name not in config.hosts:
        raise ValueError(f"unknown host {name!r}")
    host = config.hosts[name]
    values = host.systemd.copy()
    for key, requested, parse in (("CPUQuota", args.cpu_quota, cpu_percent),
                                  ("MemoryMax", args.memory_max, memory_bytes)):
        if requested is not None and (key not in values or parse(requested) < parse(values[key])):
            values[key] = requested
    if args.cpu_weight is not None:
        values["CPUWeight"] = args.cpu_weight
    validate_systemd(values)
    host = Host(name, host.target, values)
    options = dict(only=args.only, timeout=args.timeout, systemd=values)
    if not args.osak and project.checks.kunit:
        options["kunit"] = dict(cpus=args.kunit_cpus or config.kunit["cpus"],
                                memory_gib=args.kunit_memory_gib or config.kunit["memory_gib"])
    elif not args.osak and (args.kunit_cpus or args.kunit_memory_gib):
        raise ValueError(f"{project.name} has no KUnit guest")
    return host, options
