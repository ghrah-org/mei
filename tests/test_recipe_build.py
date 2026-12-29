# SPDX-License-Identifier: Apache-2.0
"""从 Git、工作区及本地镜像锁定配方输入，并运行真正隔离的动作。"""

import json
import os
import platform
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from packaging_samples import BACKEND, ROOT, WEB

from mei.application.packaging import build_recipe
from mei.cli import main
from mei.errors import BuildError, MeiError
from mei.index import build_index
from mei.recipe import load_recipe

BASE = """kind="packaging"
schema=3
targets=["linux-x86_64"]
[sources.main]
kind="local"
path="."
include=["src/","example.lock"]
[[stage]]
from="main/src/data"
to="share/data"
[packages.demo]
version="1.0.0"
revision=1
license="MIT"
summary="demo"
maintainers=["test"]
files=[{path="share/data"}]
"""

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="使用 Linux 原生目标")


def git(root, *args):
    return subprocess.check_output(
        [
            "git",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "user.name=mei",
            "-c",
            "user.email=test@example.invalid",
            "-C",
            str(root),
            *args,
        ],
        text=True,
    ).strip()


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    (root / "ghrah").mkdir(parents=True)
    (root / "src").mkdir()
    (root / "src/data").write_text("one")
    (root / "example.lock").write_text("fixed")
    (root / "ghrah/recipe.toml").write_text(BASE)
    git(root, "init", "-q")
    git(root, "add", ".")
    git(root, "commit", "-qm", "input")
    return root


def receipt(out):
    return json.loads((out / "build.json").read_bytes())


