# SPDX-License-Identifier: Apache-2.0
"""旧 ZIP 实例的 Python 维护脚本。只允许受信归档在隔离的工作目录中运行。"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path

from mei.errors import MeiError

_RUNNER = """
import resource, runpy
resource.setrlimit(resource.RLIMIT_FSIZE, (1048576, 1048576))
resource.setrlimit(resource.RLIMIT_AS, (268435456, 268435456))
runpy.run_path('/hook.py', run_name='__main__')
"""


def _invoke(script: Path, work: Path, hook: dict, context: dict) -> dict:
    bwrap = shutil.which("bwrap")
    if not sys.platform.startswith("linux") or not bwrap:
        raise MeiError("维护脚本需要 Linux Bubblewrap 隔离环境")
    command = [
        bwrap,
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--cap-drop",
        "ALL",
        "--ro-bind",
        "/usr/lib",
        "/usr/lib",
        "--ro-bind-try",
        "/lib",
        "/lib",
        "--ro-bind-try",
        "/lib64",
        "/lib64",
        "--ro-bind",
        str(Path(sys.executable).resolve()),
        "/runtime/bin/python3.15",
        "--ro-bind",
        sysconfig.get_path("stdlib"),
        "/runtime/lib/python3.15",
        "--ro-bind",
        str(script),
        "/hook.py",
        "--bind" if hook["writes"] else "--ro-bind",
        str(work),
        "/work",
        "--chdir",
        "/work",
        "--remount-ro",
        "/",
        "/runtime/bin/python3.15",
        "-ISB",
        "-c",
        _RUNNER,
    ]
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        try:
            process = subprocess.run(
                command,
                input=json.dumps(context).encode(),
                stdout=stdout,
                stderr=stderr,
                env={},
                timeout=min(hook["timeout_seconds"], 60),
            )
        except subprocess.TimeoutExpired as exc:
            raise MeiError(f"{context['phase']} 执行超时") from exc
        if process.returncode:
            stderr.seek(0)
            message = stderr.read(2048).decode(errors="replace")
            raise MeiError(f"{context['phase']} 失败 ({process.returncode}) {message!r}")
        stdout.seek(0)
        try:
            receipt = json.loads(stdout.read())
        except ValueError as exc:
            raise MeiError(f"{context['phase']} 未返回 JSON 回执") from exc
        if not isinstance(receipt, dict) or type(receipt.get("changed")) is not bool:
            raise MeiError(f"{context['phase']} 缺少布尔型 changed 回执")
        return {"changed": receipt["changed"]}


def run_hook(slot: Path, hook: dict, context: dict, archive_sha256: str) -> dict:
    """脚本只能看到按文件名提供的服务定义。派生文件通过检查后才进入安装目录。"""
    from zipfile import ZipFile

    with tempfile.TemporaryDirectory(dir=slot.parent) as temp:
        script = Path(temp) / "hook.py"
        with (slot / "package.ghpkg").open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != archive_sha256:
                raise MeiError("维护脚本所在的归档摘要变化")
            stream.seek(0)
            with ZipFile(stream) as archive:
                content = archive.read(hook["path"])
        if hashlib.sha256(content).hexdigest() != hook["sha256"]:
            raise MeiError("维护脚本摘要不符")
        script.write_bytes(content)
        work = Path(temp) / "work"
        work.mkdir()
        delivery = slot / "delivery"
        manifest = json.loads((delivery / "manifest.json").read_bytes())
        inputs = {}
        for spec in manifest["artifacts"].values():
            if spec.get("format") == "ghrah-service":
                source = delivery / spec["path"]
                if source.name in inputs:
                    raise MeiError(f"服务定义文件名冲突 {source.name}")
                inputs[source.name] = source
                shutil.copyfile(source, work / source.name)
        receipt = _invoke(script, work, hook, context)
        for path in work.iterdir():
            if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
                raise MeiError(f"维护脚本产生了不支持的文件 {path.name!r}")
        for name, source in inputs.items():
            if (work / name).read_bytes() != source.read_bytes():
                raise MeiError("维护脚本改写了服务定义")
            (work / name).unlink()
        if hook["writes"]:
            files = list(work.iterdir())
            if len(files) > 128 or sum(p.stat().st_size for p in files) > 8 << 20:
                raise MeiError("维护脚本派生文件超限")
            os.rename(work, slot / "derived")
        return receipt
