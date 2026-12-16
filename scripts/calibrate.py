#!/usr/bin/env python3
"""Write a calibration note after a Markdown conversion.

The note lists originals that were not downloaded, broken or misaligned
structure, and duplicate files. It does not rewrite the Markdown body.

Usage:
  calibrate.py out.md
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from dataclasses import dataclass
from pathlib import Path

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff"}
SHARE_URL_RE = re.compile(
    r"https?://(?:[\w.-]+\.)?(?:kdocs\.cn|wps\.cn)/(?:view/media/l|wiki/l|view/l|l)/[A-Za-z0-9]+",
    re.IGNORECASE,
)
LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)\)")
SOURCE_ID_RE = re.compile(
    r"https?://[^\s>]+/(?:view/media/l|wiki/l|view/l|l)/([A-Za-z0-9]+)",
    re.IGNORECASE,
)
PAGE_FOOT_RE = re.compile(r"^第\s*(?:PAGE\s*)?页(?:\s*/\s*共\s*页)?$|^第\s*PAGE\s*页$")

# Modes that are a readable fallback, not the original Office file.
PREVIEW_MODES = {
    "word-model": (
        "文档模型还原，不是 docx 原件",
        "需要 docx 时，从 WPS 界面导出后再转换。",
    ),
    "word-preview": (
        "文字预览截图，不是 docx 原件",
        "以截图为准。需要 docx 时，从 WPS 界面导出后再转换。",
    ),
    "et-preview": (
        "表格预览截图，不是 xlsx 原件",
        "以截图为准，识别文字只供检索。需要 xlsx 时，从 WPS 界面导出后再转换。",
    ),
    "wpp-preview": (
        "演示逐页截图，不是 pptx 原件",
        "以截图为准。需要 pptx 时，从 WPS 界面导出后再转换。",
    ),
    "pdf-preview": (
        "PDF 预览截图，不是原件",
        "以截图为准，识别文字只供检索。",
    ),
    "board-preview": ("白板截图，不是原件", "以截图为准。"),
    "diagram-preview": ("画布截图，不是原件", "以截图为准。"),
    "dbt-preview": ("多维表截图，不是原件", "以截图为准。"),
    "media": (
        "媒体预览，不是原始上传文件",
        "这是播放流转出来的预览。需要原文件时，从 WPS 界面导出。",
    ),
}

TEXT_PREVIEW = (
    ("按文档样式还原", PREVIEW_MODES["word-model"]),
    ("演示文稿", PREVIEW_MODES["wpp-preview"]),
    ("表格分享", PREVIEW_MODES["et-preview"]),
    (
        "网页预览",
        (
            "预览截图，不是原件",
            "以截图为准，识别文字只供检索。需要原件时，从 WPS 界面导出后再转换。",
        ),
    ),
)


@dataclass(frozen=True)
class Finding:
    section: str
    path: str
    what: str
    action: str


def classify_block(text: str) -> str:
    """Classify a failed share: closed, permission, session, or other."""
    raw = text or ""
    low = raw.lower()
    if "linkclosed" in low or "share link is closed" in low or "链接已关闭" in raw:
        return "closed"
    if (
        "permissiondenied" in low
        or "权限不足" in raw
        or "没有该文件的下载权限" in raw
        or "errforbiddownload" in low
    ):
        return "permission"
    if "not a login failure" in low or "did not return the file" in low:
        return "other"
    if "expired" in low or "usernotlogin" in low or "invalidsid" in low or "wps_login" in low:
        return "session"
    return "other"


def _cells(line: str) -> list[str] | None:
    text = line.strip()
    if not text.startswith("|"):
        return None
    if text.endswith("|"):
        text = text[:-1]
    return [part.strip() for part in text[1:].split("|")]


def _is_separator(cells: list[str]) -> bool:
    if not cells or not any("-" in cell for cell in cells):
        return False
    for cell in cells:
        if cell and not re.fullmatch(r":?-{3,}:?", cell.replace(" ", "")):
            return False
    return True


def _rel(path: Path, root_md: Path) -> str:
    try:
        return path.resolve().relative_to(root_md.parent.resolve()).as_posix()
    except ValueError:
        return path.name


def markdown_files(root_md: Path) -> list[Path]:
    files = [root_md]
    nested = root_md.parent / f"{root_md.stem}_nested"
    if nested.is_dir():
        files.extend(
            path
            for path in sorted(nested.rglob("*.md"))
            if path.is_file() and not path.name.endswith("_校准.md")
        )
    return files


def _short_error(value: object) -> str:
    if isinstance(value, dict):
        result = value.get("result") or ""
        msg = value.get("msg") or value.get("message") or ""
        text = " ".join(str(part) for part in (result, msg) if part)
    else:
        text = str(value or "")
    text = " ".join(text.split())
    return text[:160]


def _result_path(node: dict, root_md: Path) -> str:
    output = node.get("output")
    if output:
        return _rel(Path(str(output)), root_md)
    name = node.get("name") or node.get("href") or node.get("share_id") or "子文件"
    return str(name)


def collect_findings(root_md: Path, result: dict | None = None) -> list[Finding]:
    """Structural findings for this conversion. Does not read outside the output tree."""
    found: dict[tuple[str, str, str], Finding] = {}

    def add(section: str, path: str, what: str, action: str) -> None:
        item = Finding(section, path, what, action)
        key = (section, path, what)
        prev = found.get(key)
        if prev is None or ("下载结果" in action and "下载结果" not in prev.action):
            found[key] = item

    for path in markdown_files(root_md):
        _scan_markdown(path, root_md, add)
        _scan_assets(path, root_md, add)
    _scan_share_ids(root_md, add)
    if isinstance(result, dict):
        _scan_result(result, root_md, add)
    return list(found.values())


def _scan_markdown(path: Path, root_md: Path, add) -> None:
    label = _rel(path, root_md)
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        add("action", label, f"读不到文件：{exc}", "确认文件还在，然后重新转换。")
        return
    _scan_preview_header(lines, label, add)
    in_fence = False
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            index += 1
            continue
        if not in_fence:
            _scan_footer(line, index + 1, label, add)
            _scan_links(line, path, root_md, label, add)
            header = _cells(line)
            nxt = _cells(lines[index + 1]) if index + 1 < len(lines) else None
            if header is not None and nxt is not None and _is_separator(nxt):
                index = _scan_table(lines, index, header, label, add)
                continue
        index += 1


def _scan_preview_header(lines: list[str], label: str, add) -> None:
    head = "\n".join(lines[:12])
    for marker, (what, action) in TEXT_PREVIEW:
        if marker in head:
            add("readable", label, what, action)
            return


def _scan_footer(line: str, line_no: int, label: str, add) -> None:
    text = line.strip()
    if text.startswith("÷") or PAGE_FOOT_RE.match(text):
        add(
            "action",
            label,
            f"第 {line_no} 行是页脚残留（{text[:40]}）",
            "阅读时可以忽略。这不是正文。",
        )


def _scan_links(line: str, path: Path, root_md: Path, label: str, add) -> None:
    if line.lstrip().startswith(">"):
        return
    for match in SHARE_URL_RE.finditer(line):
        add(
            "action",
            label,
            f"分享链接还没有转成本地文件：{match.group(0)}",
            "需要这篇时再单独转换；如果本地已经有同一篇，把链接改到那份稿。",
        )
    for match in LINK_RE.finditer(line):
        target = match.group(1)
        if target.startswith(("#", "http://", "https://", "mailto:")):
            continue
        dest = (path.parent / target).resolve()
        if not dest.exists():
            add(
                "action",
                label,
                f"本地链接打不开：{target}",
                "目标不在这次输出里。核对相对路径，或重新转换。",
            )


def _scan_table(lines: list[str], start: int, header: list[str], label: str, add) -> int:
    width = len(header)
    bad: list[tuple[int, int]] = []
    dirty: list[int] = []
    index = start + 2
    while index < len(lines):
        if lines[index].lstrip().startswith("```"):
            break
        cells = _cells(lines[index])
        if cells is None:
            break
        if len(cells) != width:
            bad.append((index + 1, len(cells)))
        for cell in cells:
            if cell == "NaN" or cell.lower() == "nan" or cell.startswith("Unnamed"):
                dirty.append(index + 1)
                break
        index += 1
    if bad:
        line_no, count = bad[0]
        extra = f"，另有 {len(bad) - 1} 行" if len(bad) > 1 else ""
        add(
            "action",
            label,
            f"第 {line_no} 行有 {count} 列，表头是 {width} 列{extra}",
            "合并单元格被拆开了。对照原件，不要按这张表的列直接引用。",
        )
    if dirty:
        add(
            "action",
            label,
            f"第 {dirty[0]} 行有 NaN 或 Unnamed，空单元格被写成了字面量",
            "对照原件里的空格。完整表格以原件为准。",
        )
    return index


def _scan_assets(path: Path, root_md: Path, add) -> None:
    assets = path.parent / f"{path.stem}_assets"
    if not assets.is_dir():
        return
    hashes: dict[str, list[str]] = {}
    for image in sorted(assets.iterdir()):
        if not image.is_file() or image.suffix.lower() not in IMAGE_EXTS:
            continue
        try:
            digest = hashlib.sha256(image.read_bytes()).hexdigest()
        except OSError:
            continue
        hashes.setdefault(digest, []).append(image.name)
    label = _rel(assets, root_md)
    for names in hashes.values():
        if len(names) < 2:
            continue
        add(
            "duplicate",
            label,
            f"这些图片字节相同：{', '.join(names)}",
            "正文里留引用到的那一张即可。",
        )


def _scan_share_ids(root_md: Path, add) -> None:
    owners: dict[str, list[str]] = {}
    for path in markdown_files(root_md):
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        label = _rel(path, root_md)
        for line in lines:
            if not line.lstrip().startswith(">"):
                continue
            for match in SOURCE_ID_RE.finditer(line):
                owners.setdefault(match.group(1), []).append(label)
                break
    for share_id, labels in owners.items():
        unique = list(dict.fromkeys(labels))
        if len(unique) < 2:
            continue
        add(
            "duplicate",
            "、".join(unique),
            f"同一分享 {share_id} 写成了多份",
            "保留一份，把其他链接改到它。",
        )


def _scan_result(result: dict, root_md: Path, add) -> None:
    _add_preview(result, root_md, add)
    for item in result.get("nested") or []:
        if not isinstance(item, dict):
            continue
        if item.get("ok") is False:
            _add_nested_failure(item, root_md, add)
        else:
            _add_preview(item, root_md, add)


def _add_preview(node: dict, root_md: Path, add) -> None:
    mode = str(node.get("mode") or "")
    error = node.get("download_error")
    if mode not in PREVIEW_MODES and not error:
        return
    if mode in PREVIEW_MODES:
        what, action = PREVIEW_MODES[mode]
    else:
        what, action = "原件没有下载下来", "从产品界面导出原件后再转换。"
    if error:
        action = f"{action} 下载结果：{_short_error(error)}。"
    add("readable", _result_path(node, root_md), what, action)


def _add_nested_failure(item: dict, root_md: Path, add) -> None:
    if item.get("skipped") == "already visited" and not item.get("error"):
        return
    text = str(item.get("error") or item.get("skipped") or "")
    kind = classify_block(text)
    path = _result_path(item, root_md)
    if kind == "closed":
        add(
            "action",
            path,
            "分享链接已关闭，文件没有下来",
            "请分享者重新打开链接。再用当前账号登录也打不开。",
        )
    elif kind == "permission":
        add(
            "action",
            path,
            "当前账号权限不足，文件没有下来",
            "换有权限的账号，或从界面导出。再用同一个账号登录不会多出权限。",
        )
    elif kind == "session":
        add(
            "action",
            path,
            "登录状态失效，文件没有下来",
            "重新运行转换，并在弹出的窗口里完成登录。",
        )
    else:
        detail = text[:120] or "分享信息没有返回"
        add(
            "action",
            path,
            f"子文件没有转成：{detail}",
            "过一会再试。这不是登录失效。",
        )


def render_report(findings: list[Finding]) -> str:
    if not findings:
        return "# 校准说明\n\n未发现需要处理的问题。正文没有改写。\n"
    titles = (
        ("action", "需要处理"),
        ("readable", "可以读，但不是原件"),
        ("duplicate", "重复"),
    )
    lines = ["# 校准说明", "", "转换已完成。下面是结构检查，没有改写正文。", ""]
    for key, title in titles:
        group = [item for item in findings if item.section == key]
        if not group:
            continue
        lines.append(f"## {title}")
        lines.append("")
        for item in group:
            lines.append(f"- **{item.path}**")
            lines.append(f"  - 现象：{item.what}")
            lines.append(f"  - 可以怎么做：{item.action}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def note_path(markdown: Path) -> Path:
    return markdown.with_name(f"{markdown.stem}_校准.md")


def write_calibration(markdown: Path, result: dict | None = None) -> tuple[Path, int]:
    """Write `{stem}_校准.md` beside markdown. Returns the note path and issue count."""
    markdown = markdown.expanduser().resolve()
    findings = collect_findings(markdown, result)
    dest = note_path(markdown)
    dest.write_text(render_report(findings), encoding="utf-8")
    return dest, len(findings)


def emit_calibration(markdown: Path, result: dict | None = None) -> None:
    dest, count = write_calibration(markdown, result)
    print(f"calibrate: issues={count} note={dest}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Write a calibration note for a converted Markdown file."
    )
    parser.add_argument("markdown", type=Path, help="Converted .md file")
    args = parser.parse_args(argv)
    path = args.markdown.expanduser().resolve()
    if not path.is_file():
        print(f"ERROR: not a file: {path}", file=sys.stderr)
        return 1
    emit_calibration(path, None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
