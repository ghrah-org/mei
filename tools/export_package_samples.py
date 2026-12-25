# SPDX-License-Identifier: Apache-2.0
"""逐字节核对工具链测试副本。默认只读，--write 显式导出。"""

import argparse
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--toolchain", required=True, type=Path)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    source = Path(__file__).resolve().parents[1] / "tests"
    dest = args.toolchain / "tests"
    if not (args.toolchain / "src/ghrah_toolchain").is_dir():
        parser.error("请指定 ghrah-toolchain 仓根")
    names = [
        "ghrah-observer.ghpkg",
        "ghrah-observer-backend.ghpkg",
        "other.ghpkg",
        "profile.ghpkg",
        "digests.json",
        "snapshot.json",
        "inputs.json",
        "lock.json",
        "reject.json",
        "index.json",
    ]
    paths = [Path("packaging_samples.py"), *(Path("fixtures/packaging") / name for name in names)]
    stale = []
    for path in paths:
        out = dest / path
        data = (source / path).read_bytes()
        if out.is_file() and out.read_bytes() == data:
            continue
        if args.write:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(data)
        else:
            stale.append(str(path))
    if stale:
        parser.error("缺失或不一致的包样本 " + ", ".join(stale))
    print(f"{len(paths)} 份工具链测试材料与 mei 一致")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
