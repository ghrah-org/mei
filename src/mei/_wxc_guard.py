# SPDX-License-Identifier: Apache-2.0
"""每个动作独立启动的 Windows 监督进程，仅依赖标准库，独占本次 Job 句柄。"""

import ctypes as c
import os
import subprocess
import sys
import threading
import time
from pathlib import Path


class _Limits(c.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", c.c_int64),
        ("PerJobUserTimeLimit", c.c_int64),
        ("LimitFlags", c.c_uint32),
        ("MinimumWorkingSetSize", c.c_size_t),
        ("MaximumWorkingSetSize", c.c_size_t),
        ("ActiveProcessLimit", c.c_uint32),
        ("Affinity", c.c_size_t),
        ("PriorityClass", c.c_uint32),
        ("SchedulingClass", c.c_uint32),
    ]


class _Extended(c.Structure):
    _fields_ = [("basic", _Limits), ("io", c.c_uint64 * 6), ("memory", c.c_size_t * 4)]


def _bind_job():
    # 先把自己加入 Job，再创建任何子进程，避免启动与归属之间的窗口。
    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = c.c_void_p
    job = c.c_void_p(kernel.CreateJobObjectW(None, None))
    if not job.value:
        raise c.WinError(c.get_last_error())
    info = _Extended()
    info.basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not kernel.SetInformationJobObject(job, 9, c.byref(info), c.sizeof(info)):
        raise c.WinError(c.get_last_error())
    if not kernel.AssignProcessToJobObject(job, c.c_void_p(-1)):
        raise c.WinError(c.get_last_error())
    # 不继承句柄，在本进程退出时由系统关闭。


def main(root, drive, binary, config, timeout):
    _bind_job()
    stop = threading.Event()

    def watch():
        try:
            os.read(0, 1)
        finally:
            stop.set()

    subst = Path(os.environ["SystemRoot"]) / "System32/subst.exe"
    # 只映射本次构建根，避免 esbuild 向上枚举宿主系统盘或用户目录。
    subprocess.run([subst, drive, root], stdin=subprocess.DEVNULL, check=True, timeout=5)
    try:
        if not Path(drive + "/").samefile(root):
            raise RuntimeError("临时盘符目标不匹配")
        os.write(1, b"\0")
        if os.read(0, 1) != b"1":
            return 125
        threading.Thread(target=watch, daemon=True).start()

        end = time.monotonic() + int(timeout)
        proc = subprocess.Popen([binary, "--config", config], stdin=subprocess.DEVNULL)
        while proc.poll() is None:
            if stop.wait(0.02) or time.monotonic() >= end:
                proc.kill()
                proc.wait(timeout=3)
                return 0x10200
        return proc.returncode
    finally:
        if Path(drive + "/").samefile(root):
            subprocess.run([subst, drive, "/D"], stdin=subprocess.DEVNULL, check=True, timeout=5)


if __name__ == "__main__":
    c.windll.kernel32.ExitProcess(c.c_uint32(main(*sys.argv[1:])))
