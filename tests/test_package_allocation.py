# SPDX-License-Identifier: Apache-2.0
"""静态输入必须产生固定控制字节，任何失败都不得交出部分候选。"""

import hashlib
import json
import os
import shutil

import pytest
from packaging_samples import BACKEND, ROOT, WEB, archive, read, sections

from mei.application.packaging import stage_static
from mei.cli import main
from mei.errors import MeiError
from mei.recipe import load_recipe


@pytest.fixture
def project(tmp_path):
    return shutil.copytree(ROOT / "project", tmp_path / "project")


def edit(project, old, new):
    path = project / "ghrah/recipe.toml"
    source = path.read_text()
    assert old in source
    path.write_text(source.replace(old, new, 1))


def files(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def reject(project, reason):
    out = project.parent / "out"
    with pytest.raises(MeiError, match=reason):
        stage_static(load_recipe(project), out)
    assert not out.exists()
    assert not list(out.parent.glob(".mei-stage-*"))


def test_observer_static_golden_outputs(project, tmp_path, capsys):
    (project / "wheels" / ".gitignore").write_text("skip")
    before = files(project)
    first = tmp_path / "first"
    first.mkdir()
    result = stage_static(load_recipe(project), first)
    assert result["pending_requires"] == [] and result["skipped_actions"] == []
    assert len(files(first / "stage")) == 8
    assert result["packages"][WEB]["exports"] == ["shell", "style"]
    assert result["packages"][WEB]["services"] == []
    assert result["packages"][BACKEND]["exports"] == []
    assert result["packages"][BACKEND]["services"] == ["observer"]
    for name, count in ((BACKEND, 2), (WEB, 6)):
        pkg = first / "packages" / name
        for key in ("package", "files"):
            assert (pkg / "control" / f"{key}.json").read_bytes() == read(f"{name}.{key}.json")
        assert len(result["packages"][name]["files"]) == count
        assert files(pkg / "data") == {k: v[0] for k, v in sections(archive(name))[1].items()}
    second = tmp_path / "second"
    assert main(["recipe", "stage", str(project), "--out", str(second), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["packages"] == result["packages"]
    assert files(first) == files(second)
    assert files(project) == before


def test_split_theme_without_changing_collection(project, tmp_path):
    path = project / "ghrah/recipe.toml"
    recipe = path.read_text()
    style = next(line for line in recipe.splitlines() if 'export = "style"' in line)
    path.write_text(
        recipe.replace(style, "")
        + f"""
[packages.ghrah-theme-default]
version="1.0.0"
revision=1
summary="Theme"
license="MIT"
maintainers=["demo"]
files=[
{style}
]
"""
    )
    plan = load_recipe(project)
    a = stage_static(plan, tmp_path / "a")["packages"]
    assert {key: len(v["files"]) for key, v in a.items()} == {
        BACKEND: 2,
        WEB: 4,
        "ghrah-theme-default": 2,
    }
    (project / "theme/theme.css").write_text("body{}")
    b = stage_static(plan, tmp_path / "b")["packages"]
    assert a[WEB] == b[WEB] and a[BACKEND] == b[BACKEND]
    assert a["ghrah-theme-default"] != b["ghrah-theme-default"]


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ('from = "main/theme/"', 'from = "main/theme/"\nexecutable=true', "整目录"),
        ('to = "web/theme/"', 'to = "web/shell/"', "成员不符"),
        ('to = "web/theme/"', 'to = "WEB/theme/"', "路径冲突"),
        ('to = "services/observer.toml"', 'to = "web/shell/app.js"', "重复暂存"),
        ('to = "services/observer.toml"', 'to = "web/shell"', "文件与目录冲突"),
        ('to = "services/observer.toml"', 'to = "NUL.txt"', "Windows"),
        ('to = "services/observer.toml"', 'to = "bad//file"', "非规范"),
        ('from = "main/wheels/*.whl"', 'from = "main/wheels/*.missing"', "恰好命中"),
        ('from = "recipe/observer.toml"', 'from = "main/ghrah/observer.toml"', "可见范围"),
        ('from = "recipe/observer.toml"', 'from = "recipe/recipe.toml"', "配方或维护脚本"),
        ('path = "lib/observer/*.whl"', 'path = "lib/observer/*.bad"', "恰好命中"),
        ('path = "web/theme/"', 'path = "web/nothing/"', "空目录匹配"),
        ('export = "style"', 'name = "shell"', "包内键"),
        ('name = "wheel"', 'name = "different"', "未定义引用"),
        ('name = "wheel"', 'name = "wheel", export = "public"', "files"),
        ('path = "web/shell/"', 'path = "web/shell/", format = "file"', "recipe.toml"),
        ('path = "web/shell/"', 'path = "web/shell/", name = "extra"', "files"),
        ("files = [", 'files = [\n  {path="lib/observer/*.whl"},', "重复认领"),
        ("files = [", 'files = [\n  {path="web/shell/app.js"},', "重复认领"),
    ],
)
def test_reject_bad_rules(project, old, new, reason):
    edit(project, old, new)
    reject(project, reason)


def test_duplicate_glob_and_hidden_member(project):
    (project / "wheels/second.whl").write_bytes(b"oops")
    reject(project, "实际 2 项")
    (project / "wheels/second.whl").rename(project / "ignored")
    (project / "shell/.map").write_bytes(b"debug")
    reject(project, r"多出.*\.map")


def test_member_missing(project):
    (project / "shell/vue.js").rename(project / "unused")
    reject(project, "缺少.*vue.js")


def test_cross_package_definition(project):
    line = '  { path = "services/observer.toml", format = "ghrah-service" },'
    edit(project, line, "")
    edit(project, '  { path = "web/shell/"', line + '\n  { path = "web/shell/"')
    reject(project, "未定义引用.*wheel")


def test_unclaimed_after_target_filter(project):
    edit(project, 'targets = ["linux-x86_64"]', 'targets = ["linux-x86_64","windows-x86_64"]')
    edit(
        project,
        "[packages.ghrah-observer]",
        '[packages.ghrah-observer]\ntargets=["windows-x86_64"]',
    )
    with pytest.raises(MeiError, match="未分配.*web/shell/"):
        stage_static(load_recipe(project, target="linux-x64"), project.parent / "out")


def test_output_not_replaced_on_failure(project, tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / "keep").write_bytes(b"keep")
    with pytest.raises(MeiError, match="新目录或空目录"):
        stage_static(load_recipe(project), out)
    assert files(out) == {"keep": b"keep"}
    empty = tmp_path / "empty"
    empty.mkdir()
    next((project / "wheels").glob("*.whl")).write_bytes(b"bad zip")
    with pytest.raises(MeiError, match="wheel"):
        stage_static(load_recipe(project), empty)
    assert not list(empty.iterdir())
    assert not list(tmp_path.glob(".mei-stage-*"))


@pytest.mark.parametrize("location", ["shell/leak", "wheels/bad.whl", "ghrah/other.toml"])
def test_link_rejected(project, tmp_path, location):
    secret = tmp_path / "secret"
    secret.write_bytes(b"not public")
    if location.startswith("ghrah/"):
        edit(project, "recipe/observer.toml", "recipe/other.toml")
    try:
        (project / location).symlink_to(secret)
    except OSError:
        pytest.skip("需要符号链接权限")
    reject(project, "链接|实际 2 项")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="仅 POSIX")
