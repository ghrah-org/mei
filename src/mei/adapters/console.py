# SPDX-License-Identifier: Apache-2.0
"""独立命令和嵌入命令的公共 JSON 响应。"""

import json


def emit(scope: str, data: dict | None, diagnostics: list[str] | None = None) -> None:
    """在标准输出写入一条 Schema 1 结果，不修改用例数据。"""
    print(
        json.dumps(
            {"schema": 1, "scope": scope, "data": data, "diagnostics": diagnostics or []},
            ensure_ascii=False,
        )
    )
