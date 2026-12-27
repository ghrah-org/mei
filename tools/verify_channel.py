# SPDX-License-Identifier: Apache-2.0
"""用两份已核准的主版目录源演练离线计划、签名同步、单次升级与撤回。"""

import argparse
import json
import os
import subprocess
import tempfile
import time
from contextlib import contextmanager
from functools import partial
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from threading import Thread

from mei.application.offline import apply, preview, query_status
from mei.channel import NAMESPACE, release_document
from mei.errors import MeiError, MissingArchiveError
from mei.index import Index, build_index, location
from mei.native_artifact import execution_target
from mei.package_allocation import encode_record
from mei.sources import configure, selected_index


def _check(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def _save(file, data):
    file.write_bytes(encode_record(data))


def _add_release(repo, source):
    index = Index.load(source)
    _check(index.binary, "只接收新版目录源")
    index.verify()
    return build_index(repo, [index.archive(row) for row in index.entries])


def _sign(repo, key, serial):
    raw = release_document(
        Index.load(repo), "local-test", execution_target(), serial, int(time.time()) + 3600
    )
    (repo / "release.json").write_bytes(raw)
    sig = subprocess.run(
        ["ssh-keygen", "-Y", "sign", "-n", NAMESPACE, "-f", str(key)],
        input=raw,
        capture_output=True,
        check=True,
    )
    (repo / "release.json.sig").write_bytes(sig.stdout)


@contextmanager
def _serve(repo):
    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), partial(Handler, directory=str(repo))) as server:
        thread = Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def _sync(out, label, repo, options, action):
    source = configure("sync", packages=("ghrah",))["sources"]["test"]
    direct = preview(action, ["ghrah"], index=repo, **options)
    report = preview(action, ["ghrah"], **options)
    _check(report["compatible"] and report["plan"] == direct["plan"], "目录源与签名源计划不同")
    _save(out / (label + "-preview.json"), report)
    plan = encode_record(report["plan"])
    (out / (label + "-plan.json")).write_bytes(plan)
    _check(apply(action, ["ghrah"], plan=plan, **options)["replayed"], "精确计划重放失败")
    if action == "add":
        _check(not options["root"].exists(), "预览创建了安装库")
    else:
        _check(query_status(options["root"])["revision"] == 1, "预览改变安装修订")
    result = apply(action, ["ghrah"], plan=plan, operation=label, **options)
    _save(out / (label + "-receipt.json"), result)
    return dict(
        source=source["release"],
        transfer=source["transfer"],
        changed=[c["id"] for c in report["changes"]],
    )


def run(before: Path, after: Path, out: Path, *, keep_install: bool = False) -> None:
    """记录受控源和精确计划，按需保留离线安装库。测试私钥只在临时区使用。"""
    out.mkdir(parents=True)
    repo = out / "catalog"
    result = {}
    previous = _add_release(repo, before)
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        os.environ["MEI_HOME"] = str(work / "home")
        os.environ.pop("MEI_INDEX", None)
        options = dict(root=(out if keep_install else work) / "install", root_id="test")
        key = work / "isolated"
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "isolated-test", "-f", str(key)],
            check=True,
        )
        public = out / "test.pub"
        public.write_bytes(key.with_suffix(".pub").read_bytes())
        _sign(repo, key, 1)
        with _serve(repo) as url:
            configure("add-remote", "test", url=url, publisher="local-test", key=public)
            result["initial"] = _sync(out, "initial", repo, options, "add")
            hit = configure("sync", packages=("ghrah",))["sources"]["test"]["transfer"]
            _check(hit["archive_bytes"] == 0, "命中缓存后仍重复获取归档")
            result["repeat"] = hit
            current = _add_release(repo, after)
            _sign(repo, key, 2)
            result["upgrade"] = _sync(out, "upgrade", repo, options, "update")
            transfer = result["upgrade"]["transfer"]
            expected = {r["sha256"] for r in current.entries} - {
                r["sha256"] for r in previous.entries
            }
            _check(set(transfer["fetched"]) == expected, "增量获取的归档与两版差异不符")
            plan = json.loads((out / "upgrade-plan.json").read_bytes())
            release = next(c["after"] for c in plan["changes"] if c["id"] == "ghrah")
            path = repo / location({"sha256": release})
            hidden = work / "missing"
            path.rename(hidden)
            try:
                preview("add", ["ghrah"], index=repo, root_id="missing")
            except MissingArchiveError as exc:
                _save(out / "missing.json", exc.detail)
            else:
                raise RuntimeError("缺失归档仍通过预览")
            finally:
                hidden.rename(path)
            build_index(repo, [], yank=(release,))
            _sign(repo, key, 3)
            result["withdrawal"] = configure("sync", packages=("ghrah",))["sources"]["test"][
                "transfer"
            ]
            trial = preview("add", ["ghrah"], root_id="new")
            if trial["compatible"]:
                _check(
                    trial["plan"]["changes"]
                    == json.loads((out / "initial-plan.json").read_bytes())["changes"],
                    "退回组合与原始选择不符",
                )
            else:
                _check("distribution-lock" in str(trial["diagnostics"]), "未知的撤回冲突")
                _save(out / "mixed-release-rejected.json", trial)
                changed = [c["after"] for c in plan["changes"] if c["id"] != "ghrah" and c["after"]]
                build_index(repo, [], yank=tuple(changed))
                _sign(repo, key, 4)
                result["coherent"] = configure("sync", packages=("ghrah",))["sources"]["test"][
                    "transfer"
                ]
                trial = preview("add", ["ghrah"], root_id="new")
                _check(
                    trial["compatible"]
                    and trial["plan"]["changes"]
                    == json.loads((out / "initial-plan.json").read_bytes())["changes"],
                    "未恢复上一版完整组合",
                )
            _check(
                trial["compatible"]
                and any(
                    row["sha256"] == release and row["reason"] == "已撤回"
                    for row in trial["excluded"]
                ),
                "未排除撤回的组合",
            )
            _save(out / "withdrawal-preview.json", trial)
        prior = configure("list")
        try:
            configure("sync")
        except MeiError:
            _check(configure("list") == prior, "停网后活动快照被替换")
        else:
            raise RuntimeError("停网时仍显示同步成功")
        _check(query_status(options["root"])["revision"] == 2, "已装实例发生变化")
        result["offline"] = selected_index(None).summary()
        _save(out / "comparison.json", result)
        print(
            json.dumps({k: result[k]["transfer"]["archive_bytes"] for k in ("initial", "upgrade")})
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--before", type=Path, required=True)
    parser.add_argument("--after", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--keep-install", action="store_true", help="保留 out/install 测试根供工具链复装"
    )
    args = parser.parse_args()
    run(args.before, args.after, args.out, keep_install=args.keep_install)
