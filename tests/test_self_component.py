# SPDX-License-Identifier: Apache-2.0
"""验证 mei 自身作为可选组件的声明、构建选区和独立入口。"""

import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from mei.component import load_component
from mei.inputs import scope_snapshot

ROOT = Path(__file__).resolve().parents[1]


def test_command_component_contract():
    component = load_component(ROOT / "component.toml")
    data = component.data
    assert data["schema"] == 4 and data["id"] == "mei"
    assert not data["build"]["depends_on"]
    assert component.order == ("verify-identity", "wheel")
    assert data["tasks"]["wheel"]["backend"]["options"]["member"] == data["id"]
    assert data["artifacts"] == {
        "wheel": {"kind": "package", "format": "wheel", "task": "wheel", "path": "mei-*.whl"}
    }
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert project["scripts"] == {"mei": "mei.cli:main"}


@pytest.mark.parametrize(
    ("field", "old", "new"),
    [
        ("version", 'version = "', 'version = "9.'),
        ("license", 'license = "Apache-2.0"', 'license = "MIT"'),
        ("mei.cli:main", "mei.cli:main", "wrong:main"),
    ],
)
def test_identity_check_uses_only_build_inputs(tmp_path, field, old, new):
    component, _ = scope_snapshot(load_component(ROOT / "component.toml"), tmp_path / "build")
    argv = component.data["tasks"]["verify-identity"]["backend"]["options"]["argv"]
    command = [sys.executable, "-ISB", component.root / argv[-1]]
    subprocess.run(command, cwd=tmp_path, check=True)
    project = component.root / "pyproject.toml"
    project.write_text(project.read_text().replace(old, new, 1))
    failed = subprocess.run(command, cwd=tmp_path, text=True, capture_output=True)
    assert failed.returncode != 0
    assert field in failed.stderr
