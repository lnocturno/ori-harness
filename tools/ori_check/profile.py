"""Resolve only user-configured SSH targets and bound every per-host allocation."""

import os
import re
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path


@dataclass(frozen=True)
class Host:
    target: str
    cpus: int | None
    ram_gib: int | None
    guest_cpus: int | None
    guest_mib: int | None
    image: Path | None
    reserve_gib: float = 0.5

    def resolve(self, caps):
        cpus = min(self.cpus or caps["cpus"], caps["cpus"])
        total = caps["ram_gib"]
        automatic = self.ram_gib is None
        reserve = max(2, (total + 15) // 16) if automatic else 2
        if total <= reserve:
            raise ValueError(f"{self.target}: {total} GiB cannot cover the host RAM reserve")
        return replace(
            self, cpus=cpus, ram_gib=min(self.ram_gib or total, total - reserve),
            reserve_gib=reserve if automatic else self.reserve_gib,
        )


def number(data, key):
    value = data[key]
    if type(value) is not int or value < 1:
        raise ValueError(f"{key} must be a positive integer")
    return value


def host_settings(hosts):
    settings = []
    for host in hosts:
        entry = dict(
            target=host.target,
            cpus=host.cpus,
            ram_gib=host.ram_gib,
            guest_cpus=host.guest_cpus,
            memory=host.guest_mib,
            image=None,
        )
        if host.image:
            entry["image"] = str(host.image)
            try:
                info = host.image.stat()
            except OSError:
                pass  # The controller can still select another available host.
            else:
                entry.update(image_size=info.st_size, image_mtime_ns=info.st_mtime_ns)
        settings.append(entry)
    return settings


def config_path():
    root = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return root / "ori-check/config.toml"


def ssh_target(spec):
    target = spec["ssh"]
    if not isinstance(target, str) or not re.fullmatch(r"[a-zA-Z0-9_][\w.@-]*", target):
        raise ValueError(f"invalid SSH target {target!r}")
    return target


def configured_host(spec, *, jobs=None, osak=False, guest_cpus=None, memory=None):
    target = ssh_target(spec)
    cpus = None if spec["cpus"] == "auto" else number(spec, "cpus")
    ram = None if spec["ram_gib"] == "auto" else number(spec, "ram_gib")
    if jobs:
        cpus = min(jobs, cpus or jobs)
    image = Path(spec["image"]).expanduser() if "image" in spec else None
    if osak:
        return Host(target, cpus, ram, None, None, image)
    if guest_cpus is None and "guest_cpus" in spec:
        guest_cpus = number(spec, "guest_cpus")
        if cpus is not None:
            guest_cpus = min(guest_cpus, cpus)
    mib = memory or (number(spec, "guest_mib") if "guest_mib" in spec else None)
    return Host(target, cpus, ram, guest_cpus, mib, image)


def routes(data, name, *, targets=None, **overrides):
    """Resolve named candidates in admission order with the runner's profile limits."""
    requested = set(targets or ())
    allowed = set()
    hosts = []
    try:
        profile = data["profiles"][name]
        transport = profile.get("transport", "rsync")
        if transport != "rsync":
            raise ValueError(f"unknown transport {transport!r} in profile {name!r}")
        parallel = number(profile, "parallel")
        for entry in profile["hosts"]:
            label = entry["host"]
            spec = {**data["hosts"][label], **entry}
            target = ssh_target(spec)
            if target in allowed:
                raise ValueError(f"duplicate host {target!r} in profile {name!r}")
            allowed.add(target)
            if not requested or target in requested:
                hosts.append((label, configured_host(spec, **overrides)))
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError(f"invalid profile {name!r}: {exc}") from exc
    extra = requested - allowed
    if extra:
        raise ValueError(f"target outside profile {name!r}: {sorted(extra)}")
    if not hosts:
        raise ValueError(f"no allowed hosts for profile {name!r} and target {targets!r}")
    return hosts, parallel


def load_profile(args):
    data = tomllib.loads(args.config.expanduser().read_text())
    name = args.profile or data.get("default")
    guest = {} if args.osak else dict(guest_cpus=args.guest_cpus, memory=args.memory)
    hosts, parallel = routes(data, name, targets=args.target, jobs=args.jobs, osak=args.osak,
                             **guest)
    return name, [host for _, host in hosts], min(parallel, args.parallel or parallel)
