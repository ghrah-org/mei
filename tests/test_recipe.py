# SPDX-License-Identifier: Apache-2.0
"""只读配方入口、来源、筛选、图顺序和字段校验。"""

import json
import subprocess

import pytest
from packaging_samples import ROOT

from mei.application.packaging import plan_recipe, stage_static
from mei.cli import main
from mei.errors import BuildError
from mei.manifest import ManifestError
from mei.recipe import load_recipe

BASE = """kind="packaging"
schema=3
targets=["linux-x86_64"]
[sources.main]
kind="local"
path="."
[[stage]]
from="main/app"
to="bin/run"
[packages.demo]
version="1.0.0"
revision=1
summary="Demo"
license="MIT"
maintainers=["Team"]
files=[{path="bin/run"}]
"""

ACTIONS = """
[build]
tools=["tool"]
[actions.z]
phase="prepare"
argv=["tool","prepare"]
cwd="main"
[actions.c]
phase="build"
argv=["tool","c"]
cwd="main"
[actions.a]
phase="build"
argv=["tool","a"]
cwd="main"
needs=["b"]
[actions.b]
phase="build"
argv=["tool","b"]
cwd="main"
needs=["z"]
[actions.verify]
phase="check"
argv=["tool","check"]
cwd="main"
timeout_seconds=1
env={HELLO="hello"}
"""


@pytest.fixture
def recipe(tmp_path):
    root = tmp_path / "project"
    (root / "ghrah").mkdir(parents=True)
    path = root / "ghrah" / "recipe.toml"
    path.write_text(BASE)
    (root / "app").write_bytes(b"demo")
    return path


def test_explicit_root_or_file_only(recipe):
    root = recipe.parents[1]
    (root / "component.toml").write_text("invalid")
    (root / "package.toml").write_text("invalid")
    assert load_recipe(root) == load_recipe(recipe)
    for entry in (root / "ghrah", root / "component.toml", root / "app", root.parent):
        with pytest.raises(ManifestError, match="ghrah/"):
            load_recipe(entry)
    assert load_recipe(ROOT / "project").target == "linux-x86_64"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('kind="packaging"', 'kind="component"'),
        ("schema=3", "schema=3.0"),
        ("schema=3", "schema=4"),
        ("schema=3", "schema=3\nschema=3"),
        ("schema=3", "schema=3\nlanguage='python'"),
        ("linux-x86_64", "windows-x86_64-gnu"),
        ('["linux-x86_64"]', '["linux-x86_64","linux-x64"]'),
        ('["linux-x86_64"]', "[]"),
        ("sources.main", "sources.recipe"),
        ("sources.main", "sources.main.extra"),
        ('path="."', 'path=".."'),
        ('path="."', 'path="."\nurl="not-local"'),
        ('path="."', 'path="."\ninclude=["../escape"]'),
        ('path="."', 'path="."\ninclude=["*.txt"]'),
        ("main/app", "unknown/app"),
        ("main/app", "main/a/**"),
        ("main/app", "main/*/file"),
        ("main/app", "main/a//file"),
        ("main/app", "main/./app"),
        ("main/app", "main/../app"),
        ("main/app", "main/"),
        ("main/app", "main/*.js"),
        ('to="bin/run"', 'to="bin/*"'),
        ('to="bin/run"', 'to="bin/run/"'),
        ('to="bin/run"', 'to="/escape"'),
        ('to="bin/run"', 'to="C:/run"'),
        ('to="bin/run"', 'to="bin/run"\nexecutable=1'),
        ('to="bin/run"', 'to="bin/run"\ntargets=["windows-x86_64"]'),
        ("packages.demo", "packages.Demo"),
        ("revision=1", "revision=true"),
        ("revision=1", "revision=2147483648"),
        ('version="1.0.0"', 'version="1.0.0+local"'),
        ('summary="Demo"', 'summary=" "'),
        ('maintainers=["Team"]', "maintainers=[]"),
        ('[{path="bin/run"}]', "[]"),
        ('{path="bin/run"}', '{path="bin/run",name="local"}'),
        ('{path="bin/run"}', '{path="bin/run",format="file",name="a",export="b"}'),
        ('{path="bin/run"}', '{path="bin/run",members=["run"]}'),
        ('{path="bin/run"}', '{path="bin/",format="tree",export="ui"}'),
        ('{path="bin/run"}', '{path="bin/",members=["../secret"]}'),
        ('{path="bin/run"}', '{path="bin/",members=["run","run"]}'),
        ('{path="bin/run"}', '{path="bin/run",format="ghrah-service",export="def"}'),
        ('{path="bin/run"}', '{path="bin/run",format="web-assets"}'),
        ('{path="bin/run"}', '{path="bin/**/app"}'),
        ('{path="bin/run"}', '{path="bin/run",targets=["linux-x86_64"]}'),
        ("files=", 'requires=[{id="demo",version="=1.0.0"}]\nfiles='),
        ("files=", 'requires=[{id="lib",version=">=1.0.0",revision=1}]\nfiles='),
        ("files=", "hooks.preinst={}\nfiles="),
    ],
)
def test_invalid_recipe(recipe, old, new):
    assert old in BASE
    recipe.write_text(BASE.replace(old, new))
    with pytest.raises(ManifestError, match="recipe.toml"):
        load_recipe(recipe)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('needs=["b"]', 'needs=["a"]'),
        ('needs=["b"]', 'needs=["z","z"]'),
        ('needs=["b"]', 'needs=["verify"]'),
        ('needs=["z"]', 'needs=["a"]'),
        ('needs=["z"]', 'needs=["absent"]'),
        ('cwd="main"', 'cwd="../main"'),
        ('cwd="main"', 'cwd="absent"'),
        ('tools=["tool"]', 'tools=["other"]'),
        ('tools=["tool"]', 'tools=["tool","tool"]'),
        ('argv=["tool","a"]', "argv=[]"),
        ('HELLO="hello"', "HELLO=2"),
        ("timeout_seconds=1", "timeout_seconds=false"),
        ("timeout_seconds=1", "timeout_seconds=0"),
    ],
)
def test_invalid_actions(recipe, old, new):
    assert old in ACTIONS
    recipe.write_text(BASE + ACTIONS.replace(old, new))
    with pytest.raises(ManifestError):
        load_recipe(recipe)


