"""组件项目创建、既有项目保护与原生打包。"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from mei import project
from mei.cli import main
from mei.component import load_component
from mei.component_build import _task_command, verify_component_artifacts
from mei.errors import BuildError


@pytest.mark.parametrize(
    ("filename", "content", "component_id", "version", "kind"),
    [
        (
            "pyproject.toml",
            '[project]\nname="My_App"\nversion="1.2.3rc4"\nlicense="MIT"',
            "my-app",
            "1.2.3-rc.4",
            "wheel",
        ),
        (
            "package.json",
            '{"name":"@org/demo","version":"1.4.0","scripts":{"prepare":"false"}}',
            "org-demo",
            "1.4.0",
            "npm",
        ),
        (
            "Cargo.toml",
            '[package]\nname="demo_bin"\nversion="0.1.0-alpha.2"',
            "demo-bin",
            "0.1.0-alpha.2",
            "crate",
        ),
    ],
)
def test_init_detects_project_without_running_tools(
    tmp_path,
    monkeypatch,
    capsys,
    filename,
    content,
    component_id,
    version,
    kind,
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / filename).write_bytes(content.encode())
    (tmp_path / "untracked").write_bytes(b"\x00data")

    def forbid(*args, **kwargs):
        pytest.fail("已有项目不应执行任何外部程序")

    monkeypatch.setattr(subprocess, "run", forbid)
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}
    assert main(["init", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    manifest = tmp_path / "component.toml"
    assert Path(data["manifest"]) == manifest
    assert data["id"] == component_id
    assert set(tmp_path.iterdir()) == {*before, manifest}
    assert all(path.read_bytes() == content for path, content in before.items())
    component = load_component(manifest)
    assert component.data["schema"] == 4
    assert component.data["id"] == component_id
    assert component.data["version"] == version
    assert "license" not in component.data
    assert component.data["artifacts"]["package"]["format"] == kind
    original = manifest.read_bytes()
    assert main(["init", "--id", "other", "--json"]) == 1
    error = json.loads(capsys.readouterr().out)
    assert error["scope"] == "component" and error["data"] is None and error["diagnostics"]
    assert manifest.read_bytes() == original


def test_init_polyglot_uses_explicit_project_and_git_relative_cwd(tmp_path, capsys):
    (tmp_path / ".git").write_text("gitdir: worktree")
    root = tmp_path / "projects" / "My Module"
    root.mkdir(parents=True)
    (root / "pyproject.toml").write_text('[project]\nname="MyPython"\nversion="1.0.dev2"')
    (root / "package.json").write_text('{"name":"app"}')
    assert main(["init", str(root)]) == 1
    assert "--toolchain" in capsys.readouterr().err
    manifest = root / "component.toml"
    assert not manifest.exists()
    assert (
        main(
            [
                "init",
                str(root),
                "--toolchain",
                "uv",
                "--id",
                "demo",
                "--version",
                "2.0.0",
                "--license",
                "mit OR apache-2.0",
            ]
        )
        == 0
    )
    data = load_component(manifest).data
    assert data["license"] == "MIT OR Apache-2.0"
    assert (data["id"], data["version"]) == ("demo", "2.0.0")
    task = data["tasks"]["package"]
    assert (
        task["backend"]["options"]["member"] == "MyPython" and task["cwd"] == "projects/My Module"
    )


@pytest.mark.parametrize(
    "options",
    [
        ["--version", "not-semver"],
        ["--id", "Bad Name"],
        ["--license", "MIT OR"],
        ["--toolchain", "cargo"],
    ],
)
def test_init_rejects_invalid_metadata_before_writing(tmp_path, options):
    native = tmp_path / "package.json"
    native.write_text('{"name":"app"}')
    assert main(["init", str(tmp_path), *options]) != 0
    assert list(tmp_path.iterdir()) == [native]


@pytest.mark.parametrize("value", ["{", "[]", "{}", '{"name":42}'])
def test_init_rejects_unusable_project(tmp_path, value):
    (tmp_path / "package.json").write_text(value)
    assert main(["init", str(tmp_path)]) != 0
    assert not (tmp_path / "component.toml").exists()


def test_init_refuses_symlinks(tmp_path):
    native = tmp_path / "package.json"
    native.write_text('{"name":"app"}')
    target = tmp_path / "outside"
    manifest = tmp_path / "component.toml"
    manifest.symlink_to(target)
    assert main(["init", str(tmp_path)]) == 1
    assert manifest.is_symlink() and not target.exists()


def test_missing_and_existing_directories(tmp_path, monkeypatch):
    dest = tmp_path / "demo"
    assert main(["init", str(dest)]) == 1
    assert not dest.exists()
    dest.mkdir()
    assert main(["init", str(dest)]) == 1
    monkeypatch.setattr(project, "run_command", lambda *a, **kw: pytest.fail("不应运行工具"))
    assert main(["new", str(dest)]) == 1
    assert not list(dest.iterdir())


def test_new_failure_does_not_publish_partial_files(tmp_path, monkeypatch, capsys):
    def fail(cmd, *, cwd):
        assert cmd[:2] == ["uv", "init"]
        (cwd / "partial").write_text("partial")
        raise BuildError("native failed")

    monkeypatch.setattr(project, "run_command", fail)
    dest = tmp_path / "demo"
    assert main(["new", str(dest), "--json"]) == 1
    assert "native failed" in json.loads(capsys.readouterr().out)["diagnostics"][0]
    assert not dest.exists()


def test_isolated_output_argument_does_not_expand_other_variables(tmp_path):
    token = "${GHRAH_BUILD_OUTPUT}"
    argv = ["tool", token, "$HOME", f"--dir={token}"]
    task = {"backend": "command", "phase": "build", "argv": argv}
    assert _task_command(task) == argv
    assert _task_command(task, tmp_path) == ["tool", str(tmp_path), *argv[2:]]


@pytest.mark.integration
@pytest.mark.parametrize(
    ("tool", "suffix"), [("uv", ".whl"), ("pnpm", ".tgz"), ("cargo", ".crate")]
)
def test_native_roundtrip(tmp_path, tool, suffix):
    if not shutil.which(tool):
        pytest.skip(f"需要 {tool}")
    repo = tmp_path / "source"
    repo.mkdir()

    def git(*args):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

    git("init", "-q")
    path = repo / "apps" / "demo"
    args = [] if tool == "uv" else ["--toolchain", tool]
    assert main(["new", str(path), *args]) == 0
    assert not (path / ".git").exists()
    original = path / "component.toml"
    assert main(["check", "--component-manifest", str(original)]) == 0
    existing = repo / "apps" / "adopted"
    shutil.copytree(path, existing, ignore=shutil.ignore_patterns("component.toml"))
    assert main(["init", str(existing)]) == 0
    git("add", ".")
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "fixture",
    )
    for directory in (path, existing):
        out = tmp_path / directory.name
        manifest = (directory / "component.toml").relative_to(repo).as_posix()
        assert (
            main(
                [
                    "build",
                    "--repo",
                    str(repo),
                    "--ref",
                    "commit:HEAD",
                    "--component-manifest",
                    manifest,
                    "--out",
                    str(out),
                ]
            )
            == 0
        )
        record = verify_component_artifacts(out)
        assert record["id"] == "demo"
        assert record["artifacts"]["package"]["path"].endswith(suffix)
