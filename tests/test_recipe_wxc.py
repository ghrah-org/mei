# SPDX-License-Identifier: Apache-2.0
"""官方 Windows 执行器的请求约束和非提权桌面实测。"""

import ctypes
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from mei.cli import main
from mei.errors import BuildError
from mei.recipe_wxc import _ExecutorDirectory, _request, run_wxc


class RequestTests(unittest.TestCase):
    def test_cli_selects_windows_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp)
            (src / "ghrah").mkdir()
            (src / "ghrah/recipe.toml").write_text(_RECIPE.replace("TIMEOUT", "3"), encoding="utf8")
            executor = src / "wxc-exec.exe"
            args = [
                "recipe",
                "build",
                str(src),
                "--out",
                str(src / "out"),
                "--wxc-exec",
                str(executor),
            ]
            with patch(
                "mei.application.packaging.build_recipe", side_effect=BuildError("stop")
            ) as build:
                self.assertNotEqual(main(args), 0)
            self.assertEqual(build.call_args.kwargs["wxc_exec"], executor)
            self.assertIsNone(build.call_args.kwargs["lxc_exec"])
            with self.assertRaises(SystemExit):
                main([*args, "--lxc-exec", str(executor)])

    def test_policy_and_arguments(self):
        argv = [r"C:\Program Files\test.exe", "", 'x"y', "a b", "中文", "a&b"]
        cfg = _request({}, argv, "Z:\\work", {"TEST": "literal"}, 10)
        self.assertEqual(cfg["process"]["commandLine"], subprocess.list2cmdline(argv))
        self.assertEqual(cfg["process"]["env"], ["TEST=literal"])
        self.assertFalse(cfg["process"]["inheritDefaultEnv"])
        self.assertEqual(cfg["network"]["ingress"], {"default": "deny", "hostLoopback": "deny"})
        self.assertEqual(cfg["network"]["egress"]["default"], "deny")
        self.assertEqual(cfg["ui"], {"disable": False, "clipboard": "none", "injection": False})
        self.assertEqual(
            cfg["processContainer"]["ui"],
            {
                "isolation": "container",
                "systemSettings": "none",
                "desktopSystemControl": False,
                "ime": False,
            },
        )

    def test_cleanup_only_retries_sharing_violation(self):
        busy = OSError("busy")
        busy.winerror = 32
        temp = _ExecutorDirectory()
        self.addCleanup(temp.cleanup)
        with (
            patch.object(
                tempfile.TemporaryDirectory, "cleanup", side_effect=[busy, None]
            ) as remove,
            patch("mei.recipe_wxc.time.sleep") as wait,
        ):
            temp.cleanup()
        self.assertEqual(remove.call_count, 2)
        wait.assert_called_once()

    @unittest.skipUnless(sys.platform == "win32", "需要 Windows 文件共享语义")
    def test_release_real_windows_handle_during_cleanup(self):
        import _winapi

        temp = _ExecutorDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "wxc-exec.exe"
        path.write_bytes(b"busy")
        handle = _winapi.CreateFile(str(path), 0x80000000, 0, 0, 3, 0, 0)

        def release(delay):
            nonlocal handle
            if handle is not None:
                _winapi.CloseHandle(handle)
                handle = None

        self.addCleanup(release, 0)
        with patch("mei.recipe_wxc.time.sleep", side_effect=release) as wait:
            temp.cleanup()
        wait.assert_called_once()
        self.assertFalse(Path(temp.name).exists())

    def test_cleanup_keeps_persistent_and_unrelated_errors(self):
        for code, count in ((32, 7), (5, 1)):
            error = OSError("locked")
            error.winerror = code
            temp = _ExecutorDirectory()
            self.addCleanup(temp.cleanup)
            with (
                patch.object(tempfile.TemporaryDirectory, "cleanup", side_effect=error) as remove,
                patch("mei.recipe_wxc.time.sleep"),
                self.assertRaises(OSError) as caught,
            ):
                temp.cleanup()
            self.assertIs(caught.exception, error)
            self.assertEqual(remove.call_count, count)

    def test_wrong_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "wxc-exec.exe"
            path.write_bytes(b"invalid")
            with self.assertRaisesRegex(BuildError, "摘要不符"):
                run_wxc(
                    path,
                    Path(tmp),
                    {},
                    ["noop"],
                    cwd=tmp,
                    env={},
                    timeout=1,
                    label="test",
                    limit=20,
                )


