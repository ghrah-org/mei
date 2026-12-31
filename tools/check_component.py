# SPDX-License-Identifier: Apache-2.0
"""从构建选区核对 mei 的命令身份。只依赖标准库及本次构建的源码。"""

import sys
import tomllib
from pathlib import Path


def main() -> None:
    """在生成 wheel 之前拒绝两份声明之间的漂移。"""
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "src"))
    from mei.project import component_version

    component = tomllib.loads((root / "component.toml").read_text(encoding="utf-8"))
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    version, sep, local = project["version"].partition("+")
    expected = {
        "id": project["name"],
        "version": component_version(version, "uv") + sep + local,
        "license": project["license"],
    }
    for key, value in expected.items():
        if component.get(key) != value:
            raise SystemExit(f"component.toml:{key} 与 pyproject.toml 不一致，期望 {value!r}")
    if project["name"] != "mei" or project.get("scripts", {}).get("mei") != "mei.cli:main":
        raise SystemExit("pyproject.toml: mei 命令必须指向 mei.cli:main")


if __name__ == "__main__":
    main()
