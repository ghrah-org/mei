# SPDX-License-Identifier: Apache-2.0
"""在临时文件系统和本机 HTTP 服务上使用独立的测试签名者。"""

import json
import shutil
import subprocess
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest
from packaging_samples import BACKEND, WEB
from test_package_recovery import sample

from mei.application.offline import apply, preview, query_status
from mei.channel import NAMESPACE, ExpiredChannelError, release_document
from mei.cli import main
from mei.errors import MeiError, MissingArchiveError
from mei.index import Index, build_index, location
from mei.native_artifact import execution_target
from mei.package_allocation import encode_record
from mei.sources import configure, selected_index


@pytest.fixture
def directory(tmp_path):
    repo = tmp_path / "repo"
    build_index(repo, [sample(tmp_path, key) for key in (WEB, BACKEND)])
    return repo


def keypair(tmp, name):
    key = tmp / name
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    return key


def publish(repo, signing_key, number=1, **extra):
    data = release_document(
        Index.load(repo), "builder", execution_target(), number, int(time.time()) + 600
    )
    raw = encode_record(json.loads(data) | extra)
    (repo / "release.json").write_bytes(raw)
    result = subprocess.run(
        ["ssh-keygen", "-Y", "sign", "-n", NAMESPACE, "-f", str(signing_key)],
        input=raw,
        check=True,
        capture_output=True,
    )
    (repo / "release.json.sig").write_bytes(result.stdout)


@pytest.fixture
def channel(directory, tmp_path):
    if not shutil.which("ssh-keygen"):
        pytest.skip("远程源联验需要 OpenSSH")
    key = keypair(tmp_path, "test-key")
    publish(directory, key)
    requests = []
    cut = set()

    class Server(BaseHTTPRequestHandler):
        def do_GET(self):
            name = self.path.removeprefix("/site/")
            requests.append(name)
            path = directory / name
            if not path.is_file() or not path.resolve().is_relative_to(directory):
                self.send_error(404)
                return
            data = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data[:10] if name in cut else data)

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Server) as server:
        thread = Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/site"
            assert (
                main(
                    [
                        "source",
                        "add-remote",
                        "origin",
                        url,
                        "--publisher",
                        "builder",
                        "--key",
                        str(key) + ".pub",
                    ]
                )
                == 0
            )
            assert requests == []
            yield key, requests, cut
        finally:
            server.shutdown()
            thread.join()


def test_directory_exact_replay_and_missing_archive(directory, tmp_path, capsys):
    assert main(["source", "add-directory", "local", str(directory)]) == 0
    sync = configure("sync", packages=(BACKEND,))["sources"]["local"]
    assert sync["transfer"]["network_bytes"] == 0
    root = tmp_path / "install"
    options = dict(root=root, root_id="example")
    report = preview("add", [WEB], index=directory, **options)
    plan = encode_record(report["plan"])
    with pytest.raises(MissingArchiveError) as exc:
        apply("add", [WEB], plan=plan, **options)
    assert exc.value.detail["id"] == WEB and exc.value.detail["source_sha256"] == sync["sha256"]
    capsys.readouterr()
    assert main(["add", WEB, "--root", str(root), "--root-id", "example", "-s", "--json"]) != 0
    assert json.loads(capsys.readouterr().out)["data"] == exc.value.detail
    assert not root.exists()
    transfer = configure("sync", archives=(exc.value.detail["sha256"],))["sources"]["local"][
        "transfer"
    ]
    assert len(transfer["fetched"]) == len(transfer["cache_hits"]) == 1
    assert apply("add", [WEB], plan=plan, **options)["replayed"]
    assert not root.exists()
    assert apply("add", [WEB], plan=plan, operation="install", **options)["revision"] == 1
    assert preview("update", [WEB], **options)["changes"] == []