def test_special_file_rejected_before_read(project):
    os.mkfifo(project / "theme/pipe")
    reject(project, "普通文件")


META = """kind="packaging"
schema=3
targets=["linux-x86_64"]
"""
PKG = """[packages.demo]
version="1.0.0"
revision=1
license="MIT"
summary="Demo"
maintainers=["Team"]
"""


def test_resource_with_include_and_normalized_modes(tmp_path):
    gh = tmp_path / "ghrah"
    gh.mkdir()
    (tmp_path / "icons").mkdir()
    (tmp_path / "icons/.asset").write_bytes(b"icon")
    (tmp_path / "icons/extra").write_bytes(b"extra")
    (tmp_path / "runner").write_bytes(b"app")
    (gh / "recipe.toml").write_text(
        META
        + """
[sources.assets]
kind="local"
path="."
include=["icons/.asset","runner"]
[[stage]]
from="assets/icons/"
to="share/icons/"
[[stage]]
from="assets/runner"
to="bin/tool"
executable=true
[[stage]]
from="assets/runner"
to="doc/example"
"""
        + PKG
        + """
files=[{path="share/icons/"},{path="bin/tool"},{path="doc/example"}]
"""
    )
    result = stage_static(load_recipe(tmp_path), tmp_path / "out")["packages"]["demo"]
    assert result["record"]["artifacts"] == []
    assert {f["path"]: f["mode"] for f in result["files"]} == {
        "bin/tool": 493,
        "doc/example": 420,
        "share/icons/.asset": 420,
    }
    edit(tmp_path, 'include=["icons/.asset","runner"]', 'include=["icons/.asset"]')
    reject(tmp_path, "可见范围")
    edit(tmp_path, 'include=["icons/.asset"]', 'include=["missing"]')
    reject(tmp_path, "missing")