_RECIPE = """kind="packaging"
schema=3
targets=["windows-x86_64"]
[sources.main]
kind="local"
path="."
include=["example.lock","check.py"]
[build]
tools=["python3.15"]
[actions.task]
phase="build"
cwd="main"
argv=["python3.15","-IB","check.py","","a b","中文","a&b"]
timeout_seconds=TIMEOUT
[[stage]]
from="main/example.lock"
to="share/result"
[packages.demo]
version="1.0.0"
revision=1
license="MIT"
summary="demo"
maintainers=["test"]
files=[{path="share/result"}]
"""
_ACCESS = """
import os,sys
from pathlib import Path
assert sys.argv[1:]==['','a b','中文','a&b']
assert 'MEI_PARENT_TEST' not in os.environ
inputs=Path(os.environ['MEI_INPUTS'])
assert (inputs/'main/example.lock').read_text()=='input'
assert Path('../recipe/recipe.toml').read_bytes()==(inputs/'recipe/recipe.toml').read_bytes()
for f in [inputs/'main/example.lock',Path('../recipe/recipe.toml'),Path('../extra')]:
 try:f.write_text('changed')
 except PermissionError:pass
 else:raise AssertionError(f)
Path('example.lock').write_text('built')
"""
_TREE = """
import os,sys,time,subprocess
from pathlib import Path
p=subprocess.Popen([sys.executable,'-IB','-c','import time; time.sleep(15)'])
Path('ready').write_text(str(os.getpid())+' '+str(p.pid))
p.wait()
"""


@unittest.skipUnless(
    sys.platform == "win32" and os.environ.get("MEI_TEST_WXC_EXEC"), "需提供 Windows 官方执行器"
)
class WindowsBuildTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="mei test 中文 ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "ghrah").mkdir()
        (self.root / "example.lock").write_text("input")
        self.out = self.root / "out"
        self.drives = ctypes.windll.kernel32.GetLogicalDrives()

    def start(self, code, timeout=10, extra="", *, automatic=False):
        recipe = _RECIPE.replace("TIMEOUT", str(timeout) + extra)
        (self.root / "ghrah/recipe.toml").write_text(recipe, encoding="utf8")
        (self.root / "check.py").write_text(code, encoding="utf8")
        exe = Path(os.environ["MEI_TEST_WXC_EXEC"])
        env = dict(os.environ, MEI_PARENT_TEST="hidden")
        if automatic:
            env["PATH"] = str(exe.parent) + os.pathsep + env["PATH"]
        p = subprocess.Popen(
            [
                sys.executable,
                "-IB",
                "-m",
                "mei",
                "recipe",
                "build",
                self.root,
                "--out",
                self.out,
                "--development",
                *([] if automatic else ["--wxc-exec", exe]),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
        )
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait, timeout=8)
        self.addCleanup(p.kill)
        return p

    def test_success(self):
        p = self.start(_ACCESS, automatic=True)
        log = p.communicate(timeout=25)[0]
        self.assertEqual(p.returncode, 0, log)
        self.assertEqual((self.out / "stage/share/result").read_text(), "built")
        self.assertEqual((self.root / "example.lock").read_text(), "input")
        receipt = json.loads((self.out / "build.json").read_bytes())
        self.assertEqual(receipt["executor"]["name"], "wxc-exec")
        self.assertEqual(ctypes.windll.kernel32.GetLogicalDrives(), self.drives)

    def test_atomic_failures(self):
        for code, extra, error in [
            ("raise SystemExit(7)", "", "(7)"),
            ("print('x'*1100000)", "", "输出超过"),
            ("import time;time.sleep(6)", "", "超时"),
            ("pass", '\nenv={Path="."}', "受保护变量"),
        ]:
            with self.subTest(code=code):
                p = self.start(code, timeout=2, extra=extra)
                log = p.communicate(timeout=25)[0].decode("utf8", "replace")
                self.assertNotEqual(p.returncode, 0)
                self.assertIn(error, log)
                self.assertFalse(self.out.exists())
                self.assertFalse(list(self.root.glob(".mei-build-*")))
                self.assertEqual(ctypes.windll.kernel32.GetLogicalDrives(), self.drives)

    def test_parent_lost(self):
        p = self.start(_TREE, timeout=30)
        end = time.monotonic() + 15
        while True:
            ready = next(self.root.glob(".mei-build-*/work/main/ready"), None)
            if ready and len(ready.read_text().split()) == 2:
                break
            self.assertIsNone(p.poll())
            self.assertLess(time.monotonic(), end)
            time.sleep(0.03)
        kernel = ctypes.windll.kernel32
        kernel.OpenProcess.restype = ctypes.c_void_p
        handles = []
        for pid in ready.read_text().split():
            handle = ctypes.c_void_p(kernel.OpenProcess(0x100000, False, int(pid)))
            self.assertTrue(handle.value)
            self.addCleanup(kernel.CloseHandle, handle)
            handles.append(handle)
        p.kill()
        p.wait(timeout=5)
        for h in handles:
            self.assertEqual(kernel.WaitForSingleObject(h, 4000), 0)
        end = time.monotonic() + 3
        while ctypes.windll.kernel32.GetLogicalDrives() != self.drives:
            self.assertLess(time.monotonic(), end)
            time.sleep(0.03)
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
