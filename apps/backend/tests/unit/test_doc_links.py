"""E13-B11：Markdown 相对链接校验。

覆盖链接提取（跳过代码块/行内代码）、外部链接豁免、断链定位与大小写敏感判定。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
CHECKER_PATH = REPO_ROOT / "scripts" / "testing" / "check_doc_links.py"


def _load_checker() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_doc_links_b11", CHECKER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def checker() -> ModuleType:
    return _load_checker()


def test_extract_links_skips_code_blocks(checker: ModuleType) -> None:
    text = (
        "[正常](docs/README.md)\n"
        "```\n"
        "[围栏内](missing.md)\n"
        "```\n"
        "行内 `[代码](missing.md)` 不算链接\n"
        "![图片](assets/logo.png)"
    )

    assert checker.extract_links(text) == [(1, "docs/README.md"), (6, "assets/logo.png")]


def test_external_and_anchor_links_are_ignored(checker: ModuleType) -> None:
    for target in (
        "https://example.com/a",
        "http://example.com",
        "mailto:dev@example.com",
        "#section",
        "//cdn.example.com/x",
        "/absolute/path.md",
        "C:\\docs\\file.md",
    ):
        assert checker._is_external(target), target
    assert not checker._is_external("docs/README.md")


def test_broken_relative_link_reports_line(checker: ModuleType, tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "README.md").write_text("# ok\n", encoding="utf-8")
    page = tmp_path / "docs" / "page.md"
    page.write_text("[有效](../docs/README.md)\n\n[断链](./missing.md)\n", encoding="utf-8")

    report = checker.LinkReport(root=str(tmp_path))
    checker.check_file(page, tmp_path, report)

    assert report.scanned_files == 1
    assert report.links_checked == 2
    assert [(item.file, item.line, item.target) for item in report.broken] == [
        ("docs/page.md", 3, "./missing.md")
    ]
    assert not report.ok


def test_link_case_must_match_exactly(checker: ModuleType, tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "README.md").write_text("# ok\n", encoding="utf-8")
    page = tmp_path / "page.md"
    page.write_text("[大小写不符](DOCS/README.md)\n", encoding="utf-8")

    report = checker.LinkReport(root=str(tmp_path))
    checker.check_file(page, tmp_path, report)

    assert [item.target for item in report.broken] == ["DOCS/README.md"]


def test_valid_links_pass_and_anchor_is_stripped(checker: ModuleType, tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "README.md").write_text("# ok\n", encoding="utf-8")
    page = tmp_path / "page.md"
    page.write_text("[带锚点](docs/README.md#intro)\n", encoding="utf-8")

    report = checker.LinkReport(root=str(tmp_path))
    checker.check_file(page, tmp_path, report)

    assert report.ok
    assert report.links_checked == 1


def test_report_records_status_and_commit(checker: ModuleType, tmp_path: Path) -> None:
    report = checker.LinkReport(root=str(tmp_path), commit="deadbeef", scanned_files=2)
    target = tmp_path / "artifacts" / "doc-links.json"

    checker.write_report(report, target)

    payload = target.read_text(encoding="utf-8")
    assert '"status": "PASS"' in payload
    assert '"commit": "deadbeef"' in payload