def test_remote_same_plan_partial_cache_and_no_network(channel, directory, tmp_path, capsys):
    key, requests, _ = channel
    capsys.readouterr()
    assert main(["sync", "--json", "--select", WEB]) == 0
    record = json.loads(capsys.readouterr().out)["data"]["sources"]["origin"]
    transfer = record["transfer"]
    assert len(transfer["fetched"]) == 2
    assert transfer["network_bytes"] == sum((directory / p).stat().st_size for p in requests)
    requests.clear()
    assert configure("sync")["sources"]["origin"]["transfer"]["archive_bytes"] == 0
    assert requests == ["release.json", "release.json.sig", "index.json"]
    requests.clear()
    root = tmp_path / "install"
    options = dict(root=root, root_id="example")
    report = preview("add", [WEB], **options)
    assert report["plan"] == preview("add", [WEB], index=directory, **options)["plan"]
    assert not root.exists()
    plan = encode_record(report["plan"])
    assert apply("add", [WEB], plan=plan, operation="install", **options)["revision"] == 1
    assert requests == []
    update = sample(tmp_path, WEB, revision=9)
    build_index(directory, [update])
    publish(directory, key, 2)
    record = configure("sync", packages=(WEB,))["sources"]["origin"]
    assert record["transfer"]["archive_bytes"] == update.stat().st_size
    assert len(requests) == 4
    report = preview("update", [WEB], **options)
    assert [item["id"] for item in report["changes"]] == [WEB]
    assert report["plan"]["requests"] == [WEB]
    assert report["sources"][0]["serial"] == 2
    assert (
        apply("update", [WEB], plan=encode_record(report["plan"]), operation="upgrade", **options)[
            "revision"
        ]
        == 2
    )
    assert len(requests) == 4


@pytest.mark.parametrize(
    "patch",
    [
        {"channel": "other"},
        {"publisher": "new"},
        {"target": "wrong"},
        {"expires": 1},
        {"issued": 2**40},
        {"serial": True},
        {"index_sha256": "0" * 64},
        {"key": "server-controlled"},
    ],
)
def test_bad_signed_metadata_keeps_last_snapshot(channel, directory, patch):
    key, _, _ = channel
    good = configure("sync")
    publish(directory, key, **patch)
    with pytest.raises(MeiError):
        configure("sync")
    assert configure("list") == good
    selected_index(None).verify()


def test_expiry_prevents_replay_but_keeps_installed_state(channel, tmp_path, monkeypatch):
    configure("sync")
    root = tmp_path / "root"
    options = dict(root=root, root_id="demo")
    plan = preview("add", [WEB], **options)["plan"]
    apply("add", [WEB], plan=encode_record(plan), operation="first", **options)
    future = time.time() + 900
    monkeypatch.setattr(time, "time", lambda: future)
    with pytest.raises(ExpiredChannelError):
        configure("sync")
    with pytest.raises(ExpiredChannelError, match="过期"):
        preview("update", [WEB], **options)
    assert query_status(root)["revision"] == 1


def test_pin_rotation_and_serial_history(channel, directory, tmp_path):
    key, _, _ = channel
    previous = configure("sync")["sources"]["origin"]["key_sha256"]
    other = keypair(tmp_path, "new-key")
    publish(directory, other, 2)
    with pytest.raises(MeiError, match="签名"):
        configure("sync")
    with pytest.raises(MeiError, match="公钥"):
        configure("rotate", "origin", key=other.with_suffix(".pub"), previous="a" * 64)
    assert (
        main(
            [
                "source",
                "rotate",
                "origin",
                "--previous-key-sha256",
                previous,
                "--key",
                str(other) + ".pub",
            ]
        )
        == 0
    )
    record = configure("sync")["sources"]["origin"]
    assert record["rotations"][0]["previous"] == previous
    assert record["release"]["key_sha256"] != previous
    publish(directory, key, 3)
    with pytest.raises(MeiError, match="签名"):
        configure("sync")
    for serial in (1, 2):
        publish(directory, other, serial, expires=int(time.time()) + 1200)
        with pytest.raises(MeiError, match="序号"):
            configure("sync")


def test_broken_archive_or_interruption_preserves_previous(channel, directory, tmp_path):
    key, _, cut = channel
    previous = configure("sync")
    before = selected_index(None)
    out = build_index(directory, [sample(tmp_path, WEB, revision=9)])
    publish(directory, key, 2)
    entry = next(row for row in out.entries if row["id"] == WEB and row["revision"] == 9)
    cut.add(location(entry))
    with pytest.raises(MeiError, match="中断"):
        configure("sync")
    assert configure("list") == previous
    cut.clear()
    path = directory / location(entry)
    path.write_bytes(b"x" * entry["size"])
    with pytest.raises(MeiError):
        configure("sync")
    assert configure("list") == previous
    before.verify()
    assert selected_index(None).root == before.root


