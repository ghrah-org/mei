# SPDX-License-Identifier: Apache-2.0
"""三类意图共用一份包约束，不把能力标识直接当包名。"""

import json
from hashlib import sha256

import pytest
from packaging_samples import BACKEND, ROOT, WEB

from mei.application.ability_plan import preview
from mei.cli import main
from mei.errors import MeiError
from mei.index import build_index

TARGET = "linux-x86_64-gnu"
MEMBER = dict(
    namespace="demo",
    name="files",
    member="demo.files.read",
    version="2.0.0",
    type="operation",
    ability_type="external",
)
REQUIRE = {"ability": "demo.files", "version": "2.0.0"}
AGENT = {"id": "work", "revision": 3, "members": [MEMBER]}


def row(name, *deps, revision=1):
    return {
        "id": name,
        "target": "linux-x86_64",
        "version": "1.0.0",
        "revision": revision,
        "sha256": sha256(f"{name}/{revision}".encode()).hexdigest(),
        "yanked": False,
        "requires": [{"id": dep, "version": "=1.0.0"} for dep in deps],
        "conflicts": [],
    }


def offer(pkg, member=MEMBER):
    return dict(
        **REQUIRE,
        provider=pkg["id"],
        package_sha256=pkg["sha256"],
        digest="a" * 64,
        source="host",
        members=[
            {
                "member": member["member"],
                "kind": member["type"],
                "ability_type": member["ability_type"],
            }
        ],
    )


def binding(provider):
    return {k: v for k, v in provider.items() if k not in {"source", "members"}}


def test_merge_agents_and_direct_shared_deps():
    app = row("app", "core")
    tool = row("tool", "core")
    extra = {"ability": "demo.more", "version": "1.0.0"}
    providers = [offer(app), {**offer(app, MEMBER | {"member": "demo.more.run"}), **extra}]
    request = {
        "agents": [AGENT, {**AGENT, "id": "other"}],
        "abilities": [MEMBER, extra],
        "providers": providers,
        "packages": ["tool"],
    }
    result = preview([app, tool, row("core")], TARGET, request)
    choice = result["selected"]
    assert [p["id"] for p in choice["packages"]] == ["app", "core", "tool"]
    assert len(choice["providers"]) == 2
    assert [r.get("agent") for r in choice["providers"][0]["required_by"]] == [
        "work",
        "other",
        None,
    ]
    assert not result["applied"]


@pytest.mark.parametrize(
    "change",
    [
        {"version": "2.0.1"},
        {"package_sha256": "8" * 64},
        {"provider": "unrelated"},
        {"members": []},
        {"members": [{"kind": "skill", "member": MEMBER["member"], "ability_type": "external"}]},
        {"members": [{"kind": "operation", "member": MEMBER["member"], "ability_type": "kernel"}]},
    ],
)
def test_exact_member_identity_and_package(change):
    app = row("app")
    with pytest.raises(MeiError, match="无可用提供方"):
        preview([app], TARGET, {"agents": [AGENT], "providers": [offer(app) | change]})


def test_cannot_splice_two_definitions():
    app, tool = row("app"), row("tool")
    write = MEMBER | {"member": "demo.files.write"}
    with pytest.raises(MeiError, match="单份定义"):
        preview(
            [app, tool],
            TARGET,
            {
                "agents": [AGENT],
                "abilities": [write],
                "providers": [offer(app), offer(tool, write)],
            },
        )


def test_conflict_backtracks_and_honours_pins():
    app, tool = row("app", "core"), row("tool", "runtime")
    core = row("core") | {"conflicts": [{"id": "existing", "version": "=1.0.0"}]}
    rows = [app, tool, core, row("runtime"), row("existing")]
    request = {
        "abilities": [REQUIRE],
        "providers": [offer(app), offer(tool)],
        "packages": ["existing"],
    }
    result = preview(rows, TARGET, request)
    assert result["selected"]["providers"][0]["provider"] == "tool"
    assert result["excluded"]
    with pytest.raises(MeiError, match="无兼容"):
        preview(rows, TARGET, request | {"bindings": [binding(offer(app))]})
    with pytest.raises(MeiError, match="锁定"):
        preview(rows, TARGET, request | {"bindings": [binding(offer(tool)) | {"digest": "c" * 64}]})


def test_alternatives_and_reuse():
    app, tool = row("app"), row("tool")
    request = {"agents": [AGENT], "providers": [offer(tool), offer(app)]}
    result = preview([app, tool], TARGET, request)
    assert result["selected"] is None and len(result["alternatives"]) == 2
    selected = preview([app, tool], TARGET, request, installed={"tool": tool})["selected"]
    assert selected["providers"][0]["provider"] == "tool"
    assert selected["packages"][0]["change"] == "reuse"
    with pytest.raises(MeiError, match="撤回"):
        preview(
            [app, tool | {"yanked": True}], TARGET, request | {"bindings": [binding(offer(tool))]}
        )


def test_exact_archive_even_if_newer_package_exists():
    app, new = row("app"), row("app", revision=2)
    request = {"agents": [AGENT], "providers": [offer(app)]}
    assert preview([app, new], TARGET, request)["selected"]["packages"][0]["revision"] == 1
    with pytest.raises(MeiError, match="禁止降级"):
        preview([app, new], TARGET, request, installed={"app": new})


