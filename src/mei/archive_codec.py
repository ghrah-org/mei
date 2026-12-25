# SPDX-License-Identifier: Apache-2.0
"""受限的 ar、zstd 单帧和普通文件 USTAR。读取时不展开任何归档路径。"""

from collections.abc import Iterable, Iterator
from compression import zstd
from typing import BinaryIO

from mei.errors import MeiError
from mei.package_contract import check_path

MAGIC = b"!<arch>\n"
VERSION = b"1.0\n"
CONTROL = "control.tar.zst"
DATA = "data.tar.zst"
LIMITS = {CONTROL: 64 << 20, DATA: 1040 << 20}
MAX_ARCHIVE = 1056 << 20
CHUNK = 128 << 10
END = bytes(1024)
C = zstd.CompressionParameter
OPTIONS = {
    C.compression_level: 19,
    C.window_log: 23,
    C.nb_workers: 0,
    C.enable_long_distance_matching: 0,
    C.checksum_flag: 1,
    C.content_size_flag: 1,
    C.dict_id_flag: 0,
}


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise MeiError(message)


def _ar(name: str, size: int) -> bytes:
    return f"{name + '/':16}{'0':12}{'0':6}{'0':6}{'100644':8}{size:<10}`\n".encode("ascii")


def sections(stream: BinaryIO) -> dict[str, tuple[int, int]]:
    """只定位两个帧，确保成员、边界和对齐严格匹配。"""
    length = stream.seek(0, 2)
    stream.seek(0)
    _require(length <= MAX_ARCHIVE and stream.read(8) == MAGIC, "ar 魔数错误或归档大小超限")
    result = {}
    for name in ("ghpkg-binary", CONTROL, DATA):
        header = stream.read(60)
        number = header[48:58].rstrip(b" ")
        _require(number.isdigit(), f"{name} 的 ar 长度字段无效")
        size = int(number)
        _require(header == _ar(name, size), f"{name} 的 ar 头或成员顺序无效")
        offset = stream.tell()
        _require(0 < size <= length - offset, f"{name} 长度越界")
        if name == "ghpkg-binary":
            _require(size == 4 and stream.read(4) == VERSION, "不支持的 ghpkg-binary 版本")
        else:
            result[name] = (offset, size)
            stream.seek(offset + size)
        if size % 2:
            _require(stream.read(1) == b"\n", f"{name} 的 ar 对齐字节错误")
    _require(stream.tell() == length, "ar 尾部有额外内容")
    return result


def _length(first: bytes, cap: int) -> int:
    _require(
        len(first) >= 6 and first[:4] == b"\x28\xb5\x2f\xfd" and first[4] & 31 == 4,
        "zstd 魔数、字典、保留位或校验和标志不符",
    )
    size = zstd.get_frame_info(first).decompressed_size
    if size is None or not 1024 <= size <= cap or size % 512:
        raise MeiError("zstd 帧长度未知、未对齐或超限")
    if first[4] & 32:
        window = size
    else:
        window = (1 << (10 + (first[5] >> 3))) * (8 + (first[5] & 7)) // 8
    _require(window <= 8 << 20, "zstd 窗口大于 8 MiB")
    return size


def _expand(stream: BinaryIO, remaining: int, expected: int) -> Iterator[bytes]:
    dec = zstd.ZstdDecompressor(options={zstd.DecompressionParameter.window_log_max: 23})
    written = 0
    while not dec.eof:
        block = b""
        if dec.needs_input:
            block = stream.read(min(remaining, CHUNK))
            _require(bool(block), "zstd 帧被截断")
            remaining -= len(block)
        raw = dec.decompress(block, max_length=min(CHUNK, expected - written + 1))
        written += len(raw)
        _require(written <= expected, "zstd 解压超限")
        if raw:
            yield raw
    _require(
        not remaining and not dec.unused_data and written == expected,
        "zstd 帧拼接、尾随数据或解压长度错误",
    )