def test_dependency_only_package(tmp_path):
    gh = tmp_path / "ghrah"
    gh.mkdir()
    (gh / "recipe.toml").write_text(
        META + PKG + 'requires=[{id="lib",version=">=1.0.0"}]\nfiles=[]'
    )
    out = tmp_path / "out"
    result = stage_static(load_recipe(gh / "recipe.toml"), out)
    assert files(out / "stage") == {}
    assert (out / "packages/demo/control/files.json").read_bytes() == b"[]"
    assert result["pending_requires"] == [
        {"package": "demo", "requires": {"id": "lib", "version": ">=1.0.0"}}
    ]


def test_postinst_not_executed_or_allocated(tmp_path):
    gh = tmp_path / "ghrah"
    (gh / "scripts").mkdir(parents=True)
    script = b"raise RuntimeError('must not run')\n"
    (gh / "scripts/cache.py").write_bytes(script)
    (gh / "asset").write_bytes(b"demo")
    (gh / "recipe.toml").write_text(
        META
        + """
[[stage]]
from="recipe/asset"
to="asset"
"""
        + PKG
        + """
files=[{path="asset"}]
[packages.demo.hooks.postinst]
path="scripts/cache.py"
runner="python3.15"
timeout_seconds=1
writes=["staging"]
"""
    )
    plan = load_recipe(tmp_path)
    out = tmp_path / "out"
    result = stage_static(plan, out)
    control = out / "packages/demo/control"
    assert (control / "scripts/cache.py").read_bytes() == script
    assert files(out / "packages/demo/data") == {"asset": b"demo"}
    assert (
        result["packages"]["demo"]["record"]["hooks"]["postinst"]["sha256"]
        == hashlib.sha256(script).hexdigest()
    )
    assert "sha256" not in plan.packages["demo"]["hooks"]["postinst"]
    edit(tmp_path, 'from="recipe/asset"', 'from="recipe/scripts/cache.py"')
    reject(tmp_path, "维护脚本")


def test_reject_git_directory_as_source_root(project):
    (project / ".git").mkdir()
    edit(project, 'path = "."', 'path = ".git"')
    reject(project, "可见范围")


def test_no_subdirectory_symlink_traversal(project, tmp_path):
    external = tmp_path / "external"
    external.mkdir()
    (external / "file").write_text("outside")
    try:
        (project / "theme/nested").symlink_to(external, target_is_directory=True)
    except OSError:
        pytest.skip("需要目录符号链接权限")
    reject(project, "链接")


def test_duplicate_star_matches_in_allocation(project):
    edit(project, 'from = "main/wheels/*.whl"', 'from = "main/wheels/"')
    (project / "wheels" / "second.whl").write_text("extra")
    reject(project, "files.*实际 2 项")


def test_reserved_hidden_inputs_and_exact_copies(tmp_path):
    (tmp_path / "ghrah").mkdir()
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/config").write_text("not public")
    (tmp_path / ".config").write_text("public")
    (tmp_path / "ghrah/recipe.toml").write_text(
        META
        + """
[sources.main]
kind="local"
path="."
[[stage]]
from="main/"
to="root/"
"""
        + PKG
        + """
files=[{path="root/"}]
"""
    )
    out = tmp_path / "out"
    stage_static(load_recipe(tmp_path), out)
    assert files(out / "stage") == {"root/.config": b"public"}


def test_same_layout_on_different_targets(tmp_path):
    gh = tmp_path / "ghrah"
    gh.mkdir()
    (gh / "win").write_bytes(b"win")
    (gh / "unix").write_bytes(b"unix")
    (gh / "recipe.toml").write_text(
        META.replace('["linux-x86_64"]', '["linux-x86_64","windows-x64"]')
        + """
[[stage]]
from="recipe/unix"
to="app"
targets=["linux-x86_64"]
[[stage]]
from="recipe/win"
to="app"
targets=["windows-x86_64"]
"""
        + PKG
        + """
files=[{path="app",format="file",export="app"}]
"""
    )
    for target, expected in (("linux-x86_64", b"unix"), ("windows-x86_64", b"win")):
        out = tmp_path / target
        result = stage_static(load_recipe(tmp_path, target=target), out)
        assert result["packages"]["demo"]["record"]["target"] == target
        assert files(out / "stage") == {"app": expected}


def test_prebuilt_is_not_a_way_to_ignore_new_files(project):
    (project / "shell/.private").write_bytes(b"extra")
    with pytest.raises(MeiError, match="private"):
        stage_static(load_recipe(project), project.parent / "out", prebuilt=True)
