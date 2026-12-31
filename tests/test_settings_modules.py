# SPDX-License-Identifier: Apache-2.0
"""设置宿主与随包描述共用装配校验。"""

import json
from pathlib import Path

import pytest

from mei.manifest import ManifestError
from mei.settings_modules import FILE, HOST, settings_modules

PATCHES = json.loads((Path(__file__).parent / "fixtures/settings/rejected.json").read_bytes())


def graph(tmp_path):
    parent = {"slots": ["connections", "module-1"], "routes": {"module-catalog": {}}}
    selected = {HOST: {"feature": "web"}}
    definitions = {HOST: {"id": HOST, "observer": {"web": parent}}}
    deliveries = {}
    for key in ("clock-panel", "agentconf-client"):
        features = {"node": key + ".panel", "module": "view.js"}
        definitions[key] = {"id": key, "observer": {"web": features}}
        selected[key] = {
            "feature": "web",
            "assets": {"component": key, "artifact": "web"},
            "placement": {"parent": HOST, "slot": "auto"},
        }
        assets = tmp_path / key / "web"
        assets.mkdir(parents=True)
        deliveries[key] = (
            assets.parent,
            {"artifacts": {"web": {"path": "web", "format": "web-assets"}}},
        )
        descriptor = {
            "contract": "ghrah.settings.module",
            "version": 1,
            "id": "connections",
            "title": key,
            "description": "样本",
            "order": 0,
            "keywords": [],
            "group": "tools",
            **features,
        }
        (assets / FILE).write_text(json.dumps(descriptor))
        (assets / "view.js").write_text("throw Error()")
    return selected, definitions, deliveries


def test_distinct_providers(tmp_path):
    args = graph(tmp_path)
    rows = settings_modules(*args)
    assert [(r["provider"], r["slot"], r["descriptor"]["id"]) for r in rows] == [
        ("agentconf-client", "connections", "connections"),
        ("clock-panel", "module-1", "connections"),
    ]
    args[1][HOST]["observer"]["web"]["routes"] = {}
    assert settings_modules(*args) is None


@pytest.mark.parametrize(
    "patch",
    [
        *PATCHES,
        {"node": "agentconf-client.panel"},
        {"module": "other.js"},
        {"version": True},
        {"order": False},
    ],
)
def test_invalid(tmp_path, patch):
    args = graph(tmp_path)
    path = tmp_path / "clock-panel" / "web" / FILE
    path.write_text(json.dumps(json.loads(path.read_text()) | patch))
    with pytest.raises(ManifestError):
        settings_modules(*args)


@pytest.mark.parametrize("case", ["alias", "slot", "missing", "view", "duplicate", "full"])
def test_wrong_source(tmp_path, case):
    args = graph(tmp_path)
    assets = tmp_path / "clock-panel" / "web"
    if case == "alias":
        args[1]["clock-panel"]["id"] = "agentconf-client"
    elif case == "slot":
        args[0]["clock-panel"]["placement"]["slot"] = "connections"
    elif case == "missing":
        (assets / FILE).unlink()
    elif case == "view":
        (assets / "view.js").unlink()
    elif case == "duplicate":
        path = assets / FILE
        path.write_text('{"id":"other",' + path.read_text()[1:])
    else:
        args[1][HOST]["observer"]["web"]["slots"] = ["connections"]
    with pytest.raises(ManifestError):
        settings_modules(*args)
