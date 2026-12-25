# SPDX-License-Identifier: Apache-2.0
"""构建后端的选项、输入快照与执行参数须使用同一份声明。"""

import pytest

from mei.component import load_component
from mei.component_build import _execute_isolated
from mei.inputs import scope_snapshot
from mei.manifest import ManifestError

BASE = """kind = "component"
schema = 4
id = "demo"
version = "0.1.0"
build.source_inputs = ["pyproject.toml"]
artifacts.lib = {kind="package", format="wheel", task="first", path="*.whl"}
"""

TASK = """
[tasks.{name}]
phase = "build"
backend.id = "uv"
backend.schema = 1
backend.options.member = "demo"
backend.options.constraints = "{name}.txt"
"""


@pytest.fixture
def manifest(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "demo"')
    path = tmp_path / "component.toml"
    source = BASE
    for name in ("first", "second"):
        (tmp_path / f"{name}.txt").write_text("backend==1")
        source += TASK.format(name=name)
    path.write_text(source)
    return path


def test_per_task_constraints_affect_cache_and_execution(manifest, monkeypatch):
    root = manifest.parent
    component = load_component(manifest, root=root)
    assert component.cacheable
    assert component.constraints == {"first.txt", "second.txt"}
    assert component.data["tasks"]["first"]["backend"]["id"] == "uv"
    fingerprints = set()
    for name in ("original", "first", "second"):
        if name != "original":
            (root / f"{name}.txt").write_text("backend==2")
        scoped, digest = scope_snapshot(component, root / f"snapshot-{name}")
        fingerprints.add(digest)
    assert len(fingerprints) == 3
    commands = []
    monkeypatch.setattr("mei.component_build.run_command", lambda cmd, **kw: commands.append(cmd))
    prepared = (dict.fromkeys(scoped.order, scoped.root), dict.fromkeys(scoped.order), {})
    _execute_isolated(scoped, root / "out", root / "inputs", prepared, {}, None)
    assert [cmd[cmd.index("--build-constraints") + 1] for cmd in commands] == [
        str(scoped.root / f"{name}.txt") for name in scoped.order
    ]
    manifest.write_text(
        manifest.read_text().replace('backend.options.constraints = "second.txt"', "")
    )
    assert not load_component(manifest, root=root).cacheable


@pytest.mark.parametrize(
    "old,new",
    [
        ("backend.schema = 1", "backend.schema = 1.0"),
        ("backend.schema = 1", "backend.schema = 2"),
        ("backend.options.member", "member"),
        ("backend.options.constraints", "backend.options.script"),
        ('"first.txt"', '"../outside"'),
        ('"first.txt"', '"missing.txt"'),
        ('backend.id = "uv"', 'backend.id = "other"'),
        ('build.source_inputs = ["pyproject.toml"]', ""),
        ("build.source_inputs", 'build.uv_constraints = "first.txt"\nbuild.source_inputs'),
        ("schema = 4", "schema = 3"),
    ],
)
def test_invalid_backend_contract(manifest, old, new):
    manifest.write_text(manifest.read_text().replace(old, new))
    with pytest.raises(ManifestError):
        load_component(manifest, root=manifest.parent)
