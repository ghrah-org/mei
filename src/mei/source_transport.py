# SPDX-License-Identifier: Apache-2.0
"""只传送固定索引文件和按摘要寻址的归档。禁止重定向和自动解压。"""

import http.client
from pathlib import Path
from urllib.parse import SplitResult, urlsplit

from mei.errors import MeiError


def endpoint(url: str) -> SplitResult:
    """正式端点使用 HTTPS。明文仅限本机回环测试。"""
    if not isinstance(url, str) or not url.isascii() or any(ord(c) <= 32 for c in url):
        raise MeiError("无效的软件源地址")
    try:
        parsed = urlsplit(url)
        if (
            not parsed.hostname
            or parsed.username is not None
            or parsed.query
            or parsed.fragment
            or "\\" in url
            or parsed.port == 0
            or not (
                parsed.scheme == "https"
                or (parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "::1"))
            )
        ):
            raise ValueError
    except ValueError as exc:
        raise MeiError("只允许无凭据的 HTTPS 地址或本机回环 HTTP 测试源") from exc
    return parsed


def fetch(source: dict, name: str, output: Path, limit: int) -> int:
    """按字节上限写入独占暂存文件，返回实际读取的正文长度。"""
    if source["kind"] == "directory":
        path = Path(source["path"]) / name
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            raise MeiError(f"目录源缺少普通文件 {name}")
        with path.open("rb") as stream, output.open("xb") as dest:
            return _transfer(stream, dest, limit)
    url = endpoint(source["path"])
    cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    connection = cls(url.hostname, url.port, timeout=20)
    try:
        connection.request(
            "GET", url.path.rstrip("/") + "/" + name, headers={"Accept-Encoding": "identity"}
        )
        with connection.getresponse() as response:
            if (
                response.status != 200
                or response.getheader("Content-Encoding", "identity") != "identity"
            ):
                raise MeiError(f"软件源获取失败 {name} HTTP {response.status}")
            if response.length is not None and response.length > limit:
                raise MeiError(f"软件源文件超过上限 {name}")
            expected = response.length
            with output.open("xb") as dest:
                size = _transfer(response, dest, limit)
            if expected is not None and size != expected:
                raise MeiError(f"软件源传输中断 {name}")
            return size
    except (OSError, http.client.HTTPException) as exc:
        raise MeiError(f"软件源连接或传输失败 {name}") from exc
    finally:
        connection.close()


def _transfer(stream, dest, limit):
    total = 0
    while chunk := stream.read(min(1 << 17, limit - total + 1)):
        total += len(chunk)
        if total > limit:
            raise MeiError("软件源文件超过声明的大小")
        dest.write(chunk)
    return total
