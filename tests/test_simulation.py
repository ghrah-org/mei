# SPDX-License-Identifier: Apache-2.0
"""在本地真实归档上检验系统包组合，禁止实际变更。"""

import json
from pathlib import Path

import pytest

from mei import simulation
from mei.cli import main


def run(capsys, *args, ok=True):
    code = main([*map(str, args), "--json"])
    captured = capsys.readouterr()
    assert not captured.err
    reply = json.loads(captured.out)
    assert reply["schema"] == 1 and reply["scope"] == "simulation"
    assert bool(reply["diagnostics"]) != ok, reply
    assert code == (0 if ok else 1)
    if reply["data"]:
        assert reply["data"]["simulate"] is True
        assert reply["data"]["compatible"] is ok
    assert not Path("instance").exists()
    assert not Path("ran").exists()
    return reply


def test_dry_run_all_actions(make, capsys):
    kernel = make("kernel")
    counter = make(
        "counter",
        options="""
requires = [{id="kernel",version="=1.0.0"}]
[hooks.postinst]
path = "scripts/check.py"
runner = "python3.15"
timeout_seconds = 1
writes = ["staging"]
""",
    )
    paths = {p: p.read_bytes() for p in Path().rglob("*") if p.is_file()}
    without = run(capsys, "add", "-s", counter, ok=False)
    assert "缺少依赖 kernel" in without["diagnostics"][0]
    result = run(capsys, "--simulate", "add", counter, kernel)
    assert result == run(capsys, "add", kernel, counter, "-s")
    change = result["data"]["changes"][0]
    assert change["before"] is None and change["after"]["hooks"] == ["postinst"]
    base = ["--installed", kernel, "--installed", counter]
    nothing = run(capsys, "-s", "add", *base, kernel)["data"]
    assert nothing["changes"] == [] and len(nothing["unchanged"]) == 2
    broken = run(capsys, "remove", "--simulate", *base, "kernel", ok=False)
    assert broken["diagnostics"] == without["diagnostics"]
    result = run(capsys, "remove", "-s", *base, "counter")["data"]
    assert result["changes"][0]["after"] is None
    assert result["unchanged"][0]["id"] == "kernel"
    assert not run(capsys, "remove", "-s", *base, "kernel", "counter")["data"]["unchanged"]
    assert main(["add", "-s", str(kernel), str(counter)]) == 0
    text = capsys.readouterr().out
    assert "拟新增 counter" in text and "postinst" in text and "未执行" in text
    assert paths == {p: p.read_bytes() for p in Path().rglob("*") if p.is_file()}


