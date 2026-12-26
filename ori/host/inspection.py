"""Send shared probe code once per SSH target. No checkout or installed agent."""

import io
import json
import subprocess
import zipfile
from concurrent.futures import ThreadPoolExecutor
from importlib.resources import files

from ori.common.ssh import ssh
from ori.osak.inventory import STATES

# Linux hosts already provide procfs for the worker. Import the probe archive
# from memory so inspection leaves no files or lease on a candidate.
INSPECT = """import json, os, sys
with os.fdopen(os.memfd_create('ori-doctor'), 'wb') as bundle:
    bundle.write(sys.stdin.buffer.read())
    bundle.flush()
    sys.path.insert(0, f'/proc/self/fd/{bundle.fileno()}')
    from ori.host.machine import inspect
    print(json.dumps(inspect(json.loads(sys.argv[1]))))
"""


def archive():
    modules = {
        "ori": (),
        "ori.host": ("machine",),
        "ori.osak": ("inventory",),
        "ori.check": ("capabilities", "common", "fingerprint", "kunit", "plan", "resources"),
    }
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        for package, names in modules.items():
            for module in ("__init__", *names):
                path = package.replace(".", "/") + "/" + module + ".py"
                bundle.writestr(path, (files(package) / (module + ".py")).read_bytes())
    return output.getvalue()


def inspect_host(target, request=None, payload=None):
    if request is None:
        code = files("ori.host").joinpath("machine.py").read_text()
        args = [code + "\nimport json\nprint(json.dumps(machine()))\n"]
    else:
        args = [INSPECT, json.dumps(request)]
    command = ssh(target, ["python3", "-B", "-c", *args], connect_timeout=2)
    try:
        result = subprocess.run(command, input=payload, capture_output=True, timeout=12)
    except subprocess.TimeoutExpired:
        return dict(access="timeout", error="host inspection timed out")
    except OSError as error:
        return dict(access="unknown", error=str(error))
    if result.returncode:
        message = result.stderr.decode(errors="replace").strip().splitlines()
        reason = message[-1] if message else f"SSH exit {result.returncode}"
        # A nonzero remote command exit still confirms that SSH connected.
        access = "online"
        if result.returncode == 255:
            access = "timeout" if "timed out" in reason.lower() else "failed"
        return dict(access=access, error=reason)
    try:
        info = json.loads(result.stdout)
        if (not isinstance(info, dict) or not isinstance(info.get("kernel"), str)
                or any(type(info.get(k)) is not int for k in ("cpus", "ram_gib"))):
            raise ValueError("invalid capacity")
        if request is not None:
            tools = info.get("analyzers", {})
            if (not isinstance(info.get("tools"), dict)
                    or type(info.get("stage_runtime")) is not bool
                    or type(info.get("workspace_writable")) is not bool
                    or type(info.get("python_zstd")) is not bool
                    or not {"private_mounts", "kernel_devel"} <= info.keys()
                    or not isinstance(tools, dict) or set(tools) != set(request["scans"])
                    or any(not isinstance(tool, dict)
                           or tool.get("state") not in STATES
                           or not {"version", "path", "revision"} <= tool.keys()
                           or (name != "checkpatch"
                               and tool["state"] in {"READY", "INCOMPATIBLE"}
                               and not (isinstance(tool["version"], str) and tool["version"]))
                           or (tool["state"] != "READY" and not isinstance(tool.get("error"), str))
                           for name, tool in tools.items())):
                raise ValueError("invalid probe data")
    except (ValueError, TypeError):
        return dict(access="online", error="invalid host inspection response")
    return dict(access="online", machine=info)


def inspect_hosts(names, request=None):
    payload = archive() if request is not None else None

    def inspect(target):
        if request is None:
            return inspect_host(target)
        return inspect_host(target, request, payload)

    with ThreadPoolExecutor(max_workers=8) as pool:
        return {target: dict(name=names[target], target=target, **info)
                for target, info in zip(names, pool.map(inspect, names))}
