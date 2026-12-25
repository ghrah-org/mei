# SPDX-License-Identifier: Apache-2.0
"""发行版只锁定声明的成员，持有期间可以生成独立文件树。"""

import json

import pytest
from packaging_samples import BACKEND, WEB, read, records

from mei.errors import MeiError
from mei.package_distribution import distribution_documents
from mei.package_runtime import inventory
from mei.package_snapshot import InstalledSnapshot


def layout():
    return {
        **json.loads(read("inputs.json")),
        "kind": "package-distribution",
        "members": [BACKEND, WEB],
    }


def test_observer_documents_and_materialization(tmp_path):
    with InstalledSnapshot(read("snapshot.json"), records()) as snap:
        raw, inputs = distribution_documents(snap, "desktop-demo", layout())
        assert json.loads(inputs) == json.loads(read("inputs.json"))
        lock = json.loads(raw)
        assert lock == json.loads(read("lock.json"))
        packages = {k: {"package": snap.metadata(k), "files": snap.files(k)} for k in snap.pins()}
        snap.materialize(lock["members"], tmp_path / "packages")
        with pytest.raises(FileExistsError):
            snap.materialize(lock["members"], tmp_path / "packages")
    catalog = inventory(tmp_path, lock, packages)
    assert catalog[BACKEND]["@observer"]["format"] == "ghrah-service"
    assert catalog[WEB]["style"]["export"] == "style"
    path = tmp_path / "packages" / WEB / catalog[WEB]["style"]["path"] / "theme.css"
    assert path.read_bytes() == b":root {}\n"
    path.write_bytes(b"broken")
    with pytest.raises(ValueError, match="摘要"):
        inventory(tmp_path, lock, packages)


@pytest.mark.parametrize("names", [[WEB], [WEB, WEB], [WEB, "desktop-demo"], ["unavailable"]])
def test_reject_invalid_members(names):
    with InstalledSnapshot(read("snapshot.json"), records()) as snap, pytest.raises(MeiError):
        distribution_documents(snap, "desktop-demo", dict(layout(), members=names))


def test_no_legacy_sources_or_colliding_instance_names():
    data = layout()
    with InstalledSnapshot(read("snapshot.json"), records()) as snap:
        for extra in ({"components": {}}, {"templates": data["services"]}, {"schema": True}):
            with pytest.raises(MeiError):
                distribution_documents(snap, "desktop-demo", data | extra)