def test_two_abilities_cannot_pin_different_revisions():
    a, b = row("app"), row("app", revision=2)
    extra = {"ability": "demo.more", "version": "1.0.0"}
    with pytest.raises(MeiError, match="不同的包修订"):
        preview(
            [a, b],
            TARGET,
            {
                "agents": [AGENT],
                "abilities": [extra],
                "providers": [offer(a), offer(b, MEMBER | {"member": "demo.more.run"}) | extra],
            },
        )


def test_cli_checks_package_archives_and_keeps_root_absent(tmp_path, capsys):
    repo = tmp_path / "index"
    index = build_index(repo, [ROOT / f"{key}.ghpkg" for key in (WEB, BACKEND)])
    app = next(r for r in index.entries if r["id"] == WEB)
    request = tmp_path / "request.json"
    request.write_text(json.dumps({"agents": [AGENT], "providers": [offer(app)]}))
    args = [
        "resolve",
        "--index",
        str(repo),
        "--target",
        TARGET,
        "--request",
        str(request),
        "--json",
    ]
    assert main(args) == 0
    report = json.loads(capsys.readouterr().out)["data"]
    assert report["index_sha256"] == index.digest
    assert {p["id"] for p in report["selected"]["packages"]} == {WEB, BACKEND}
    assert not (tmp_path / "mei-home").exists()
    assert main(args + ["--index-sha256", "0" * 64]) == 1
    assert "摘要" in capsys.readouterr().out
    index.archive(app).write_bytes(b"changed")
    assert main(args) == 1
    assert json.loads(capsys.readouterr().out)["data"] is None


def test_equal_namespace_and_name_and_multi_version():
    pkg = row("core")
    need = MEMBER | {"name": "demo", "member": "demo.action", "ability_type": "kernel"}
    provider = offer(pkg, need) | {"ability": "demo", "source": "builtin"}
    request = {"agents": [AGENT | {"members": [need]}], "providers": [provider]}
    assert preview([pkg], TARGET, request)["selected"]["providers"][0]["ability"] == "demo"
    with pytest.raises(MeiError, match="多个版本"):
        preview([pkg], TARGET, request | {"abilities": [need | {"version": "1.0.0"}]})
    with pytest.raises(MeiError, match="成员不属于"):
        preview([pkg], TARGET, request | {"abilities": [need | {"member": "different.action"}]})


def test_unresolved_cycle_or_wrong_target_and_missing_lock():
    a = row("a", "b")
    b = row("b", "a")
    request = {"agents": [AGENT], "providers": [offer(a)]}
    with pytest.raises(MeiError, match="成环"):
        preview([a, b], TARGET, request)
    with pytest.raises(MeiError, match="无兼容"):
        preview([a | {"target": "windows-x86_64"}, b], TARGET, request)
    with pytest.raises(MeiError, match="归档缺失"):
        preview([b], TARGET, request)


def test_installed_unrelated_roots_survive_without_expanding_template():
    app, core, unrelated = row("app", "core"), row("core"), row("other")
    current = {item["id"]: item for item in (app, core, unrelated)}
    request = {"agents": [AGENT], "providers": [offer(app)]}
    choice = preview(current.values(), TARGET, request, installed=current)["selected"]
    assert choice["related"] == ["app", "core"]
    assert {item["id"] for item in choice["packages"]} == current.keys()
    assert all(item["change"] == "reuse" for item in choice["packages"])


def test_product_budget_no_partial_plan():
    req = {"abilities": [], "providers": []}
    rows = [row("first"), row("second")]
    for n in range(9):
        key = {"ability": f"demo.part{n}", "version": "1.0.0"}
        req["abilities"].append(key)
        req["providers"].extend(
            offer(p, MEMBER | {"member": key["ability"] + ".run"}) | key for p in rows
        )
    with pytest.raises(MeiError, match="超过 256"):
        preview(rows, TARGET, req)


def test_precise_installation_keeps_preview_read_only(tmp_path):
    from mei.application.ability_plan import plan_installation
    from mei.application.offline import apply
    from mei.package_allocation import encode_record

    index = build_index(tmp_path / "index", [ROOT / f"{key}.ghpkg" for key in (WEB, BACKEND)])
    app = next(r for r in index.entries if r["id"] == WEB)
    root = tmp_path / "packages"
    req = {"agents": [AGENT], "providers": [offer(app)]}

    def plan(request):
        return plan_installation(index, TARGET, request, root=root, root_id="store")

    with pytest.raises(MeiError, match="多个"):
        plan({**req, "providers": [offer(i) for i in index.entries]})
    report = plan(req)
    assert not root.exists()
    target = report["installation"]
    assert target["requests"] == [WEB]
    result = apply(
        "add",
        target["requests"],
        root=root,
        index=index.root,
        operation="a",
        plan=encode_record(target["plan"]),
    )
    assert result["applied"] and not result["activated"]
    assert set(p["id"] for p in result["snapshot"]["packages"]) == {WEB, BACKEND}
    assert not plan(req)["installation"]["changes"]
    with pytest.raises(MeiError, match="安装根"):
        plan_installation(index, TARGET, req, root=root, root_id="other")
