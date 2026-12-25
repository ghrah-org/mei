# SPDX-License-Identifier: Apache-2.0
"""验证 mei 离线服务入口与固定规则的版本、诊断及依赖边界。"""

import subprocess
import sys

import pytest

from mei import service_contract
from mei.manifest import ManifestError
from mei.service import check_service_artifacts, load_service, verify_contract

SERVICE = """kind="service"
schema=1
id="catalog"
provider="catalog"
service_kind="worker"
entry={type="executable",artifact="bin"}
schemes.directory={contract="catalog/v1",actions=["read"]}
exports.models={scheme="directory",actions=["read"]}
"""


def test_rule_digest_rejects_inconsistent_copy(monkeypatch):
    verify_contract.cache_clear()
    monkeypatch.setattr(service_contract, "contract_digest", lambda: "0" * 64)
    with pytest.raises(ManifestError, match="摘要不一致"):
        verify_contract()


def test_generated_parser_is_independent(tmp_path):
    path = tmp_path / "catalog.toml"
    path.write_text(SERVICE)
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from pathlib import Path; from mei.service import load_service;"
            "assert load_service(Path(sys.argv[1]))['id']=='catalog';"
            "assert not {'ghrah_kernel','ghrah_service_manager','ghrah_toolchain'}"
            " & sys.modules.keys()",
            path,
        ],
        check=True,
    )
    service = load_service(path)
    check_service_artifacts(service, {"bin": {"kind": "executable"}}, "catalog")
    with pytest.raises(ManifestError, match="entry.artifact"):
        check_service_artifacts(service, {"bin": {"kind": "assets"}}, "catalog")


@pytest.mark.parametrize(
    ("change", "error"),
    [
        (('provider="catalog"', 'provider="catalog--demo"'), "provider"),
        (("schema=1", "schema=1.0"), "schema"),
        (('scheme="directory"', 'scheme="bad"'), "exports.models.scheme"),
        (('actions=["read"]', "actions=[]"), "actions"),
        (('artifact="bin"', 'artifact="bin",args=["--credential=x"]'), "entry.args"),
    ],
)
def test_preserve_cli_diagnostics(tmp_path, change, error):
    path = tmp_path / "catalog.toml"
    path.write_text(SERVICE.replace(*change))
    with pytest.raises(ManifestError, match=error) as exc:
        load_service(path)
    assert str(path) in str(exc.value)
    assert exc.value.exit_code == 3