def test_damaged_cache_is_verified_before_reuse(channel, directory):
    _, requests, _ = channel
    configure("sync")
    current = selected_index(None)
    row = current.entries[0]
    damaged = current.archive(row)
    damaged.write_bytes(b"X" * row["size"])
    with pytest.raises(MeiError):
        preview("add", [WEB])
    requests.clear()
    record = configure("sync")["sources"]["origin"]
    assert record["transfer"]["fetched"] == [row["sha256"]]
    assert requests[-1] == location(row)
    selected_index(None).verify()


def test_yank_needs_explicit_recovery_for_exact_plan(channel, directory, tmp_path):
    key, _, _ = channel
    configure("sync")
    options = dict(root=tmp_path / "example", root_id="test")
    plan = preview("add", [WEB], **options)["plan"]
    sha = next(c["after"] for c in plan["changes"] if c["id"] == WEB)
    old = (directory / "index.json").read_bytes()
    current = build_index(directory, [], yank=(sha,))
    publish(directory, key, 2)
    configure("sync")
    denied = preview("add", [WEB], **options)
    assert not denied["compatible"] and "已撤回" in str(denied["excluded"])
    with pytest.raises(MeiError, match="source_sha256"):
        apply("add", [WEB], plan=encode_record(plan), **options)
    plan["source_sha256"] = current.digest
    with pytest.raises(MeiError, match="撤回"):
        apply("add", [WEB], plan=encode_record(plan), **options)
    assert main(["sync", "--recover-yanked", sha]) == 0
    path = tmp_path / "plan.json"
    path.write_bytes(encode_record(plan))
    command = [
        "add",
        WEB,
        "--root",
        str(options["root"]),
        "--root-id",
        "test",
        "--recover-yanked",
        sha,
    ]
    assert main([*command, "--check-plan", str(path)]) == 0
    assert not options["root"].exists()
    assert main([*command, "--apply-plan", str(path), "--operation", "rescue"]) == 0
    record = apply(
        "add", [WEB], plan=path.read_bytes(), operation="rescue", recover=[sha], **options
    )
    assert record["recovered"] == [dict(id=WEB, sha256=sha, source_sha256=current.digest)]
    (directory / "index.json").write_bytes(old)
    publish(directory, key, 3)
    with pytest.raises(MeiError, match="撤回"):
        configure("sync")


def test_directory_rejects_identity_change_and_wrong_target(directory, tmp_path):
    configure("add-directory", "local", directory)
    first = configure("sync")
    alternate = tmp_path / "other"
    build_index(
        alternate, [sample(tmp_path, BACKEND), sample(tmp_path, WEB, summary="改写同一身份")]
    )
    (directory / "index.json").write_bytes((alternate / "index.json").read_bytes())
    with pytest.raises(MeiError, match="同号重发"):
        configure("sync")
    assert configure("list") == first
    configure(
        "add-directory",
        "wrong",
        alternate,
        target="windows-x86_64" if execution_target().startswith("linux") else "linux-x86_64",
    )
    with pytest.raises(MeiError, match="目标"):
        configure("sync", "wrong")


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org",
        "file:///tmp",
        "https://a:b@example.org",
        "http://localhost/a",
        "https://x#token",
        "https://x/?a",
    ],
)
def test_invalid_endpoint_never_registers(tmp_path, url):
    from mei.source_transport import endpoint

    with pytest.raises(MeiError):
        endpoint(url)


