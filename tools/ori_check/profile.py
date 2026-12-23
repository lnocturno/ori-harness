"""Resolve only user-configured SSH targets and bound every per-host allocation."""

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


def load_profile(args):
    data = tomllib.loads(args.config.expanduser().read_text())
    name = args.profile or data.get("default")
    requested = set(args.target or ())
    allowed = set()
    try:
        profile = data["profiles"][name]
        transport = profile.get("transport", "rsync")
        if transport != "rsync":
            raise ValueError(f"unknown transport {transport!r} in profile {name!r}")
        parallel = number(profile, "parallel")
        hosts = []
        for entry in profile["hosts"]:
            spec = {**data["hosts"][entry["host"]], **entry}
            target = spec["ssh"]
            if not re.fullmatch(r"[a-zA-Z0-9_][\w.@-]*", target):
                raise ValueError(f"invalid SSH target {target!r}")
            if target in allowed:
                raise ValueError(f"duplicate host {target!r} in profile {name!r}")
            allowed.add(target)
            if requested and target not in requested:
                continue
            cpus = None if spec["cpus"] == "auto" else number(spec, "cpus")
            ram = None if spec["ram_gib"] == "auto" else number(spec, "ram_gib")
            if args.jobs:
                cpus = min(args.jobs, cpus or args.jobs)
            image = Path(spec["image"]).expanduser() if "image" in spec else None
            if args.osak:
                hosts.append(Host(target, cpus, ram, None, None, image))
                continue
            guest = args.guest_cpus
            if guest is None and "guest_cpus" in spec:
                guest = number(spec, "guest_cpus")
            if guest and cpus is not None and args.guest_cpus is None:
                guest = min(guest, cpus)
            mib = args.memory or (number(spec, "guest_mib") if "guest_mib" in spec else None)
            hosts.append(Host(target, cpus, ram, guest, mib, image))
    except (KeyError, TypeError) as exc:
        raise ValueError(f"invalid profile {name!r} in {args.config}: {exc}") from exc
    extra = requested - allowed
    if extra:
        raise ValueError(f"target outside profile {name!r}: {sorted(extra)}")
    if not hosts:
        raise ValueError(f"no allowed hosts for profile {name!r} and target {args.target!r}")
    return name, hosts, min(parallel, args.parallel or parallel)
