"""Calibration note: broken links, bad tables, duplicates, download classes."""

from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import calibrate  # noqa: E402


def test_clean_markdown_has_no_issues(tmp_path: Path):
    md = tmp_path / "note.md"
    md.write_text("# 标题\n\n一段正文。\n", encoding="utf-8")
    note, count = calibrate.write_calibration(md, None)
    text = note.read_text(encoding="utf-8")
    assert count == 0
    assert "未发现需要处理的问题" in text
    assert note.name == "note_校准.md"


def test_broken_image_and_leftover_share(tmp_path: Path):
    md = tmp_path / "body.md"
    md.write_text(
        "> 来源: https://365.kdocs.cn/l/keepSource01\n\n"
        "![图](missing.png)\n\n"
        "[子文件](https://www.kdocs.cn/l/stillRemote1)\n",
        encoding="utf-8",
    )
    findings = calibrate.collect_findings(md, None)
    text = calibrate.render_report(findings)
    assert "本地链接打不开：missing.png" in text
    assert "stillRemote1" in text
    assert "keepSource01" not in text


def test_table_column_mismatch_and_nan(tmp_path: Path):
    md = tmp_path / "sheet.md"
    md.write_text(
        "| 甲 | 乙 |\n| --- | --- |\n| 1 | 2 | 3 |\n| NaN | Unnamed: 1 |\n\n"
        "÷页脚\n\n第 PAGE 页\n",
        encoding="utf-8",
    )
    text = calibrate.render_report(calibrate.collect_findings(md, None))
    assert "表头是 2 列" in text
    assert "NaN 或 Unnamed" in text
    assert "页脚残留" in text


def test_duplicate_image_bytes(tmp_path: Path):
    md = tmp_path / "pics.md"
    assets = tmp_path / "pics_assets"
    assets.mkdir()
    blob = b"same-bytes"
    (assets / "fig_001.png").write_bytes(blob)
    (assets / "pic_001.png").write_bytes(blob)
    md.write_text("![图](pics_assets/fig_001.png)\n", encoding="utf-8")
    text = calibrate.render_report(calibrate.collect_findings(md, None))
    assert "字节相同" in text
    assert "fig_001.png" in text and "pic_001.png" in text


def test_same_share_in_two_files(tmp_path: Path):
    md = tmp_path / "parent.md"
    nested = tmp_path / "parent_nested"
    nested.mkdir()
    md.write_text("> 来源: https://365.kdocs.cn/l/sameShare1\n", encoding="utf-8")
    (nested / "copy.md").write_text(
        "> 来源: https://www.kdocs.cn/l/sameShare1\n", encoding="utf-8"
    )
    text = calibrate.render_report(calibrate.collect_findings(md, None))
    assert "同一分享 sameShare1" in text


def test_download_error_and_nested_classes(tmp_path: Path):
    md = tmp_path / "risk.md"
    md.write_text("# 风险评估\n", encoding="utf-8")
    result = {
        "output": str(md),
        "mode": "word-model",
        "download_error": {"result": "ErrForbidDownloadLinkFile", "msg": "你没有该文件的下载权限"},
        "nested": [
            {
                "ok": False,
                "name": "closed.pptx",
                "error": "Share link is closed. This URL no longer opens the file.",
            },
            {
                "ok": False,
                "name": "denied.docx",
                "error": "Current account cannot open this share (permissionDenied).",
            },
            {
                "ok": False,
                "name": "login.otl",
                "error": "Failed to load share meta. Session may be expired — re-run wps_login.py.",
            },
            {"ok": False, "name": "busy.xlsx", "skipped": "already visited"},
        ],
    }
    text = calibrate.render_report(calibrate.collect_findings(md, result))
    assert "可以读，但不是原件" in text
    assert "文档模型还原" in text
    assert "ErrForbidDownloadLinkFile" in text
    assert "分享链接已关闭" in text
    assert "权限不足" in text
    assert "登录状态失效" in text
    assert "busy.xlsx" not in text
    assert "再用同一个账号登录不会多出权限" in text


def test_preview_header_matches_kind(tmp_path: Path):
    md = tmp_path / "deck.md"
    md.write_text(
        "> 类型: WPS 演示文稿分享（网页预览分页截图；分享禁止原文件下载）\n",
        encoding="utf-8",
    )
    text = calibrate.render_report(calibrate.collect_findings(md, None))
    assert "不是 pptx 原件" in text
    assert "xlsx" not in text


def test_classify_block():
    assert calibrate.classify_block("Share link is closed.") == "closed"
    assert calibrate.classify_block("permissionDenied") == "permission"
    assert calibrate.classify_block("Session may be expired") == "session"
    assert calibrate.classify_block("This is not a login failure") == "other"