def test_build_release_and_channel_pin(directory, tmp_path, capsys):
    other = tmp_path / "beta"
    assert (
        main(
            [
                "index",
                "build",
                "--channel",
                "beta",
                "--out",
                str(other),
                *map(str, (directory / "pool").glob("*.ghpkg")),
            ]
        )
        == 0
    )
    with pytest.raises(MeiError, match="渠道"):
        Index.load(other)
    release = other / "release.json"
    cmd = [
        "index",
        "release",
        "--index",
        str(other),
        "--channel",
        "beta",
        "--publisher",
        "client",
        "--target",
        execution_target(),
        "--serial",
        "42",
        "--expires",
        str(int(time.time()) + 500),
        "--out",
        str(release),
    ]
    assert main(cmd) == 0
    assert json.loads(release.read_bytes())["channel"] == "beta"
    assert main(cmd) != 0
    configure("add-directory", "beta", other, channel="beta")
    first = configure("sync")["sources"]["beta"]
    assert configure("sync")["sources"]["beta"]["snapshot"] == first["snapshot"]
    assert main(["index", "verify", "--channel", "beta"]) == 0
    assert main(["index", "list", "--channel", "unstable"]) != 0
    assert main(["sync", "--archive", "a" * 64]) != 0
    current = selected_index(None)
    (current.root / "index.json").write_bytes(b"{}")
    with pytest.raises(MeiError):
        selected_index(None)
    configure("sync")
    selected_index(None).verify()


def test_legacy_source_is_not_a_binary_channel(make, tmp_path):
    old = tmp_path / "legacy"
    build_index(old, [make("demo")])
    configure("add-directory", "legacy", old)
    with pytest.raises(MeiError, match="ZIP"):
        configure("sync")
    assert configure("list")["sources"]["legacy"]["sha256"] is None


def test_cache_failure_does_not_promote_partial_snapshot(directory, tmp_path, monkeypatch):
    configure("add-directory", "demo", directory)
    first = configure("sync")
    build_index(directory, [sample(tmp_path, WEB, revision=9)])
    from pathlib import Path

    replace = Path.replace

    def interrupted(self, dst):
        if self.name == "sources.json":
            raise OSError("模拟中断")
        return replace(self, dst)

    monkeypatch.setattr(Path, "replace", interrupted)
    with pytest.raises(OSError, match="模拟中断"):
        configure("sync")
    assert first == configure("list")
    selected_index(None).verify()


def test_retained_and_new_profiles_both_enforce_exact_members(tmp_path):
    from packaging_samples import archive

    from mei.native_artifact import incompatibility

    if incompatibility("linux-x86_64", execution_target()):
        pytest.skip("组合样本限定 Linux x86_64")
    source = tmp_path / "source"
    files = []
    for name in ("profile", WEB, BACKEND):
        path = tmp_path / (name + ".ghpkg")
        path.write_bytes(archive(name))
        files.append(path)
    build_index(source, files)
    base = dict(root=tmp_path / "root", root_id="demo", index=source)
    initial = preview("add", ["desktop-demo"], **base)
    assert initial["compatible"], initial
    apply("add", ["desktop-demo"], plan=encode_record(initial["plan"]), operation="initial", **base)
    current = build_index(source, [sample(tmp_path, WEB, revision=9)])
    for result in (
        preview("update", [WEB], **base),
        preview("add", ["desktop-demo"], index=source),
    ):
        assert not result["compatible"] and result["plan"] is None
        assert "distribution-lock" in result["diagnostics"][0]
    doc = initial["plan"]
    doc["source_sha256"] = current.digest
    wrong = next(row for row in current.entries if row["id"] == WEB and row["revision"] == 9)
    next(change for change in doc["changes"] if change["id"] == WEB)["after"] = wrong["sha256"]
    with pytest.raises(MeiError, match="distribution-lock"):
        apply("add", ["desktop-demo"], plan=encode_record(doc), root_id="demo", index=source)
    assert query_status(base["root"])["revision"] == 1


