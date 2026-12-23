# SPDX-License-Identifier: Apache-2.0
"""为只读模拟和离线事务构建独立的真实包。"""

import pytest

from mei.component import load_component
from mei.component_build import build_snapshot
from mei.package import pack


@pytest.fixture(autouse=True)
def isolate_sources(tmp_path, monkeypatch):
    monkeypatch.setenv("MEI_HOME", str(tmp_path / "mei-home"))
    monkeypatch.delenv("MEI_INDEX", raising=False)


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MEI_ROOT", raising=False)
    monkeypatch.delenv("MEI_INDEX", raising=False)
    monkeypatch.setenv("GHRAH_HOME", str(tmp_path / "instance"))

    def create(name, version="1.0.0", revision=1, options="", script=None):
        root = tmp_path / str(len(list(tmp_path.iterdir())))
        root.mkdir()
        (root / "component.toml").write_text(f"""
kind = "component"
schema = 3
id = "{name}"
version = "{version}"

[artifacts.content]
kind = "assets"
path = "data"
""")
        (root / "data").write_text("sample")
        (root / "scripts").mkdir()
        (root / "scripts/check.py").write_text(
            script or f"open({str(tmp_path / 'ran')!r}, 'w').close()"
        )
        (root / "package.toml").write_text(f"revision = {revision}\n{options}")
        delivery = root / "delivery"
        component = load_component(root / "component.toml")
        build_snapshot(component, "a" * 40, delivery, root, inputs={})
        path = root / f"{name}.ghpkg"
        pack(delivery, root / "package.toml", path)
        return path

    return create
