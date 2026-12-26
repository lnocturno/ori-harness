"""Verify the native SCST style report."""

import hashlib
import shutil
from pathlib import Path

from ori_check.common import read_object


def collect_style(work, directory, status):
    source = work / ".cache/lint/scs_lint.json"
    if source.is_symlink() or not source.is_file() or not source.resolve().is_relative_to(work):
        raise ValueError("missing scs_lint report")
    shutil.copyfile(source, directory / "result.json")


def style(directory, status, snapshot):
    path = directory / "result.json"
    report = read_object(path)
    files = report.get("selected_files")
    if (not isinstance(files, list) or not files or not all(
        isinstance(name, str) and name and not Path(name).is_absolute()
        and ".." not in Path(name).parts for name in files
    ) or len(set(files)) != len(files) or report.get("checked_files") != files):
        raise ValueError("empty or incomplete scs_lint source selection")
    diagnostics = report.get("diagnostics")
    if (not isinstance(diagnostics, list) or not all(
        isinstance(item, dict) and all(isinstance(item.get(k), str) and item[k].strip()
                                       for k in ("native", "rule")) for item in diagnostics
    )):
        raise ValueError("invalid scs_lint diagnostics")
    count = len(diagnostics)
    if (report.get("tool") != "scs_lint" or report.get("failures")
            or type(report.get("remaining")) is not int or report["remaining"] != count
            or type(report.get("exit_code")) is not int or report["exit_code"] != int(bool(count))
            or report.get("outcome") != ("findings" if count else "clean")
            or status != int(bool(count))):
        raise ValueError("inconsistent scs_lint verdict")
    summary = f"{count} violation(s), {len(files)} file(s) checked"
    if summary not in (directory / "console.log").read_text(errors="replace").splitlines():
        raise ValueError("missing scs_lint summary")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return dict(files=len(files), findings=count, sha256=digest)
