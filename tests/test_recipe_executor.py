# SPDX-License-Identifier: Apache-2.0
"""原生动作的默认执行器、显式覆盖与旧版入口。"""

import json
import os
import sys
from pathlib import Path

import pytest

from mei.application.packaging import build_recipe
from mei.cli import main
from mei.errors import BuildError
from mei.recipe import load_recipe
from mei.recipe_actions import _mxc_path


@pytest.mark.parametrize(
    "host,name", [("linux-x86_64", "lxc-exec"), ("windows-x86_64", "wxc-exec.exe")]
)
def test_host_binary_or_explicit_override(monkeypatch, tmp_path, host, name):
    binary = tmp_path / name
    monkeypatch.setattr(
        "mei.recipe_actions.shutil.which", lambda n: str(binary) if n == name else None
    )
    assert _mxc_path(host, None, None) == binary
    other = tmp_path / "elsewhere" / name
    explicit = (other, None) if host.startswith("linux") else (None, other)
    assert _mxc_path(host, *explicit) == other
    with pytest.raises(BuildError, match="不支持"):
        _mxc_path(host, *reversed(explicit))


def test_unsupported_host_never_uses_linux_cli():
    with pytest.raises(BuildError, match="不支持"):
        _mxc_path("darwin-arm64", None, None)
    with pytest.raises(BuildError, match="绝对路径"):
        _mxc_path("linux-x86_64", Path("lxc-exec"), None)


@pytest.fixture
def native(tmp_path):
    project = tmp_path / "src"
    (project / "ghrah").mkdir(parents=True)
    (project / "data").write_text("input")
    (project / "ghrah/recipe.toml").write_text(
        """kind="packaging"
schema=3
targets=["linux-x86_64"]
[sources.main]
kind="local"
path="."
include=["data"]
[build]
tools=["python3"]
[actions.run]
phase="build"
cwd="main"
argv=["python3","-c","open('data','w').write('ok')"]
[[stage]]
from="main/data"
to="share/data"
[packages.test]
version="1.0.0"
revision=1
license="MIT"
summary="test"
maintainers=["test"]
files=[{path="share/data"}]
""",
        encoding="utf-8",
    )
    return project


def test_mutually_exclusive_even_for_python_api(native, tmp_path):
    with pytest.raises(BuildError, match="互斥"):
        build_recipe(
            load_recipe(native), tmp_path / "out", lxc_exec=tmp_path / "lxc-exec", bubblewrap=True
        )
    with pytest.raises(SystemExit):
        main(
            [
                "recipe",
                "build",
                str(native),
                "--out",
                str(tmp_path / "out"),
                "--bubblewrap",
                "--wxc-exec",
                "fake",
            ]
        )


@pytest.mark.skipif(sys.platform != "linux", reason="Linux 构建")
@pytest.mark.parametrize("invalid", [False, True])
def test_no_implicit_fallback(native, tmp_path, monkeypatch, invalid):
    binary = tmp_path / "lxc-exec"
    if invalid:
        binary.write_bytes(b"invalid")
        binary.chmod(0o700)
    monkeypatch.setattr("mei.recipe_actions._bubblewrap", lambda *_: pytest.fail("不能降级"))
    monkeypatch.setattr(
        "mei.recipe_actions.shutil.which",
        lambda n: sys.executable if n == "python3" else str(binary) if invalid else None,
    )
    out = tmp_path / "out"
    with pytest.raises(BuildError, match="摘要不符" if invalid else "未找到 MXC"):
        build_recipe(load_recipe(native), out, development=True)
    assert not out.exists()


@pytest.mark.integration
@pytest.mark.skipif(sys.platform != "linux", reason="Linux 构建")
def test_default_cli_and_explicit_legacy(native, tmp_path, monkeypatch):
    if "MEI_TEST_LXC_EXEC" not in os.environ:
        pytest.skip("需提供官方 MEI_TEST_LXC_EXEC")
    (tmp_path / "lxc-exec").symlink_to(os.environ["MEI_TEST_LXC_EXEC"])
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    for legacy in (False, True):
        out = tmp_path / ("legacy" if legacy else "default")
        args = ["recipe", "build", str(native), "--development", "--out", str(out)]
        if legacy:
            args.append("--bubblewrap")
        assert main(args) == 0
        receipt = json.loads((out / "build.json").read_bytes())
        if legacy:
            assert "executor" not in receipt
        else:
            assert receipt["executor"]["name"] == "lxc-exec"
        assert (out / "stage/share/data").read_text() == "ok"
    assert (
        next((tmp_path / "legacy/archives").glob("*.ghpkg")).read_bytes()
        == next((tmp_path / "default/archives").glob("*.ghpkg")).read_bytes()
    )
