"""Check SSH access and inspect the machine seen by the configured account."""

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from importlib.resources import files

from ori.common.ssh import ssh
from ori.common.table import table

from . import live
from .table import gib


def inspect_host(target):
    code = files("ori.host").joinpath("machine.py").read_text()
    code += "\nimport json\nprint(json.dumps(machine()))\n"
    command = ssh(target, ["python3", "-B", "-c", code])
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=10, text=True, errors="replace")
    except subprocess.TimeoutExpired:
        return dict(online=None, error="SSH or host inspection timed out")
    except OSError as error:
        return dict(online=None, error=str(error))
    if result.returncode:
        # A nonzero remote command exit still confirms that SSH connected.
        message = result.stderr.strip().splitlines()
        return dict(online=result.returncode != 255,
                    error=message[-1] if message else f"SSH exit {result.returncode}")
    try:
        info = json.loads(result.stdout)
        keys = {"cpus", "online_cpus", "ram_gib", "memory_bytes", "available_bytes", "kernel",
                "system", "arch", "model", "python", "kvm", "cgroup_v2", "headers", "tools"}
        tools = {"rsync", "systemd-run", "qemu-system-x86_64", "virtme-run"}
        if (not isinstance(info, dict) or not keys <= info.keys()
                or not isinstance(info["tools"], dict) or not tools <= info["tools"].keys()
                or any(type(info[key]) is not int for key in ("cpus", "ram_gib", "memory_bytes"))
                or not isinstance(info["available_bytes"], (int, type(None)))):
            raise ValueError("missing host facts")
    except ValueError:
        return dict(online=True, error="invalid host inspection response")
    return dict(online=True, machine=info)


def inspect_hosts(names):
    with ThreadPoolExecutor(max_workers=8) as pool:
        return {target: dict(name=names[target], target=target, **info)
                for target, info in zip(names, pool.map(inspect_host, names))}


def doctor(args):
    _, configured = live.configured_hosts(args.config)
    hosts = list(inspect_hosts(live.targets(configured, args.host)).values())
    for host in hosts:
        if "machine" not in host:
            continue
        facts = host["machine"]
        problems = []
        if not facts["tools"]["rsync"]:
            problems.append("rsync missing")
        host["problems"] = problems
    partial = any(h.get("error") or h.get("problems") for h in hosts)
    return dict(status="INCOMPLETE" if partial else "PASS", hosts=hosts, extended=args.extended)


def flag(value):
    return "yes" if value else "no"


def display(result):
    rows = [("HOST", "SSH TARGET", "ACCESS", "CPUS", "RAM GiB", "AVAIL", "KERNEL", "KVM", "RSYNC")]
    details = [("HOST", "ARCH", "CPU MODEL", "OS", "PYTHON")]
    tools = [("HOST", "AFFINITY", "CGROUP2", "SYSTEMD-RUN", "HEADERS", "QEMU", "VIRTME")]
    errors = []
    for host in result["hosts"]:
        name = host["name"]
        state = {True: "online", False: "failed", None: "unknown"}[host["online"]]
        label = name, host["target"], state
        if "error" in host:
            errors.append((name, host["error"]))
            rows.append((*label, *["-"] * 6))
            continue
        errors.extend((name, issue) for issue in host["problems"])
        facts = host["machine"]
        found = facts["tools"]
        rows.append((*label, facts["online_cpus"], gib(facts["memory_bytes"]),
                     gib(facts["available_bytes"]), facts["kernel"], flag(facts["kvm"]),
                     flag(found["rsync"])))
        details.append((name, facts["arch"], facts["model"] or "-", facts["system"] or "-",
                        facts["python"]))
        tools.append((name, facts["cpus"], flag(facts["cgroup_v2"]), flag(found["systemd-run"]),
                      flag(facts["headers"]), flag(found["qemu-system-x86_64"]),
                      flag(found["virtme-run"])))
    table(rows)
    if errors:
        print()
        table([("HOST", "DIAGNOSTIC"), *errors])
    if result["extended"] and len(details) > 1:
        print()
        table(details)
        print("\nHost capabilities")
        table(tools)
