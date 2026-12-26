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


def _kernel_layout():
    return {
        "kind": "package-distribution",
        "schema": 1,
        "id": "kernel-only",
        "version": "0.3.0-alpha.1",
        "members": ["ghrah-kernel", "ghrah-service-manager"],
        "system": {
            "runtime": {"id": "python", "schema": 1, "options": {"version": "==3.15.*"}},
            "kernel": {"package": "ghrah-kernel", "artifact": "wheel"},
        },
        "boot": {"enabled": []},
    }


@pytest.mark.parametrize("case", ["wheel", "foreign-names", "executable"])
def test_legacy_kernel_binding(tmp_path, case):
    from mei.package_distribution import bind_distribution

    data = _kernel_layout()
    wheel = {"kind": "package", "format": "wheel", "path": "example.whl"}
    catalog = {name: {"wheel": wheel} for name in data["members"]}
    if case == "wheel":
        graph, uses = bind_distribution(data, tmp_path / "layout", tmp_path, catalog)
        assert not graph.native_kernel and uses == {}
        return
    if case == "executable":
        catalog["ghrah-kernel"]["wheel"] = {"kind": "executable", "format": "executable"}
        error = "package/wheel"
    else:
        data["members"].append("other")
        data["system"]["names"] = "names"
        data["services"] = {"names": {"package": "other", "definition": "names"}}
        data["boot"]["enabled"].append("names")
        catalog["other"] = {
            "wheel": wheel,
            "@names": {"kind": "assets", "format": "ghrah-service", "path": "names.toml"},
        }
        (tmp_path / "other").mkdir()
        (tmp_path / "other/names.toml").write_text(
            'kind="service"\nschema=2\nid="names"\nprovider="namespace"\n'
            'service_kind="namespace"\n[entry]\nartifact="wheel"\n'
            'loader.id="python-module"\nloader.schema=1\n'
            'loader.options.module="ghrah_kernel.integration.entry"\n'
            '[schemes.ns]\ncontract="ghrah.namespace/v1"\n'
            'actions=["bind","unbind","inspect","replace_bindings","binding_result"]\n'
        )
        error = "命名根"
    with pytest.raises(MeiError, match=error):
        bind_distribution(data, tmp_path / "layout", tmp_path, catalog)


@pytest.mark.parametrize("fault", ["old", "ordinary", "private", "tree", "extra", "unlocked"])
def test_kernel_resource_is_versioned_and_exclusive(fault):
    from mei.package_runtime import kernel_resource

    data = _kernel_layout()
    data["schema"] = 2
    data["members"].append("ghrah-kernel-rs")
    data["system"]["kernel"] = {"resource": "native"}
    ref = dict(package="ghrah-kernel-rs", export="kernel-host", format="executable", members=[])
    data["resources"] = {"native": ref}
    assert kernel_resource(data) == "native"
    if fault == "old":
        data["schema"] = 1
    elif fault == "ordinary":
        ref.update(package="other")
    elif fault == "private":
        ref["name"] = ref.pop("export")
    elif fault == "tree":
        ref["members"].append("program")
    elif fault == "extra":
        data["system"]["kernel"]["path"] = "/bin/other"
    else:
        data["members"].pop()
    with pytest.raises(ValueError, match="system.kernel"):
        kernel_resource(data)