class TarReader:
    """控制区逐头核验，载荷区可直接对照已知文件表生成的唯一合法头。"""

    def __init__(
        self, stream: BinaryIO, section: tuple[int, int], name: str, *, expected: int | None = None
    ):
        offset, size = section
        stream.seek(offset)
        length = _length(stream.read(min(size, 18)), LIMITS[name])
        _require(expected is None or expected == length, f"{name} 长度与文件表不符")
        stream.seek(offset)
        self._chunks = _expand(stream, size, length)
        self._buffer = bytearray()

    def read(self, n: int) -> bytes:
        """恰好取出 n 字节，调用方先核验预算。"""
        while len(self._buffer) < n:
            block = next(self._chunks, None)
            if block is None:
                raise MeiError("USTAR 提前结束")
            self._buffer.extend(block)
        result = bytes(self._buffer[:n])
        del self._buffer[:n]
        return result

    def padding(self, size: int) -> None:
        """核对文件末尾对齐。"""
        n = -size % 512
        _require(self.read(n) == bytes(n), "USTAR 文件填充不为零")

    def finish(self, first: bytes = b"") -> None:
        """消费帧尾校验和，拒绝隐藏文件、额外零块与拼接帧。"""
        _require(
            first + self.read(1024 - len(first)) == END
            and not self._buffer
            and next(self._chunks, None) is None,
            "USTAR 结束块数量或位置错误",
        )


def header(path: str, size: int, mode: int) -> bytes:
    """只生成唯一的 UTF-8 USTAR 普通文件头，检查时逐字节比较。"""
    check_path(path)
    _require(mode in (0o644, 0o755) and 0 <= size <= 512 << 20, "USTAR 文件模式或大小超限")
    raw = path.encode()
    prefix = b""
    if len(raw) > 100:
        split = raw.find(b"/", len(raw) - 101, 156)
        if split <= 0:
            raise MeiError(f"USTAR 路径无法表示 {path}")
        prefix, raw = raw[:split], raw[split + 1 :]
    block = bytearray(512)
    block[: len(raw)] = raw
    block[100:148] = f"{mode:07o}\0{0:07o}\0{0:07o}\0{size:011o}\0{0:011o}\0".encode()
    block[148:157] = b"        0"
    block[257:265] = b"ustar\x0000"
    block[345 : 345 + len(prefix)] = prefix
    block[148:156] = f"{sum(block):06o}\0 ".encode()
    return bytes(block)


def control_files(reader: TarReader) -> dict[str, bytes]:
    """按固定顺序读取两个 JSON 和可选的单个 postinst 程序。"""
    result = {}
    for index in range(3):
        block = reader.read(512)
        if index == 2 and block == bytes(512):
            reader.finish(block)
            return result
        prefix = block[345:500].rstrip(b"\0")
        path = ((prefix + b"/" if prefix else b"") + block[:100].rstrip(b"\0")).decode()
        if index < 2:
            _require(path == ("package.json", "files.json")[index], "控制区记录顺序错误")
        else:
            _require(path.startswith("scripts/"), "控制区存在未知文件")
        digits = block[124:135]
        _require(all(48 <= b <= 55 for b in digits), "控制区大小字段无效")
        size = int(digits, 8)
        _require(size <= (8 << 20 if index < 2 else 1 << 20), "控制区文件过大")
        _require(block == header(path, size, 0o644), f"控制区 USTAR 头无效 {path}")
        result[path] = reader.read(size)
        reader.padding(size)
    reader.finish()
    return result


def tar_size(sizes: Iterable[int]) -> int:
    """由内容长度精确推导含头、填充和结束块的字节数。"""
    return 1024 + sum(512 + size + (-size % 512) for size in sizes)


def start_archive(stream: BinaryIO) -> None:
    """写入普通 ar 与版本标记。"""
    stream.write(MAGIC + _ar("ghpkg-binary", 4) + VERSION)


def write_frame(stream: BinaryIO, name: str, length: int, blocks: Iterable[bytes]) -> None:
    """给出准确输入长度，单线程压缩并回填 ar 成员长度。"""
    _require(length <= LIMITS[name], f"{name} 超过解压预算")
    offset = stream.tell()
    stream.write(bytes(60))
    encoder = zstd.ZstdCompressor(options=OPTIONS)
    encoder.set_pledged_input_size(length)
    for block in blocks:
        stream.write(encoder.compress(block))
    stream.write(encoder.compress(END, mode=encoder.FLUSH_FRAME))
    size = stream.tell() - offset - 60
    if size % 2:
        stream.write(b"\n")
    end = stream.tell()
    _require(end <= MAX_ARCHIVE, "归档大小超限")
    stream.seek(offset)
    stream.write(_ar(name, size))
    stream.seek(end)
