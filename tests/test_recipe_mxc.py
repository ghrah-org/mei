# SPDX-License-Identifier: Apache-2.0
"""官方 CLI 启动、父进程丢失与跨会话后代的真实回收。"""

import os
import select
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mei import recipe_mxc
from mei.errors import BuildError

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux 父进程退出信号")


# 在启动器安装父进程退出信号之前暂停。直到测试端确认调用方退出才真正 exec。
_DELAY = """import os,sys,time
from pathlib import Path
Path("waiting").touch()
for _ in range(500):
    if Path("continue").exists():
        os.execv(sys.argv[1],sys.argv[1:])
    time.sleep(.01)
sys.exit(99)
"""
_HOLD = """import fcntl,time
from pathlib import Path
with open('lock','w') as f:
    fcntl.flock(f,fcntl.LOCK_EX)
    Path('started').touch()
    time.sleep(5)
    Path('late').touch()
"""
_WORK = """import os,sys,subprocess,time
from pathlib import Path
assert sys.stdin.read() == ""
assert not any(p.exists() for p in Path("/proc/self/fd").iterdir() if int(p.name)>2)
assert sys.argv[3:]==["", "a'b", "$HOME", "a b", "换行\\n参数"]
Path("launched").touch()
child=subprocess.Popen([sys.executable,"-c",sys.argv[2]],start_new_session=True,
                       stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
while not Path("started").exists():
    time.sleep(.01)
if sys.argv[1]=="normal":
    sys.exit(0)
if sys.argv[1]=="overflow":
    os.write(1,b"x"*65537)
child.wait()
"""


def _invoke(case, executable):
    root = Path.cwd()
    (root / "work/main").mkdir(parents=True)
    (root / "inputs/recipe").mkdir(parents=True)
    programs = {"python3": Path("/usr/bin/python3")}
    filesystem, paths = recipe_mxc.prepare_mxc(root, programs, {})
    if case == "early":
        launch = recipe_mxc.run_bounded

        def delayed(cmd, **kwargs):
            return launch([sys.executable, "-ISB", "-c", _DELAY, *cmd], **kwargs)

        recipe_mxc.run_bounded = delayed
    args = ["/usr/bin/python3", "-c", _WORK, case, _HOLD, "", "a'b", "$HOME", "a b", "换行\n参数"]
    try:
        recipe_mxc.run_lxc(
            executable,
            root,
            filesystem,
            args,
            cwd=str(root / "work/main"),
            env={"PATH": "/usr/bin:/bin", **paths},
            label=case,
            timeout=1 if case == "timeout" else 10,
            limit=65536,
        )
    except BuildError as exc:
        if case == "timeout" and "超时" in str(exc):
            return
        if case == "overflow" and "输出超过" in str(exc):
            return
        raise
    assert case == "normal"


def _wait_for(path, caller):
    end = time.monotonic() + 5
    while not path.exists():
        assert caller.poll() is None and time.monotonic() < end
        time.sleep(0.01)


@pytest.mark.integration
@pytest.mark.parametrize("case", ["early", "running", "normal", "timeout", "overflow"])
def test_process_lifetime(tmp_path, case):
    import fcntl

    if "MEI_TEST_LXC_EXEC" not in os.environ:
        pytest.skip("需提供官方 MEI_TEST_LXC_EXEC")
    work = tmp_path / "work/main"
    caller = subprocess.Popen([sys.executable, __file__, case], cwd=tmp_path)
    try:
        if case == "early":
            _wait_for(tmp_path / "waiting", caller)
            children = Path(f"/proc/{caller.pid}/task/{caller.pid}/children")
            (pid,) = children.read_text().split()
            fd = os.pidfd_open(int(pid))
            try:
                caller.kill()
                caller.wait(timeout=2)
                (tmp_path / "continue").touch()
                assert select.select([fd], [], [], 3)[0]
                assert not (work / "launched").exists()
            finally:
                os.close(fd)
            return
        if case == "running":
            _wait_for(work / "started", caller)
            # 启动器已经原位 exec。mei 与官方 CLI 之间没有额外监督进程或 PID 命名空间。
            parent = Path(f"/proc/{caller.pid}")
            (pid,) = (parent / f"task/{caller.pid}/children").read_text().split()
            child = Path(f"/proc/{pid}")
            assert (child / "exe").samefile(os.environ["MEI_TEST_LXC_EXEC"])
            assert (child / "ns/pid").samefile(parent / "ns/pid")
            caller.kill()
            caller.wait(timeout=2)
        else:
            assert caller.wait(timeout=5) == 0
        assert (work / "started").exists()
        end = time.monotonic() + 1
        with (work / "lock").open("rb") as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    assert time.monotonic() < end, "跨会话后代仍在运行"
                    time.sleep(0.01)
        assert not (work / "late").exists()
    finally:
        if caller.poll() is None:
            caller.kill()
            caller.wait(timeout=2)


if __name__ == "__main__":
    _invoke(sys.argv[1], Path(os.environ["MEI_TEST_LXC_EXEC"]))
