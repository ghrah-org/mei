# SPDX-License-Identifier: Apache-2.0
"""新归档的设备授权与受限准备动作。软件源、计划和归档均不能授予执行权。"""

import base64
import hashlib
import math
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from mei import _postinst_worker as worker
from mei.component import check_delivery_spelling
from mei.errors import MeiError
from mei.native_artifact import execution_target, incompatibility
from mei.package import parse_json
from mei.package_allocation import encode_record
from mei.package_contract import check_path, digest
from mei.package_metadata import canonical_path


@dataclass(frozen=True)
class Approval:
    """调用方持有的短期许可。设备政策可在任一复核点撤回。"""

    sha256: str
    expires_at: float
    valid: Callable[[], bool] = lambda: True


def _runner():
    if (
        sys.platform != "linux"
        or os.geteuid() == 0
        or os.uname().machine != "x86_64"
        or sys.version_info[:2] != (3, 15)
    ):
        return None
    try:
        files = [
            worker.__file__,
            sys.executable,
            worker.UNSHARE,
            worker.BWRAP,
            *(src for src, _ in worker.libraries()),
        ]
        hashes = {}
        for name in files:
            with Path(name).open("rb") as stream:
                hashes[Path(name).name] = hashlib.file_digest(stream, "sha256").hexdigest()
        return dict(
            id="python3.15",
            version=sys.version.split()[0],
            isolation="linux-bwrap-seccomp",
            sha256=digest(encode_record(hashes)),
        )
    except OSError:
        return None


def describe(plan, change, hook, sources, root):
    runner = _runner()
    if (
        hook["runner"] != "python3.15"
        or Path(hook["path"]).suffix != ".py"
        or incompatibility(plan["target"], execution_target())
    ):
        runner = None
    scope = dict(
        schema=1,
        root=plan["root"],
        location=str(root.expanduser().resolve()) if root else None,
        plan_sha256=digest(encode_record(plan)),
        source_sha256=plan["source_sha256"],
        sources=sources,
        phase="postinst",
        package=change["id"],
        old=change["before"],
        new=change["after"],
        action="upgrade" if change["before"] else "install",
        hook=hook,
        runner=runner,
        reads=["/input", "/hook.py"],
        writes=["/staging"],
        limits=worker.LIMITS.copy(),
    )
    return dict(
        scope,
        approval_sha256=digest(encode_record(scope)) if root and runner else None,
        status="unsupported" if not runner else "approval_required" if root else "root_required",
    )


def check(scope, approvals):
    if not scope["runner"] or scope["runner"] != _runner():
        raise MeiError("postinst 受限执行器不可用或身份变化")
    for approval in approvals:
        if approval.sha256 == scope["approval_sha256"] and approval.sha256:
            if (
                not approval.valid()
                or not math.isfinite(approval.expires_at)
                or (approval.expires_at <= time.time())
            ):
                raise MeiError("postinst 授权过期或已撤回")
            return approval
    raise MeiError(f"{scope['package']} 的 postinst 缺少匹配的独立授权")


def _invoke(path, script, context, timeout):
    request = encode_record(
        dict(script=base64.b64encode(script).decode(), context=context.decode())
    )
    try:
        args = [
            worker.UNSHARE,
            "--map-root-user",
            "--mount",
            "--propagation",
            "private",
            "--",
            str(Path(sys.executable).resolve()),
            "-ISB",
            worker.__file__,
            str(path),
            str(os.getpid()),
            str(os.stat("/proc/self/ns/mnt").st_ino),
        ]
        child = subprocess.Popen(
            args,
            env={},
            start_new_session=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        try:
            raw, _ = child.communicate(request, timeout=timeout)
        except BaseException:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
            raise
    except subprocess.TimeoutExpired:
        raise MeiError("postinst 执行超时") from None
    except OSError:
        raise MeiError("postinst 无法建立隔离") from None
    if child.returncode:
        # 只接受监督进程的固定分类，不转发来自脚本的文本。
        reason = {21: "标准输出或错误流超限", 22: "隔离执行失败", 23: "派生物检查失败"}
        raise MeiError("postinst " + reason.get(child.returncode, "无法建立或维持隔离"))
    return parse_json(raw, "postinst 监督进程")


def run(path, scope, approvals, script, operation, attempt):
    hook = scope["hook"]
    if script is None or digest(script) != hook["sha256"]:
        raise MeiError("postinst 脚本与授权内容不符")
    context = encode_record(
        dict(
            operation_id=operation,
            attempt=attempt,
            **{k: scope[k] for k in ("schema", "phase", "package", "old", "new", "action")},
        )
    )
    (path / "derived").mkdir(mode=0o700)
    approval = check(scope, approvals)
    result = _invoke(path, script, context, hook["timeout_seconds"])
    try:
        receipt = parse_json(base64.b64decode(result["stdout"]), "postinst")
        if (
            not isinstance(receipt, dict)
            or set(receipt) != {"changed"}
            or type(receipt["changed"]) is not bool
        ):
            raise ValueError
    except ValueError, MeiError:
        raise MeiError("postinst 回执无效") from None
    files, contents, spellings = [], {}, {}
    for name, value in sorted(result["files"].items()):
        try:
            name.encode("utf-8")
            check_path(name)
            check_delivery_spelling(canonical_path(name), spellings)
        except UnicodeError, MeiError:
            raise MeiError("postinst 输出路径无效") from None
        raw = base64.b64decode(value)
        contents[name] = raw
        files.append(dict(path=name, size=len(raw), mode=0o600, sha256=digest(raw)))
    return dict(
        **scope,
        attempt=attempt,
        input_sha256=digest(context),
        expires_at=approval.expires_at,
        changed=receipt["changed"],
        files=files,
    ), contents