def test_plan_never_runs_actions_or_falls_back_to_prebuilt(recipe, tmp_path, monkeypatch, capsys):
    recipe.write_text(BASE + ACTIONS)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("执行了外部工具"))
    out = tmp_path / "out"
    args = [str(recipe), "--json"]
    assert main(["recipe", "plan", *args]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["scope"] == "recipe" and result["diagnostics"] == []
    assert result["data"]["actions"] == ["z", "b", "a", "c", "verify"]
    stage = ["recipe", "stage", *args, "--out", str(out)]
    assert main(stage) != 0
    assert "--prebuilt" in json.loads(capsys.readouterr().out)["diagnostics"][0]
    assert not out.exists()
    assert main([*stage, "--prebuilt"]) == 0
    assert (
        json.loads(capsys.readouterr().out)["data"]["skipped_actions"] == result["data"]["actions"]
    )


def test_filter_before_resolving(recipe):
    source = BASE.replace('targets=["linux-x86_64"]', 'targets=["linux-x64","windows-x86_64"]')
    source = source.replace("[[stage]]", '[[stage]]\ntargets=["linux-amd64"]').replace(
        "[packages.demo]", '[packages.demo]\ntargets=["linux-x86_64"]'
    )
    source += ACTIONS.replace("[actions.b]", '[actions.b]\ntargets=["windows-x86_64"]')
    recipe.write_text(source)
    with pytest.raises(ManifestError, match="--target"):
        load_recipe(recipe)
    with pytest.raises(ManifestError, match="没有生效"):
        load_recipe(recipe, target="windows-x64")
    with pytest.raises(ManifestError, match="筛掉"):
        load_recipe(recipe, target="linux-amd64")
    recipe.write_text(source.replace('needs=["b"]', "needs=[]"))
    plan = plan_recipe(load_recipe(recipe, target="linux-amd64"))
    assert plan["target"] == "linux-x86_64"
    assert plan["actions"] == ["z", "a", "c", "verify"]


def test_git_pin_is_checked_without_fetching(recipe, tmp_path):
    source = BASE.replace(
        'kind="local"\npath="."', 'kind="git"\nurl="https://example.invalid/src"\ncommit="main"'
    )
    recipe.write_text(source)
    with pytest.raises(ManifestError, match="commit"):
        load_recipe(recipe)
    recipe.write_text(source.replace('commit="main"', f'commit="{"a" * 40}"'))
    plan = load_recipe(recipe)
    with pytest.raises(BuildError, match="Git"):
        stage_static(plan, tmp_path / "out")
