# SPDX-FileCopyrightText: 2026 chenxya <chenxya@ghrah.org>
#
# SPDX-License-Identifier: Apache-2.0

"""执行组件构建工具并收集诊断。"""

import os
import subprocess
from pathlib import Path

from mei.errors import BuildError, MeiError


def pnpm_command() -> list[str]:
    """跨平台 pnpm 调用形态（Windows 的 .cmd 无法被 create_process 直接 exec）。"""
    return ["cmd", "/c", "pnpm"] if os.name == "nt" else ["pnpm"]


def run_command(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    check: bool = True,
    error: type[MeiError] = BuildError,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    cp = subprocess.run(
        [str(c) for c in cmd],
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        capture_output=True,
        text=True,
        # 子进程（pnpm/uv）输出 UTF-8；中文 Windows 缺省 GBK 解码会崩读线程
        # （stderr 变 None → 报错信息丢失），显式钉 UTF-8 + 容错替换。
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and cp.returncode != 0:
        # 两路都收：pnpm 把脚本回显（$ vue-tsc ...）放 stderr、真正报错放 stdout，
        # 只用 stderr 会把最关键的诊断信息吞掉。
        detail = "\n".join(
            part for part in (cp.stderr.strip()[-2000:], cp.stdout.strip()[-2000:]) if part
        )
        raise error(f"命令失败({cp.returncode}): {' '.join(str(c) for c in cmd)}\n{detail}")
    return cp


def run_bounded(
    cmd: list[str],
    *,
    env: dict[str, str],
    timeout: int,
    label: str,
    limit: int = 1048576,
    pass_fds: tuple[int, ...] = (),
) -> str:
    """合并输出流，超时或超量即终止整个原生进程组。"""
    import selectors
    import signal
    import time

    end = time.monotonic() + timeout
    with subprocess.Popen(
        cmd,
        env=env,
        stdin=subprocess.DEVNULL,
        pass_fds=pass_fds,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    ) as process:
        output = bytearray()
        try:
            with selectors.DefaultSelector() as poll:
                poll.register(process.stdout, selectors.EVENT_READ)
                while True:
                    remaining = end - time.monotonic()
                    if remaining <= 0 or not poll.select(remaining):
                        raise subprocess.TimeoutExpired(cmd, timeout)
                    data = os.read(process.stdout.fileno(), 65536)
                    if not data:
                        break
                    output.extend(data)
                    if len(output) > limit:
                        raise BuildError(f"{label} 输出超过 {limit} 字节")
            code = process.wait(timeout=max(0, end - time.monotonic()))
            text = output.decode("utf-8", errors="replace")
            if code:
                raise BuildError(f"{label} 离线执行失败 ({code})\n{text[-3000:]}")
            return text
        except subprocess.TimeoutExpired as exc:
            raise BuildError(
                f"{label} 超时 ({timeout}s)\n{output[-2000:].decode(errors='replace')}"
            ) from exc
        finally:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