@pytest.mark.parametrize(
    "host", ["10.0.0.1", "172.16.0.1", "172.31.255.254", "192.168.91.79", "[fd00::1]"]
)
def test_lan_requires_exact_grant(host):
    from mei.source_transport import endpoint

    url = f"http://{host}:18080/v1/"
    with pytest.raises(MeiError, match="--allow-insecure-http"):
        endpoint(url)
    assert endpoint(url, insecure_http_url=url).hostname == host.strip("[]")


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org",
        "http://localhost",
        "http://8.8.8.8",
        "http://172.15.255.255",
        "http://172.32.0.1",
        "http://100.64.0.1",
        "http://169.254.169.254",
        "http://0.0.0.0",
        "http://192.0.2.1",
        "http://[::ffff:192.168.1.1]",
        "http://[fe80::1]",
        "http://[fd00::1%25eth0]",
        "http://user:pass@10.1.1.1",
        "http://10.1.1.1/?token",
        "http://10.1.1.1/#anchor",
        "http://10.1.1.1:0",
        "http://10.1.1.1:65536",
        "http://10.1",
        "http://010.1.1.1",
        "http://10.1.1.1:",
        "https://10.1.1.1/",
    ],
)
def test_http_flag_cannot_authorize_other_addresses(url):
    from mei.source_transport import endpoint

    with pytest.raises(MeiError):
        endpoint(url, insecure_http_url=url)


def test_http_grant_is_local_and_does_not_relax_signatures(channel, directory, monkeypatch, capsys):
    import http.client

    key, requests, _ = channel
    original = configure("list")
    url = original["sources"]["origin"]["path"].replace("127.0.0.1", "192.168.91.79")
    args = [
        "source",
        "add-remote",
        "lan",
        url,
        "--publisher",
        "builder",
        "--key",
        str(key) + ".pub",
    ]
    assert main(args) != 0
    with pytest.raises(SystemExit):
        main([*args, "--allow-insecure"])
    assert configure("list") == original
    assert main([*args, "--allow-insecure-http"]) == 0
    assert "传输未加密" in capsys.readouterr().out
    assert requests == []
    assert configure("list")["sources"]["lan"]["insecure_http_url"] == url
    assert main([*args[:2], "other", *args[3:]]) != 0
    # 只将测试连接送到回环夹具，不请求真实局域网。
    connection = http.client.HTTPConnection

    def local(host, port, **kwargs):
        assert host == "192.168.91.79"
        return connection("127.0.0.1", port, **kwargs)

    monkeypatch.setattr(http.client, "HTTPConnection", local)
    first = configure("sync", "lan")
    assert first["active"] == "origin"
    assert "insecure_http_url" not in first["sources"]["origin"]
    assert first["sources"]["lan"]["transfer"]["archive_bytes"] > 0
    (directory / "release.json.sig").write_bytes(b"invalid")
    requests.clear()
    with pytest.raises(MeiError):
        configure("sync", "lan")
    assert requests == ["release.json", "release.json.sig"]
    assert configure("list") == first
    configure("remove", "lan")
    assert main(args) != 0


@pytest.mark.parametrize("new", ["http://10.0.0.2/a", "http://10.0.0.1:81/a", "http://10.0.0.1/b"])
def test_http_grant_cannot_move(channel, new, tmp_path):
    from mei.source_transport import fetch

    key, requests, _ = channel
    data = configure(
        "add-remote",
        "lan",
        url="http://10.0.0.1/a",
        publisher="builder",
        key=key.with_suffix(".pub"),
        allow_insecure_http=True,
    )
    source = data["sources"]["lan"]
    source["path"] = new
    (tmp_path / "mei-home/sources.json").write_text(json.dumps(data))
    with pytest.raises(MeiError, match="完整 HTTP"):
        configure("sync", "lan")
    with pytest.raises(MeiError, match="完整 HTTP"):
        fetch(source, "release.json", tmp_path / "unused", 16384)
    assert requests == []


def test_lan_rejects_redirect(monkeypatch, tmp_path):
    import http.client
    from unittest.mock import MagicMock

    from mei.source_transport import fetch

    connection = MagicMock()
    response = connection.getresponse.return_value.__enter__.return_value
    response.status = 302
    response.getheader.return_value = "http://10.1.1.2/"
    monkeypatch.setattr(http.client, "HTTPConnection", lambda *a, **kw: connection)
    url = "http://10.1.1.1/"
    source = {"kind": "remote", "path": url, "insecure_http_url": url}
    with pytest.raises(MeiError, match="HTTP 302"):
        fetch(source, "release.json", tmp_path / "unused", 16384)
    connection.request.assert_called_once()
    assert not (tmp_path / "unused").exists()
