# SPDX-License-Identifier: Apache-2.0
"""验证原生制品的目标平台识别。"""

import struct

import pytest

from mei.errors import BuildError
from mei.native_artifact import incompatibility, target_parts, verify_native


def test_native_mach_load_command_distinguishes_apple_platforms(tmp_path):
    path = tmp_path / "probe"
    header = struct.pack("<8I", 0xFEEDFACF, 0x100000C, 0, 2, 1, 24, 0, 0)
    for platform_id in (1, 2):
        path.write_bytes(header + struct.pack("<6I", 0x32, 24, platform_id, 0, 0, 0))
        if platform_id == 1:
            verify_native(path, "darwin-aarch64", "executable", None)
        else:
            with pytest.raises(BuildError, match="不是 macOS"):
                verify_native(path, "darwin-arm64", "executable", None)


def test_target_aliases_preserve_abi_and_distinguish_missing_evidence():
    assert (
        target_parts("linux-amd64-gnu")
        == target_parts("linux-x64-gnu")
        == ("linux", "x86_64", "gnu")
    )
    assert target_parts("linux-aarch64") == ("linux", "arm64")
    assert not incompatibility("linux-x86_64", "linux-x64-musl")
    assert not incompatibility("linux-x64-gnu", "linux-amd64-gnu")
    assert "未知" in incompatibility("linux-x64-gnu", "linux-amd64")
    assert "ABI 不兼容" in incompatibility("linux-x64-gnu", "linux-amd64-musl")
    assert "平台" in incompatibility("windows-x64", "linux-amd64")