def test_release_and_snapshot(project, tmp_path, capsys):
    out = tmp_path / "out"
    (project / "dist").mkdir()
    (project / "dist/old").write_text("ignored")
    assert main(["recipe", "build", str(project), "--out", str(out), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["build"]["source_mode"] == "commit"
    report = receipt(out)
    assert report["actions"] == [] and report["tools"] == {}
    source = report["sources"]["main"]
    assert set(source["files"]) == {"example.lock", "src/data"}
    assert source["commit"] == git(project, "rev-parse", "HEAD")
    assert report["sources"]["recipe"]["path"] == "ghrah"
    (project / "example.lock").write_text("changed")
    other = tmp_path / "dev"
    with pytest.raises(BuildError, match="example.lock"):
        build_recipe(load_recipe(project), other)
    assert not other.exists()
    preview = build_recipe(load_recipe(project), other, development=True)
    assert "development_revision" not in preview["packages"]["demo"]["record"]
    assert "development_revision" not in preview["build"]
    assert "development_revision" not in receipt(other)
    assert receipt(other)["source_mode"] == "development"
    assert receipt(other)["sources"]["main"]["sha256"] != source["sha256"]


def test_numbered_build_uses_worktree_without_changing_recipe(project, tmp_path, capsys):
    path = project / "ghrah/recipe.toml"
    recipe = load_recipe(project)
    data = project / "src/data"
    data.write_text("local change")
    out = tmp_path / "first"
    command = ["recipe", "build", str(project), "--development", "--development-revision", "1"]
    assert main([*command, "--out", str(out), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)["data"]
    report = receipt(out)
    assert report["source_mode"] == "development"
    assert report["development_revision"] == result["build"]["development_revision"] == 1
    assert result["packages"]["demo"]["record"]["development_revision"] == 1
    assert (out / "packages/demo/data/share/data").read_text() == "local change"
    file = result["archives"]["demo"]["file"]
    assert file == "demo-1.0.0-1-dev.1-linux-x86_64.ghpkg"
    index = build_index(tmp_path / "source", [out / "archives" / file])
    again = tmp_path / "again"
    build_recipe(recipe, again, development=True, development_revision=1)
    assert build_index(index.root, [again / "archives" / file]).digest == index.digest
    data.write_text("another change")
    conflict = tmp_path / "conflict"
    build_recipe(recipe, conflict, development=True, development_revision=1)
    with pytest.raises(MeiError, match="同号重发"):
        build_index(index.root, [conflict / "archives" / file])
    other = tmp_path / "second"
    second = build_recipe(recipe, other, development=True, development_revision=2)
    assert second["packages"]["demo"]["record"]["development_revision"] == 2
    assert receipt(other)["sources"]["recipe"] == report["sources"]["recipe"]
    assert "development_revision" not in recipe.packages["demo"]
    assert path.read_text() == BASE


def test_numbered_build_preserves_per_package_baselines_and_relations(tmp_path, capsys):
    project = shutil.copytree(ROOT / "project", tmp_path / "project")
    git(project, "init", "-q")
    out = tmp_path / "out"
    args = ["recipe", "build", str(project), "--out", str(out), "--development"]
    assert main([*args, "--development-revision", "2147483647"]) == 0
    text = capsys.readouterr().out
    assert "r2-dev.2147483647" in text and "r3-dev.2147483647" in text
    for name, revision in ((WEB, 2), (BACKEND, 3)):
        record = json.loads((out / "packages" / name / "control/package.json").read_bytes())
        assert record["revision"] == revision and record["development_revision"] == 2147483647
        assert record["requires"] == load_recipe(project).packages[name]["requires"]


@pytest.mark.parametrize(
    "number",
    ["0", "-1", "2147483648", "1.2", "1_0", "abc", "１", "9" * 5000],
    ids=["zero", "negative", "overflow", "float", "separator", "word", "unicode", "long"],
)
def test_invalid_development_number_fails_before_build(project, tmp_path, capsys, number):
    out = tmp_path / "out"
    args = ["recipe", "build", str(project), "--out", str(out), "--development", "--json"]
    assert main([*args, "--development-revision", number]) == 1
    assert "development" in json.loads(capsys.readouterr().out)["diagnostics"][0]
    assert not out.exists()


def test_development_revision_requires_snapshot_mode(project, tmp_path, capsys):
    out = tmp_path / "out"
    args = ["recipe", "build", str(project), "--out", str(out), "--json"]
    assert main([*args, "--development-revision", "1"]) == 1
    assert "同时指定 --development" in json.loads(capsys.readouterr().out)["diagnostics"][0]
    with pytest.raises(BuildError, match="development_revision"):
        build_recipe(load_recipe(project), out, development=True, development_revision=True)
    assert not out.exists()


@pytest.mark.parametrize("path", ["src/new", "ghrah/extra"])
def test_release_rejects_extra_input(project, tmp_path, path):
    (project / path).touch()
    with pytest.raises(BuildError, match="文件集合"):
        build_recipe(load_recipe(project), tmp_path / "out")


def test_recipe_changed_after_plan(project, tmp_path):
    recipe = load_recipe(project)
    recipe.path.write_text(BASE + "\n# change\n")
    with pytest.raises(BuildError, match="配方已变化"):
        build_recipe(recipe, tmp_path / "out", development=True)


def test_remote_requires_prepared_mirror(project, tmp_path):
    rev = git(project, "rev-parse", "HEAD")
    recipe = project / "ghrah/recipe.toml"
    source = f'kind="git"\nurl="https://example.invalid/demo"\ncommit="{rev}"\npath="src"'
    recipe.write_text(
        BASE.replace('kind="local"\npath="."\ninclude=["src/","example.lock"]', source).replace(
            "main/src/", "main/"
        )
    )
    with pytest.raises(BuildError, match="本地 Git"):
        build_recipe(load_recipe(project), tmp_path / "bad", development=True)
    recipe.write_text(recipe.read_text().replace("https://example.invalid/demo", project.as_uri()))
    (project / "src/data").write_text("uncommitted")
    git(project, "add", ".")
    git(project, "commit", "-qm", "newer")
    out = tmp_path / "out"
    build_recipe(load_recipe(project), out)
    assert (out / "stage/share/data").read_text() == "one"
    assert receipt(out)["sources"]["main"]["commit"] == rev


@pytest.mark.parametrize("where", ["src/data", "ghrah/asset"])
def test_reject_link(project, tmp_path, where):
    path = project / where
    path.unlink(missing_ok=True)
    path.symlink_to(project / "example.lock")
    with pytest.raises(BuildError, match="链接"):
        build_recipe(load_recipe(project), tmp_path / "out", development=True)


def test_no_tools_resource_without_git(tmp_path):
    gh = tmp_path / "ghrah"
    gh.mkdir()
    (gh / "asset").write_text("resource")
    (gh / "recipe.toml").write_text(
        BASE[: BASE.index("[sources.")]
        + BASE[BASE.index("[[stage]]") :].replace("main/src/data", "recipe/asset")
    )
    build_recipe(load_recipe(tmp_path), tmp_path / "out", development=True)
    assert (tmp_path / "out/stage/share/data").read_text() == "resource"


def action(code, *, extra="", timeout=10):
    return f"""
[build]
tools=["python3"]
[actions.task]
cwd="main"
phase="prepare"
argv=["python3","-c",{json.dumps(code)}, "$HOME; literal"]
timeout_seconds={timeout}
{extra}
"""


@pytest.fixture(params=["bubblewrap", "lxc-exec"])
def executor(request, monkeypatch):
    if request.param == "bubblewrap":
        return None
    if "MEI_TEST_LXC_EXEC" not in os.environ:
        pytest.skip("需提供官方 MEI_TEST_LXC_EXEC")
    monkeypatch.setattr("mei.recipe_actions._bubblewrap", lambda *_: pytest.fail("重复隔离"))
    return Path(os.environ["MEI_TEST_LXC_EXEC"])


def run(project, tmp_path, extra, executor=None):
    (project / "ghrah/recipe.toml").write_text(BASE + extra)
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    build_recipe(
        load_recipe(project), out, development=True, lxc_exec=executor, bubblewrap=executor is None
    )
    return out


def test_missing_tool(project, tmp_path):
    with pytest.raises(BuildError, match="缺少工具"):
        run(project, tmp_path, action("").replace("python3", "nonexistent-tool-for-test"))


@pytest.mark.skipif(platform.machine() != "x86_64", reason="MXC Linux x64")
def test_mxc_rejects_unknown_binary_before_launch(project, tmp_path, monkeypatch):
    monkeypatch.setattr("mei.recipe_actions._bubblewrap", lambda *_: pytest.fail("不应回退"))
    monkeypatch.setattr("mei.recipe_mxc.run_bounded", lambda *a, **kw: pytest.fail("不应启动"))
    fake = tmp_path / "lxc-exec"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o700)
    with pytest.raises(BuildError, match="摘要不符"):
        run(project, tmp_path, action("pass"), fake)
    assert not list((tmp_path / "out").iterdir())


def test_no_actions_need_no_executor(project, tmp_path):
    out = tmp_path / "out"
    args = ["recipe", "build", str(project), "--out", str(out), "--lxc-exec"]
    assert main([*args, str(tmp_path / "absent")]) == 0
    assert "executor" not in receipt(out)


def test_foreign_target(project, tmp_path):
    (project / "ghrah/recipe.toml").write_text(BASE.replace("linux-", "windows-"))
    with pytest.raises(BuildError, match="不支持原生目标"):
        build_recipe(load_recipe(project), tmp_path / "out", development=True)


@pytest.mark.integration
def test_recipe_cwd_and_roots(project, tmp_path, executor):
    code = """
import os
from pathlib import Path
work = Path(os.environ["MEI_WORK"])
inputs = Path(os.environ["MEI_INPUTS"])
home = Path(os.environ["HOME"])
assert Path.cwd() == work / "recipe"
assert Path("../main/src/data").read_text() == "one"
assert Path("recipe.toml").samefile(inputs / "recipe/recipe.toml")
"""
    if executor:
        code += """
assert work.parent == home.parent == inputs.parent
assert work.parent.name.startswith(".mei-build-")
assert not (work.parent.parent / "unrelated").exists()
"""
    else:
        code += """
assert str(work) == "/work"
assert str(inputs) == "/inputs"
assert str(home) == "/home/build"
"""
    parent = tmp_path / "out dir '中文"
    parent.mkdir()
    (parent / "unrelated").touch()
    run(project, parent, action(code).replace('cwd="main"', 'cwd="recipe"'), executor)


@pytest.mark.integration
def test_read_only_inputs_actions_and_checks(project, tmp_path, monkeypatch, executor):
    monkeypatch.setenv("SECRET_FROM_PARENT", "absent")
    (project / "ghrah/patches").mkdir()
    (project / "ghrah/patches/fix").write_text(" patched")
    out = run(
        project,
        tmp_path,
        action(
            """
import errno,os,sys
from pathlib import Path
assert sys.argv[1]=="$HOME; literal"
assert "SECRET_FROM_PARENT" not in os.environ
assert os.environ["MEI_TARGET"]=="linux-x86_64"
assert os.environ["CUSTOM"]=="ok"
work=Path(os.environ["MEI_WORK"])
inputs=Path(os.environ["MEI_INPUTS"])
home=Path(os.environ["HOME"])
assert Path.cwd()==work/"main"
(home/"test").touch()
assert (inputs/"main/src/data").read_text()=="one"
assert (work/"recipe/recipe.toml").read_text().startswith('kind="packaging"')
assert (inputs/"recipe/patches/fix").read_text()==" patched"
assert (work/"recipe/recipe.toml").samefile(inputs/"recipe/recipe.toml")
for path in [inputs/"main/src/data",work/"recipe/recipe.toml",work/"extra"]:
    try: Path(path).write_text("bad")
    except OSError as exc: assert exc.errno==errno.EROFS
    else: raise AssertionError("writable")
import socket
assert all(name=="lo" for _,name in socket.if_nameindex())
p=Path("src/data")
p.write_text(p.read_text()+Path(sys.argv[2]).read_text())
""",
            extra='env={CUSTOM="ok"}',
        ).replace('"$HOME; literal"]', '"$HOME; literal","../recipe/patches/fix"]')
        + """
[actions.check]
phase="check"
cwd="main/src"
needs=["task"]
argv=["python3","-c","assert open('data').read()=='one patched'"]
""",
        executor,
    )
    report = receipt(out)
    if executor:
        assert report["executor"]["name"] == "lxc-exec"
        assert report["executor"]["containment"] == "process"
        assert str(executor) not in (out / "build.json").read_text()
    else:
        assert "executor" not in report
    assert [r["name"] for r in report["actions"]] == ["task", "check"]
    assert report["actions"][0]["patches"] == [
        {
            "path": "patches/fix",
            "sha256": report["sources"]["recipe"]["files"]["patches/fix"]["sha256"],
        }
    ]
    assert report["tools"]["python3"]["version"].startswith("Python")
    assert (out / "stage/share/data").read_text() == "one patched"
    assert (project / "src/data").read_text() == "one"
    assert "SECRET_FROM_PARENT" not in (out / "build.json").read_text()


@pytest.mark.integration
@pytest.mark.parametrize(
    "spec,message",
    [
        (action("raise SystemExit(7)"), "task.*7"),
        (action("import time;time.sleep(20)", timeout=1), "task.*超时"),
        (action("print('x'*1100000)"), "输出超过"),
        (action("pass", extra='env={PATH="."}'), "受保护变量"),
        (action("pass").replace('cwd="main"', 'cwd="main/missing"'), "cwd"),
        (
            action("import os;os.symlink('/tmp','sub')")
            + """
[actions.later]
phase="build"
cwd="main/sub"
argv=["python3","--version"]
""",
            "链接",
        ),
        (
            action("open('src/data','w').write('wrong')")
            + """
[actions.check]
phase="check"
cwd="main"
argv=["python3","-c","raise RuntimeError('check failed')"]
""",
            "check.*失败",
        ),
    ],
)
def test_atomic_failure(project, tmp_path, spec, message, executor):
    with pytest.raises(BuildError, match=message):
        run(project, tmp_path, spec, executor)
    assert not list((tmp_path / "out").iterdir())
    assert not list(tmp_path.glob(".mei-build-*"))
    assert (project / "src/data").read_text() == "one"


def test_output_below_source_is_not_an_input(project):
    recipe = project / "ghrah/recipe.toml"
    recipe.write_text(BASE.replace('include=["src/","example.lock"]\n', ""))
    git(project, "add", ".")
    git(project, "commit", "-qm", "whole tree")
    out = project / "build/out"
    build_recipe(load_recipe(project), out)
    assert set(receipt(out)["sources"]["main"]["files"]) == {"example.lock", "src/data"}


@pytest.mark.integration
def test_offline_observer_twice(tmp_path, executor):
    """用显式指定的已提交工程验证实际四动作。"""
    if not os.environ.get("MEI_OBSERVER_PROJECT"):
        pytest.skip("需要 MEI_OBSERVER_PROJECT 指向带配方的固定 Observer 提交")
    project = Path(os.environ["MEI_OBSERVER_PROJECT"])
    recipe = load_recipe(project)
    results = []
    for index in range(2):
        out = tmp_path / str(index)
        out.mkdir()
        result = build_recipe(recipe, out, lxc_exec=executor, bubblewrap=executor is None)
        report = receipt(out)
        assert [a["name"] for a in report["actions"]] == [
            "install-web",
            "backend",
            "shell",
            "theme",
        ]
        assert report["source_mode"] == "commit"
        assert report["archives"] == result["archives"]
        assert set(report["archives"]) == {"ghrah-observer", "ghrah-observer-backend"}
        for item in report["archives"].values():
            from mei.package import inspect_package

            assert inspect_package(out / "archives" / item["file"], item["sha256"])[
                "payload_verified"
            ]
        selected = report["sources"]["main"]["files"]
        assert {"pnpm-lock.yaml", "examples/subject-project-v2/uv-build-constraints.txt"} <= set(
            selected
        )
        for path in selected:
            assert set(Path(path).parts).isdisjoint(
                {"dist", "wheels", "node_modules", "component.toml"}
            )
        assert {k: len(v["files"]) for k, v in result["packages"].items()} == {
            "ghrah-observer": 6,
            "ghrah-observer-backend": 2,
        }
        with zipfile.ZipFile(next((out / "stage").rglob("*.whl"))) as wheel:
            assert "ghrah_observer_backend/component.toml" not in wheel.namelist()
            assert "ghrah_observer_backend/bootstrap/lifecycle.py" in wheel.namelist()
        results.append({p.relative_to(out): p.read_bytes() for p in out.rglob("*") if p.is_file()})
    assert results[0] == results[1]


def test_development_excludes_removed_tracked_source(project, tmp_path):
    removed = project / "src/removed"
    removed.touch()
    git(project, "add", "src/removed")
    git(project, "commit", "-qm", "old source")
    removed.unlink()
    with pytest.raises(BuildError):
        build_recipe(load_recipe(project), tmp_path / "strict")
    out = tmp_path / "dev"
    build_recipe(load_recipe(project), out, development=True)
    assert set(receipt(out)["sources"]["main"]["files"]) == {"src/data", "example.lock"}