@pytest.mark.parametrize("action", ["add", "remove", "update"])
def test_no_real_changes_or_implicit_simulation(action, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = run(capsys, action, "unknown", ok=False)
    assert "--simulate" in result["diagnostics"][0] and result["data"] is None


def test_simulation_flag_cannot_run_other_commands(capsys):
    with pytest.raises(SystemExit) as error:
        main(["-s", "pack", "dir"])
    assert error.value.code == 2
    assert "--simulate" in capsys.readouterr().err


def test_update_checks_entire_result_not_intermediate_states(make, capsys):
    old = make("kernel", "0.1.0-alpha.0")
    new = make("kernel", "0.1.0-alpha.0", revision=2)
    manager = make("manager", options='requires=[{id="kernel",version="=0.1.0-alpha.0"}]')
    upgrade = make(
        "manager",
        version="2.0.0",
        options='requires=[{id="kernel",version="=0.1.0-alpha.0",revision=2}]',
    )
    args = ["update", "-s", "--installed", old, "--installed", manager]
    bad = run(capsys, *args, upgrade, ok=False)
    assert "修订 ≥ 2" in bad["diagnostics"][0]
    updated = run(capsys, *args, upgrade, new)["data"]["changes"]
    assert [change["id"] for change in updated] == ["kernel", "manager"]
    assert [updated[0][key]["revision"] for key in ("before", "after")] == [1, 2]
    assert updated[1]["after"]["version"] == "2.0.0"
    incompatible = make("kernel", version="0.1.0")
    assert "manager" in run(capsys, *args, incompatible, ok=False)["diagnostics"][0]


def test_one_sided_conflict_and_missing_dependency(make, capsys):
    kernel = make("kernel", "1.0.0-alpha.1")
    other = make(
        "other",
        options="""
requires=[{id="absent",version="=1.0.0"}]
conflicts=[{id="kernel",version=">=0.9.0, <1.0.0"}]
""",
    )
    failure = run(capsys, "add", "-s", "--installed", other, kernel, ok=False)
    missing, conflict = failure["diagnostics"]
    assert "absent" in missing
    assert "声明冲突" in conflict and "kernel 1.0.0-alpha.1" in conflict
    assert run(capsys, "remove", "-s", "--installed", other, "--installed", kernel, "other")


@pytest.mark.parametrize(
    ("version", "expression", "matched"),
    [
        ("1.0.0-alpha.10", ">1.0.0-alpha.2,<1.0.0", True),
        ("1.0.0-alpha.2", ">1.0.0-alpha.10", False),
        ("1.0.0-1", ">=1.0.0-0,<1.0.0-alpha", True),
        ("1.0.0-a", ">1.0.0-a.0", False),
        ("1.0.0-rc.1", ">0.9.0,<=1.0.0", False),
        ("1.0.0-rc.1", ">0.9.0-rc.1,<=1.0.0", False),
        ("1.0.0", ">1.0.0-rc.1,<=1.0.0", True),
        ("1.0.0+linux", "=1.0.0+other", True),
        ("1.10.0", ">=1.2.0,<2.0.0", True),
        ("2.0.0", ">=1.2.0,<2.0.0", False),
    ],
)
def test_semver(version, expression, matched):
    assert (
        simulation._matches(
            {"id": "probe", "version": expression},
            {"version": version, "revision": 1},
            conflict=False,
        )
        is matched
    )


def test_reject_ambiguous_or_unsupported_operations(make, capsys):
    first = make("probe")
    other = make("probe", options='conflicts=[{id="other",version="=1.0.0"}]')
    newer = make("probe", "1.1.0")
    for args, keyword in [
        (["add", first, other], "多个归档"),
        (["update", "--installed", first, other], "摘要不同"),
        (["remove", "--installed", first, "--installed", newer, "probe"], "多个归档"),
        (["update", "--installed", newer, first], "降级"),
        (["add", "--installed", first, newer], "update"),
        (["remove", "probe"], "没有该组件"),
        (["update", newer], "没有该组件"),
    ]:
        assert keyword in run(capsys, "-s", *args, ok=False)["diagnostics"][0]


def test_verify_installed_and_candidate_even_on_remove(make, capsys, monkeypatch):
    archive = make("probe")
    monkeypatch.setattr(simulation, "host_target", lambda: "foreign-arch")
    assert "不兼容" in run(capsys, "add", "-s", archive, ok=False)["diagnostics"][0]
    archive.write_bytes(b"broken")
    for args in (["add", archive], ["remove", "--installed", archive, "probe"]):
        assert "校验失败" in run(capsys, "-s", *args, ok=False)["diagnostics"][0]


def test_python_constraints_are_distinct_from_component_relationships():
    def provider(name, version, *requirements):
        return simulation._Package(
            {},
            "a" * 64,
            [],
            {"wheel": {"name": name, "version": version, "requires_dist": requirements}},
        )

    kernel = provider("test-kernel", "0.1.0a0")
    manager = provider(
        "manager",
        "1.0.0",
        "test_kernel==0.1.0a0",
        "other>=3",
        'test-kernel>8; python_version < "2"',
    )
    base = {"kernel": kernel, "manager": manager}
    errors, pending = simulation._check_wheels({}, base)
    assert not errors and pending == ["manager → other>=3"]
    errors, _ = simulation._check_wheels(base, {"manager": manager})
    assert "已移除" in errors[0]
    errors, _ = simulation._check_wheels(base, {**base, "kernel": provider("test-kernel", "1.0.0")})
    assert "test_kernel" in errors[0]
    errors, _ = simulation._check_wheels(base, {**base, "another": kernel})
    assert "重复提供" in errors[0]
