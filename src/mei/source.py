# SPDX-License-Identifier: Apache-2.0
"""组件和发行版共用的源码位置与本地 Git 版本解析。"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from mei.build import normalize_commit
from mei.errors import BuildError, SourceError
from mei.process import run_command


def require_git() -> None:
    if shutil.which("git") is None:
        raise SourceError("从源码仓构建或更新需要 Git；请安装 Git 并确保 git 在 PATH 中。")


@dataclass(frozen=True)
class RepositorySource:
    location: str
    remote: bool

    @classmethod
    def parse(cls, value: str | Path) -> RepositorySource:
        """保留远程身份；本地路径规范化，不将 URL 转成当前目录下的 Path。"""
        text = str(value)
        if not text or any(ord(char) < 32 for char in text) or text.startswith("-"):
            raise SourceError("源码仓位置无效")
        if "://" in text:
            try:
                parts = urlsplit(text)
                if parts.scheme not in {"https", "http", "ssh", "file"}:
                    raise ValueError("不支持的 Git URL 协议")
                if parts.query or parts.fragment or parts.password is not None:
                    raise ValueError("仓库 URL 不能包含密码、查询参数或片段")
                if parts.scheme in {"http", "https"} and parts.username is not None:
                    raise ValueError("HTTPS 认证请通过 Git credential helper 配置，不写入仓库 URL")
                if parts.scheme != "file" and (not parts.hostname or not parts.path.strip("/")):
                    raise ValueError("仓库 URL 缺少主机或路径")
                if parts.scheme == "file" and (
                    parts.netloc not in {"", "localhost"} or not parts.path.startswith("/")
                ):
                    raise ValueError("file URL 必须指向本机绝对路径")
            except ValueError as exc:
                raise SourceError(f"无效仓库 URL: {exc}") from None
            return cls(text, True)
        # scp 风格只识别显式 user@host:path，避免把 Windows 盘符误认成主机。
        if re.fullmatch(r"[^/@:\s]+@[^/:\s]+:.+", text):
            return cls(text, True)
        return cls(str(Path(text).expanduser().resolve()), False)


@dataclass
class RefSource:
    """签出源：latest、branch:<name>、tag:<name> 或 commit:<sha>。"""

    kind: str  # latest / branch / tag / commit
    value: str | None

    @classmethod
    def parse(cls, raw: str | None) -> RefSource:
        """解析源串；``None`` 视为默认 ``latest``，非法格式 → ``SourceError``。"""
        if raw is None:
            return cls(kind="latest", value=None)
        text = raw.strip()
        if text == "latest":
            return cls(kind="latest", value=None)
        if ":" in text:
            kind, _, value = text.partition(":")
            if kind in ("branch", "tag", "commit") and value:
                return cls(kind=kind, value=value)
        raise SourceError(
            f"源码版本格式无效: {raw!r}（应为 latest | branch:<n> | tag:<n> | commit:<sha>）"
        )

    def render(self) -> str:
        if self.kind == "latest":
            return "latest"
        return f"{self.kind}:{self.value}"


def resolve_commit(repo: Path, source: RefSource) -> str:
    """仅从本地已有的 Git 引用选择一个可构建的提交。"""
    require_git()
    if source.kind == "latest" and (repo / "HEAD").is_file():
        # bare 远程缓存的默认分支，不以其他试验分支的日期决定安装目标。
        sha = "HEAD"
    elif source.kind == "latest":
        # 注解标签的 %(objectname) 是 tag 对象，须 peel 成 commit
        out = run_command(
            [
                "git",
                "-C",
                str(repo),
                "for-each-ref",
                "--sort=-committerdate",
                "--count=1",
                "--format=%(if)%(*objectname)%(then)%(*objectname)%(else)%(objectname)%(end)",
            ],
            error=SourceError,
        ).stdout.strip()
        if not out:
            raise SourceError(f"仓库中没有可用于 latest 的分支或标签: {repo}")
        sha = out.splitlines()[0].strip()
    else:
        sha = source.value or ""
        if source.kind == "branch":
            sha = f"refs/heads/{sha}"
        elif source.kind == "tag":
            sha = f"refs/tags/{sha}"
    try:
        return normalize_commit(repo, sha)
    except BuildError as exc:
        raise SourceError(str(exc)) from exc
