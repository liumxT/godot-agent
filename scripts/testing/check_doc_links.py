#!/usr/bin/env python3
"""Markdown 相对链接校验（E13-B11）。

扫描仓库内的 Markdown 文件，校验站内相对链接与图片是否指向真实存在的文件，
并写入带提交 SHA 的 JSON 证据。外部链接（http/https/mailto 等）与纯锚点不校验。

用法::

    python3 scripts/testing/check_doc_links.py
    python3 scripts/testing/check_doc_links.py --root . --report artifacts/doc-links.json

退出码：``0`` 无断链；``1`` 存在断链或扫描失败。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[2]

# 生成物与工具目录不参与校验：release/ 是组装后的扁平拷贝，链接语义与源文档不同。
SKIP_DIRS = {
    ".git",
    ".venv",
    "__pycache__",
    ".godot",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".trae",
    "node_modules",
    "data",
    "logs",
    "artifacts",
    "build",
    "dist",
    "release",
    "_runtime",
}

_FENCE = re.compile(r"^\s{0,3}(```|~~~)")
_INLINE_CODE = re.compile(r"`[^`\n]*`")
_LINK = re.compile(r"!?\[[^\]\n]*\]\(\s*(<[^>\n]*>|[^)\s]+)(?:\s+(?:\"[^\"]*\"|'[^']*'))?\s*\)")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


@dataclass
class BrokenLink:
    file: str
    line: int
    target: str


@dataclass
class LinkReport:
    root: str
    scanned_files: int = 0
    links_checked: int = 0
    ignored_external: int = 0
    broken: list[BrokenLink] = field(default_factory=list)
    commit: str = ""
    generated_at: str = ""

    @property
    def ok(self) -> bool:
        return not self.broken


def _iter_markdown_files(root: Path) -> list[Path]:
    """优先使用 git 跟踪文件；git 不可用时遍历目录（跳过生成物与工具目录）。"""

    git = _which("git")
    if git:
        completed = subprocess.run(
            [git, "ls-files", "-z", "*.md"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode == 0 and completed.stdout:
            files = []
            for name in completed.stdout.split("\0"):
                if not name or any(part in SKIP_DIRS for part in Path(name).parts):
                    continue
                if not (root / name).is_dir():
                    files.append(root / name)
            return files

    files: list[Path] = []
    for path in root.rglob("*.md"):
        if not path.is_file() or any(part in SKIP_DIRS for part in path.parts):
            continue
        files.append(path)
    return sorted(files)


def _which(name: str) -> str | None:
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        candidate = Path(entry) / f"{name}.exe" if os.name == "nt" else Path(entry) / name
        if candidate.is_file():
            return str(candidate)
    return None


def _commit_sha(root: Path) -> str:
    for key in ("GITHUB_SHA", "CI_COMMIT_SHA", "GIT_COMMIT"):
        value = os.environ.get(key, "").strip()
        if value:
            return value
    git = _which("git")
    if git:
        completed = subprocess.run(
            [git, "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=False
        )
        if completed.returncode == 0 and completed.stdout.strip():
            return completed.stdout.strip()
    return "unknown"


def extract_links(text: str) -> list[tuple[int, str]]:
    """提取文本中的链接目标与行号，跳过围栏代码块与行内代码。"""

    links: list[tuple[int, str]] = []
    in_fence = False
    for number, line in enumerate(text.splitlines(), start=1):
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        stripped = _INLINE_CODE.sub("", line)
        for match in _LINK.finditer(stripped):
            target = match.group(1).strip()
            if target.startswith("<") and target.endswith(">"):
                target = target[1:-1].strip()
            links.append((number, target))
    return links


def _is_external(target: str) -> bool:
    if not target or target.startswith("#"):
        return True
    if target.startswith(("//", "/")):
        return True
    if _SCHEME.match(target):
        return True
    # Windows 绝对路径在文档里也不算站内相对链接
    return bool(re.match(r"^[A-Za-z]:[\\/]", target))


def _resolve_case_sensitive(base: Path, relative: str) -> Path | None:
    """按真实大小写逐级解析，保证本地 Windows 与 CI Linux 判定一致。"""

    current = base
    for part in Path(relative).parts:
        if part in {"", "."}:
            continue
        if part == "..":
            current = current.parent
            continue
        candidate = current / part
        # Windows 文件系统大小写不敏感，必须比对真实目录项名称，才能复现 Linux CI 的判定。
        try:
            names = {entry.name for entry in current.iterdir()}
        except OSError:
            return None
        if part not in names or not candidate.exists():
            return None
        current = candidate
    return current


def check_file(path: Path, root: Path, report: LinkReport) -> None:
    try:
        # 非法字节按替换字符处理：链接提取不依赖原文精确性，且需兼容本地 GBK 遗留文档。
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    report.scanned_files += 1
    for line, target in extract_links(text):
        if _is_external(target) or "{{" in target:
            report.ignored_external += 1
            continue
        report.links_checked += 1
        relative = unquote(urlsplit(target).path)
        if not relative:
            report.ignored_external += 1
            continue
        resolved = _resolve_case_sensitive(path.parent, relative)
        if resolved is None:
            report.broken.append(BrokenLink(path.relative_to(root).as_posix(), line, target))


def check(root: Path) -> LinkReport:
    report = LinkReport(root=str(root))
    for path in _iter_markdown_files(root):
        check_file(path, root, report)
    report.commit = _commit_sha(root)
    report.generated_at = time.strftime("%Y-%m-%d %H:%M:%S")
    return report


def write_report(report: LinkReport, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = asdict(report) | {"status": "PASS" if report.ok else "FAIL"}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Markdown 相对链接校验")
    parser.add_argument("--root", type=Path, default=ROOT, help="扫描根目录，默认仓库根")
    parser.add_argument(
        "--report",
        type=Path,
        default=ROOT / "artifacts" / "doc-links.json",
        help="证据 JSON 路径",
    )
    args = parser.parse_args(argv)

    root = args.root.resolve()
    report = check(root)
    write_report(report, args.report)

    if report.ok:
        print(
            f"[PASS] 文档链接: 扫描 {report.scanned_files} 个文件，"
            f"校验 {report.links_checked} 条站内链接，断链 0",
            flush=True,
        )
    else:
        print(
            f"[FAIL] 文档链接: 断链 {len(report.broken)} 条"
            f"（扫描 {report.scanned_files} 个文件，校验 {report.links_checked} 条）",
            flush=True,
        )
        for item in report.broken[:50]:
            print(f"  {item.file}:{item.line} -> {item.target}", flush=True)
        if len(report.broken) > 50:
            print(f"  ... 其余 {len(report.broken) - 50} 条见证据文件", flush=True)
    print(f"证据: {args.report}", flush=True)
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
