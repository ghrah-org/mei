# SPDX-License-Identifier: Apache-2.0
"""只传送固定索引文件和按摘要寻址的归档。禁止重定向和自动解压。"""

import http.client
from ipaddress import ip_address, ip_network
from pathlib import Path
from urllib.parse import SplitResult, urlsplit

from mei.errors import MeiError

_LAN = tuple(
    ip_network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)


def endpoint(url: str, *, insecure_http_url: str | None = None) -> SplitResult:
    """每次读取配置和下载时核对完整地址，禁止把授权转给别的端点。"""
    if not isinstance(url, str) or not url.isascii() or any(not 32 < ord(c) < 127 for c in url):
        raise MeiError("无效的软件源地址")
    try:
        parsed = urlsplit(url)
        if (
            not parsed.hostname
            or parsed.username is not None
            or "?" in url
            or "#" in url
            or "\\" in url
            or parsed.netloc.endswith(":")
            or parsed.port == 0
            or parsed.scheme not in ("https", "http")
        ):
            raise ValueError
        if insecure_http_url is not None and (parsed.scheme != "http" or url != insecure_http_url):
            raise MeiError("HTTP 授权仅适用于登记时的完整 HTTP 软件源地址")
        if parsed.scheme == "http" and parsed.hostname not in ("127.0.0.1", "::1"):
            # is_private 还包含链路本地和保留地址。只允许 RFC 1918 及 IPv6 ULA。
            addr = ip_address(parsed.hostname)
            if "%" in parsed.hostname or not any(addr in network for network in _LAN):
                raise ValueError
            if insecure_http_url is None:
                raise MeiError("默认要求 HTTPS，私网 IP 的 HTTP 源须显式指定 --allow-insecure-http")
    except ValueError as exc:
        raise MeiError("软件源地址无效，明文授权只接受无凭据的私网 IP 地址") from exc
    return parsed


def fetch(source: dict, name: str, output: Path, limit: int) -> int:
    """按字节上限写入独占暂存文件，返回实际读取的正文长度。"""
    if source["kind"] == "directory":
        path = Path(source["path"]) / name
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            raise MeiError(f"目录源缺少普通文件 {name}")
        with path.open("rb") as stream, output.open("xb") as dest:
            return _transfer(stream, dest, limit)
    url = endpoint(source["path"], insecure_http_url=source.get("insecure_http_url"))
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
