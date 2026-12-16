#!/usr/bin/env python3
"""Convert a WPS/kdocs share link to Markdown (docx/xlsx/pptx/pdf or .otl).

Usage:
  wps_to_md.py <share_url> [-o OUTPUT.md]
  wps_to_md.py <share_url> -o out.md --recursive   # OTL nested cards, depth 1

Uses Playwright storage from wps_login.py:
  ~/.config/doc2md/wps_storage_state.json

Flow:
  1. Open share URL with saved session (wiki/l/ ids resolved to the file share)
  2. Resolve file meta via drive links API
  3. Try binary download (Office files)
  4. If blocked PDF: screenshot web-viewer `.pdf-page` tiles + OCR → Markdown
  5. If blocked presentation (`.pptx` / office_type=p): screenshot each slide
  6. If blocked Word / writer (`.docx` / office_type=w): restore styles from the
     in-page document model (headings / tables / lists). Screenshot pages only
     if the model is missing.
  7. If blocked / `.otl` intelligent doc: capture open/otl JSON + CDN / shapes raw images.
     Inline `video` nodes are saved as `video_NNN.mp4` (original when the play API
     returns mp4; HLS playlists are remuxed with ffmpeg) → Markdown
  8. If `.dbt` / office_type=d (download notAllowType): screenshot each web-viewer sheet
  9. If blocked spreadsheet (`.xlsx` / `.ksheet` / office_type=s|k): screenshot each ET sheet tab
  10. If `.pof` / `.pom` / `.pos` (WPS 思维导图 / 流程图, ProcessOn iframe): screenshot each canvas
  11. If `.kw` / office_type=b (WPS 白板): screenshot the web canvas (must run before PPT; shares `.slide-uil-view`)
  12. Otherwise run convert.py on the downloaded Office file (`.ksheet` is xlsx-compatible)
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import html as html_lib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import urlparse

import session as sess

CFG = Path.home() / ".config" / "doc2md"
DEFAULT_STATE = CFG / "wps_storage_state.json"
SCRIPTS = Path(__file__).resolve().parent
# Match share id on urlparse().path only. Do not search the full URL string.
SHARE_PATH_RE = re.compile(
    r"^/(?:wiki/l|l|view/l|view/media/l)/([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)
# Legacy name: tests and callers should use parse_wps_url / extract_share_id.
SHARE_ID_RE = SHARE_PATH_RE
SAFE_NAME_RE = re.compile(r"[^\w.\u4e00-\u9fff\-]+")
MEDIA_EXTS = {
    ".mp4",
    ".mov",
    ".mkv",
    ".webm",
    ".avi",
    ".m4v",
    ".wmv",
    ".flv",
    ".mpeg",
    ".mpg",
}
PDF_PAGE_SEL = ".pdf-page"
PDF_PAGE_INPUT_SEL = "input.kd-input-inner-align-center"
PDF_PAGE_LABEL_RE = re.compile(r"(\d+)\s*/\s*(\d+)")
MAX_PDF_PREVIEW_PAGES = 200
WORD_EXTS = {".doc", ".docx", ".docm", ".dot", ".dotx", ".wps", ".wpt"}
WORD_PAGE_SEL = ".canvas-unit:not(.doc-pending-canvas-unit)"
MAX_WORD_PREVIEW_PAGES = 200
WPP_SLIDE_SEL = ".slide-uil-view"
PPT_EXTS = {".ppt", ".pptx", ".pptm", ".pps", ".ppsx"}
MAX_WPP_PREVIEW_PAGES = 200
DB_SHEET_ITEM_SEL = ".sheet-panel-items .sheet-panel-item, .ks-component-panel-item.view-item"
DB_VIEW_SEL = (
    ".workbench-main-content, .workbench-view-content, "
    ".div_et_grid, .grid-view, .db-grid-view-wrapper, .workbench-content.main"
)
MAX_DBSHEET_SHEETS = 40
KSHEET_EXTS = {".ksheet"}
XLSX_EXTS = {".xlsx", ".xls", ".xlsm", ".xlsb", ".et", ".ett"}
ET_GRID_SEL = ".et-grid-view-wrap"
ET_SHEET_ITEM_SEL = ".et-status-sheet-item"
ET_SHEET_NAME_SEL = ".sheet-name"
MAX_SPREADSHEET_SHEETS = 40
DBSHEET_EXTS = {".dbt", ".dbsheet"}
DIAGRAM_EXTS = {".pof", ".pom", ".pos"}
PO_IFRAME_SEL = "#dotviewIframe"
PO_CANVAS_TAB_SEL = ".page_tab_item"
PO_MIND_SEL = "#mind_con, .mind-container"
PO_FLOW_SEL = (
    "#view_container, #designer_viewport, #designer_canvas, #designer, #viewport"
)
MAX_DIAGRAM_CANVASES = 20
BOARD_EXTS = {".kw"}
BOARD_VIEW_SEL = ".kw_container, #whiteboard_svg, #workspace.showGrid"


class WpsError(Exception):
    pass


def is_wps_hostname(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return (
        host == "kdocs.cn"
        or host.endswith(".kdocs.cn")
        or host == "wps.cn"
        or host.endswith(".wps.cn")
    )


def check_wps_host(url: str) -> str:
    """Require HTTPS and a real kdocs/wps hostname. Share path optional (login home)."""
    raw = (url or "").strip()
    if not raw:
        raise WpsError("empty WPS URL")
    if raw.lower().startswith("http://"):
        raise WpsError(f"WPS URL must be HTTPS: {url}")
    if not raw.lower().startswith("https://"):
        scheme = raw.split("://", 1)[0].lower() if "://" in raw else ""
        if scheme:
            raise WpsError(f"WPS URL must be HTTPS: {url}")
        raw = "https://" + raw
    try:
        parsed = urlparse(raw)
    except ValueError as e:
        raise WpsError(f"Invalid WPS URL: {url}") from e
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not is_wps_hostname(host):
        raise WpsError(f"Not a WPS/kdocs HTTPS host: {url}")
    if parsed.port not in (None, 443):
        raise WpsError(f"Unexpected port on WPS URL: {url}")
    return raw


def parse_wps_url(url: str) -> dict[str, str]:
    """Parse a WPS share URL → {sid, host, path, url}. Rejects HTTP and lookalike hosts."""
    checked = check_wps_host(url)
    try:
        parsed = urlparse(checked)
    except ValueError as e:
        raise WpsError(f"Invalid WPS URL: {url}") from e
    path = parsed.path or ""
    m = SHARE_PATH_RE.match(path)
    if not m:
        raise WpsError(f"Cannot parse share id from URL: {url}")
    return {
        "sid": m.group(1),
        "host": (parsed.hostname or "").lower(),
        "path": path,
        "url": checked,
    }


def extract_share_id(url: str) -> str:
    return parse_wps_url(url)["sid"]


def share_id_candidates(url: str) -> list[str]:
    """WPS 知识库 wiki/l/0l<id> often needs the inner share id without the 0l prefix."""
    info = parse_wps_url(url)
    sid = info["sid"]
    out = [sid]
    if re.search(r"/(?:wiki/l)/", info["path"], re.I) and sid.startswith("0l") and len(sid) > 10:
        out.append(sid[2:])
    return list(dict.fromkeys(out))


def viewer_share_url(sid: str) -> str:
    return f"https://365.kdocs.cn/l/{sid}"


def is_presentation_share(fname: str = "", office_type: str = "") -> bool:
    if Path(fname or "").suffix.lower() in PPT_EXTS:
        return True
    return str(office_type or "").lower() in {"p", "wpp", "presentation"}


def is_ksheet_share(fname: str = "", office_type: str = "") -> bool:
    if Path(fname or "").suffix.lower() in KSHEET_EXTS:
        return True
    return str(office_type or "").lower() in {"k", "ksheet"}


def is_spreadsheet_share(fname: str = "", office_type: str = "") -> bool:
    """WPS ET / Excel / ksheet. Download path when allowed; web-viewer fallback when denied."""
    if is_ksheet_share(fname, office_type=office_type):
        return True
    if Path(fname or "").suffix.lower() in XLSX_EXTS:
        return True
    return str(office_type or "").lower() in {"s", "et", "excel", "spreadsheet"}


def is_dbsheet_share(fname: str = "", office_type: str = "") -> bool:
    if Path(fname or "").suffix.lower() in DBSHEET_EXTS:
        return True
    return str(office_type or "").lower() in {"d", "db", "dbt", "dbsheet"}


def is_wps_diagram_share(fname: str = "", office_type: str = "") -> bool:
    """WPS 思维导图 (.pof) / 流程图 (.pom); .pos is the common export suffix.

    Not 画板/白板. Viewer is ProcessOn in `#dotviewIframe`.
    """
    if Path(fname or "").suffix.lower() in DIAGRAM_EXTS:
        return True
    return str(office_type or "").lower() in {
        "po",
        "pof",
        "pom",
        "pos",
        "processon",
        "mind",
        "mindmap",
        "flow",
        "flowchart",
    }


def diagram_kind_from_name(fname: str = "") -> str:
    ext = Path(fname or "").suffix.lower()
    if ext == ".pof":
        return "mindmap"
    if ext == ".pom":
        return "flowchart"
    return "diagram"


def is_wps_board_share(fname: str = "", office_type: str = "", ftype: str = "") -> bool:
    """WPS 白板 / 画板 (`.kw`, office_type=b). Native weboffice, not ProcessOn."""
    if Path(fname or "").suffix.lower() in BOARD_EXTS:
        return True
    for v in (office_type, ftype):
        if str(v or "").lower() in {"b", "kw", "board", "whiteboard"}:
            return True
    return False


def is_media_filename(fname: str) -> bool:
    return Path(fname or "").suffix.lower() in MEDIA_EXTS


def is_pdf_share(fname: str = "", office_type: str = "", ftype: str = "") -> bool:
    """True when share meta / viewer looks like a PDF (not an OTL / Office binary)."""
    if Path(fname or "").suffix.lower() == ".pdf":
        return True
    ot = str(office_type or "").lower()
    ft = str(ftype or "").lower()
    if ot in {"f", "pdf"} or ft in {"f", "pdf"}:
        return True
    return False


def is_word_share(fname: str = "", office_type: str = "") -> bool:
    """WPS Writer / Word. Download path when allowed; web-viewer pages when denied."""
    if Path(fname or "").suffix.lower() in WORD_EXTS:
        return True
    return str(office_type or "").lower() in {"w", "writer", "word"}


def parse_pdf_page_label(text: str) -> tuple[int | None, int | None]:
    """Parse a viewer label like '3/24' or '3 / 24' into (current, total)."""
    if not text:
        return None, None
    compact = re.sub(r"\s+", "", str(text))
    m = PDF_PAGE_LABEL_RE.search(compact)
    if not m:
        return None, None
    cur, total = int(m.group(1)), int(m.group(2))
    if cur < 1 or total < 1 or total > MAX_PDF_PREVIEW_PAGES:
        return None, None
    return cur, total


def format_bytes(n: int | float | None) -> str:
    if n is None:
        return "unknown"
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "unknown"
    units = ["B", "KB", "MB", "GB", "TB"]
    i = 0
    while n >= 1024 and i < len(units) - 1:
        n /= 1024
        i += 1
    if i == 0:
        return f"{int(n)} {units[i]}"
    return f"{n:.1f} {units[i]}"


def find_ffmpeg() -> str | None:
    """Return ffmpeg binary path if available on PATH / Homebrew."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    for candidate in (
        "/opt/homebrew/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
    ):
        if Path(candidate).is_file():
            return candidate
    return None


def cookie_header_from_playwright(cookies: list[dict]) -> str:
    """Build a Cookie header from Playwright cookie dicts (WPS-related domains)."""
    parts: list[str] = []
    seen: set[str] = set()
    for c in cookies:
        domain = c.get("domain") or ""
        if not any(x in domain for x in ("wps.cn", "kdocs.cn", "wpscdn.cn", "ksyuncs.com")):
            continue
        name = c.get("name") or ""
        if not name or name in seen:
            continue
        seen.add(name)
        parts.append(f"{name}={c.get('value') or ''}")
    return "; ".join(parts)


def remux_hls_with_ffmpeg(
    stream_url: str,
    output_mp4: Path,
    *,
    cookie_header: str,
    referer: str,
    ffmpeg_bin: str | None = None,
    timeout_sec: int = 600,
) -> dict:
    """Remux HLS preview stream to MP4 via ffmpeg (-c copy). Returns stats dict.

    Prefer a cookie-free run (pre-signed CDN). Only if that fails, pass headers
    from a 0600 temp file and delete it afterwards.
    """
    ffmpeg_bin = ffmpeg_bin or find_ffmpeg()
    if not ffmpeg_bin:
        return {"ok": False, "error": "ffmpeg not found"}
    output_mp4.parent.mkdir(parents=True, exist_ok=True)

    def _run(headers: str | None) -> dict:
        if output_mp4.is_file():
            try:
                output_mp4.unlink()
            except OSError:
                pass
        cmd = [ffmpeg_bin, "-y"]
        if headers:
            cmd.extend(["-headers", headers])
        cmd.extend(
            [
                "-i",
                stream_url,
                "-c",
                "copy",
                "-bsf:a",
                "aac_adtstoasc",
                str(output_mp4),
            ]
        )
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"ffmpeg timeout after {timeout_sec}s"}
        except Exception as e:
            return {"ok": False, "error": str(e)[:300]}
        if proc.returncode != 0 or not output_mp4.is_file() or output_mp4.stat().st_size < 1000:
            err = (proc.stderr or proc.stdout or "")[-800:]
            return {"ok": False, "error": err or f"ffmpeg exit {proc.returncode}"}
        return {
            "ok": True,
            "path": str(output_mp4),
            "bytes": output_mp4.stat().st_size,
            "ffmpeg": ffmpeg_bin,
        }

    first = _run(None)
    if first.get("ok") or not cookie_header:
        return first

    header_path: str | None = None
    try:
        fd, header_path = tempfile.mkstemp(prefix="doc2md_ffhdr_", suffix=".txt")
        payload = (
            f"Cookie: {cookie_header}\r\n"
            f"Referer: {referer}\r\n"
            "User-Agent: Mozilla/5.0\r\n"
        )
        os.write(fd, payload.encode("utf-8"))
        os.close(fd)
        os.chmod(header_path, 0o600)
        headers = Path(header_path).read_text(encoding="utf-8")
        return _run(headers)
    finally:
        if header_path:
            try:
                os.unlink(header_path)
            except OSError:
                pass


def build_media_markdown(
    *,
    title: str,
    source_url: str,
    fname: str,
    fsize: int | None,
    cover_rel: str | None,
    stream_path: str | None,
    download_blocked: bool,
    permission: str | None = None,
    preview_rel: str | None = None,
    preview_bytes: int | None = None,
) -> str:
    """Markdown card for a WPS media (video/audio) share — no Office body."""
    lines = [
        f"> 来源: {source_url}",
        "> 类型: WPS 媒体文件 (video/audio)",
    ]
    if permission:
        lines.append(f"> 权限: {permission}")
    lines.append("")
    lines.append(f"# {title}")
    lines.append("")
    lines.append(f"- 文件名: `{fname}`")
    lines.append(f"- 原始大小: {format_bytes(fsize)}")
    lines.append(f"- 在线打开: [{source_url}]({source_url})")
    lines.append("")
    if cover_rel:
        lines.append(f"![封面]({cover_rel})")
        lines.append("")
    lines.append("## 视频")
    lines.append("")
    if preview_rel:
        lines.append("本地预览版（分享页 HLS 转码流，ffmpeg 合成，非原始上传文件）:")
        lines.append("")
        lines.append(f"[{Path(preview_rel).name}]({preview_rel})")
        lines.append("")
        lines.append(
            f'<video src="{html_lib.escape(preview_rel, quote=True)}" controls preload="metadata" width="100%"></video>'
        )
        lines.append("")
        if preview_bytes is not None:
            lines.append(f"- 本地预览文件大小: {format_bytes(preview_bytes)}")
            lines.append("")
    lines.append(f"在线预览（分享页）: [{title}]({source_url})")
    lines.append("")
    if stream_path and not preview_rel:
        lines.append(f"预览流 (HLS): `{stream_path}`")
        lines.append("")
        lines.append(
            "说明: 分享页提供转码预览流（m3u8）。安装 ffmpeg 后再次运行可尝试合成本地 `preview.mp4`。"
        )
        lines.append("")
    elif preview_rel:
        lines.append("说明: 本地文件来自分享页转码预览流，不是原始上传文件。")
        lines.append("")
    if download_blocked:
        lines.append(
            "<!-- download: original file download denied for this share "
            "(preview stream / cover may still be available) -->"
        )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def build_pdf_preview_markdown(
    *,
    title: str,
    source_url: str,
    pages: list[tuple[str, str]],
    kind: str = "pdf",
    headings: list[str] | None = None,
) -> str:
    """Markdown for a WPS PDF / presentation share captured from the web viewer."""
    if kind == "presentation":
        type_line = "> 类型: WPS 演示文稿分享（网页预览分页截图；分享禁止原文件下载）"
    elif kind == "dbsheet":
        type_line = "> 类型: WPS 多维表分享（网页预览分页截图；按左侧视图截图，原文件类型不允许下载）"
    elif kind == "spreadsheet":
        type_line = "> 类型: WPS 表格分享（网页预览分页截图；分享禁止原文件下载）"
    elif kind == "mindmap":
        type_line = "> 类型: WPS 思维导图分享（网页预览分页截图；按画布截图）"
    elif kind == "flowchart":
        type_line = "> 类型: WPS 流程图分享（网页预览分页截图；按画布截图）"
    elif kind == "diagram":
        type_line = "> 类型: WPS 流程图/思维导图分享（网页预览分页截图；按画布截图）"
    elif kind == "whiteboard":
        type_line = "> 类型: WPS 白板分享（网页预览分页截图；可见画布）"
    elif kind == "word":
        type_line = "> 类型: WPS 文字分享（网页预览分页截图 + OCR；分享禁止原文件下载）"
    else:
        type_line = "> 类型: WPS PDF 分享（网页预览分页截图 + OCR）"
    lines = [
        f"> 来源: {source_url}",
        type_line,
        "",
        f"# {title}",
        "",
    ]
    for i, (rel, ocr) in enumerate(pages, 1):
        if kind == "dbsheet":
            heading = ""
            if headings and i - 1 < len(headings):
                heading = str(headings[i - 1] or "").strip()
            lines.append(f"## {heading or f'视图 {i}'}")
        elif kind == "spreadsheet":
            heading = ""
            if headings and i - 1 < len(headings):
                heading = str(headings[i - 1] or "").strip()
            lines.append(f"## {heading or f'工作表 {i}'}")
        elif kind in {"mindmap", "flowchart", "diagram", "whiteboard"}:
            heading = ""
            if headings and i - 1 < len(headings):
                heading = str(headings[i - 1] or "").strip()
            lines.append(f"## {heading or f'画布 {i}'}")
        elif kind == "presentation":
            from convert import cn_page_heading

            lines.append(f"## {cn_page_heading(i)}")
        else:
            lines.append(f"## 第 {i} 页")
        lines.append("")
        lines.append(f"![]({rel})")
        lines.append("")
        text = (ocr or "").strip()
        if text:
            lines.append(text)
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def normalize_url(url: str) -> str:
    return check_wps_host(url)


# Path.stem would turn "方案-V1.0-20260922.otl" into "方案-V1".
_STEM_EXTS = (
    ".otl.json",
    ".docx",
    ".docm",
    ".dotx",
    ".pptx",
    ".pptm",
    ".ppsx",
    ".xlsx",
    ".xlsm",
    ".ksheet",
    ".otl",
    ".doc",
    ".dot",
    ".ppt",
    ".pps",
    ".xls",
    ".dbt",
    ".pdf",
    ".wps",
    ".wpt",
    ".kw",
    ".pom",
    ".pof",
    ".pos",
    ".md",
    ".json",
)


def safe_stem(name: str) -> str:
    raw = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    lower = raw.lower()
    for ext in _STEM_EXTS:
        if lower.endswith(ext):
            raw = raw[: -len(ext)]
            break
    return SAFE_NAME_RE.sub("_", raw).strip("._") or "wps_document"


def share_title(fname: str | None, sid: str) -> str:
    """Filename stem, or the share id when the share has no filename."""
    return Path(str(fname or "")).stem or str(sid or "")


def titled_output_md(output_md: Path, fname: str | None, sid: str) -> Path:
    """If the caller used a placeholder name, adopt the share's document stem."""
    stem = safe_stem(fname or sid)
    if output_md.name in {"out.md", "output.md"} or output_md.stem == "wps_out":
        return output_md.with_name(f"{stem}.md")
    return output_md


def detect_office_ext(data: bytes) -> str:
    import io

    if sess.looks_like_pdf(data):
        return "pdf"
    if not sess.looks_like_zip(data):
        return "bin"
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = z.namelist()
    except Exception:
        return "bin"
    if any(n.startswith("word/") for n in names):
        return "docx"
    if any(n.startswith("ppt/") for n in names):
        return "pptx"
    if any(n.startswith("xl/") for n in names):
        return "xlsx"
    return "docx"


def iter_otl_pictures(raw: dict) -> list[dict]:
    """Return picture attrs in document order."""
    pics: list[dict] = []

    def walk(n: object) -> None:
        if isinstance(n, dict):
            if n.get("type") == "picture":
                attrs = n.get("attrs") if isinstance(n.get("attrs"), dict) else {}
                pics.append(attrs)
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for i in n:
                walk(i)

    walk(raw.get("content") or raw)
    return pics


def _ext_from_shape(entry: dict, body: bytes, ctype: str = "") -> str:
    ext = str(entry.get("raw_ext") or "").lower().lstrip(".")
    if ext in {"png", "jpg", "jpeg", "webp", "gif"}:
        return "jpg" if ext == "jpeg" else ext
    if "webp" in ctype:
        return "webp"
    if "jpeg" in ctype or "jpg" in ctype or sess.looks_like_jpeg(body):
        return "jpg"
    if "gif" in ctype or sess.looks_like_gif(body):
        return "gif"
    if sess.looks_like_png(body):
        return "png"
    return "png"


def merge_shapes_payload(payload: object, into: dict[str, dict]) -> int:
    """Merge `/attachment/shapes` JSON into sourceKey → shape entry. Returns new keys."""
    added = 0
    data = None
    if isinstance(payload, dict):
        data = payload.get("data") if isinstance(payload.get("data"), dict) else None
        if data is None and any(isinstance(v, dict) and ("url" in v or "raw" in v) for v in payload.values()):
            data = payload
    if not isinstance(data, dict):
        return 0
    for key, entry in data.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        if not (entry.get("raw") or entry.get("url") or entry.get("thumbnail")):
            continue
        if key not in into:
            added += 1
        into[key] = entry
    return added


def shapes_cover_pictures(pictures: list[dict], shapes: dict[str, dict]) -> bool:
    keys = [str(a.get("sourceKey") or "") for a in pictures]
    wanted = [k for k in keys if k]
    if not wanted:
        return False
    return all(k in shapes for k in wanted)


def scroll_until_shapes(
    page,
    pictures: list[dict],
    shapes: dict[str, dict],
    *,
    max_rounds: int = 100,
    step_px: int = 1600,
    pause_ms: int = 280,
) -> None:
    """Scroll the weboffice page to force lazy `/attachment/shapes` batches."""
    if shapes_cover_pictures(pictures, shapes):
        return
    for _ in range(max_rounds):
        if shapes_cover_pictures(pictures, shapes):
            return
        try:
            page.mouse.wheel(0, step_px)
            page.wait_for_timeout(pause_ms)
        except Exception:
            break
    # one reverse pass then forward again for stragglers
    try:
        for _ in range(15):
            page.mouse.wheel(0, -2500)
            page.wait_for_timeout(180)
        for _ in range(40):
            if shapes_cover_pictures(pictures, shapes):
                return
            page.mouse.wheel(0, 1800)
            page.wait_for_timeout(250)
    except Exception:
        pass


def fetch_images_by_source_keys(
    context,
    pictures: list[dict],
    shapes: dict[str, dict],
    *,
    referer: str,
) -> list[tuple[str, bytes] | None]:
    """Download shape `raw` (else url) for each picture in order. Missing → None."""
    out: list[tuple[str, bytes] | None] = []
    headers = {"Referer": referer, "Accept": "image/*,*/*"}
    for attrs in pictures:
        key = str(attrs.get("sourceKey") or "")
        entry = shapes.get(key) if key else None
        if not isinstance(entry, dict):
            out.append(None)
            continue
        url = entry.get("raw") or entry.get("url") or entry.get("thumbnail")
        if not url:
            out.append(None)
            continue
        try:
            r = context.request.get(str(url), headers=headers)
            if r.status != 200:
                out.append(None)
                continue
            body = r.body()
            if not body or len(body) < 100:
                out.append(None)
                continue
            ctype = r.headers.get("content-type") or ""
            out.append((_ext_from_shape(entry, body, ctype), body))
        except Exception:
            out.append(None)
    return out


def _otl_media_kind(url: str, body: bytes, ctype: str) -> str:
    """Classify a play-API payload as mp4, m3u8, or empty."""
    low = (ctype or "").lower()
    path = url.split("?", 1)[0].lower()
    head = body[:64].lstrip()
    if "mpegurl" in low or path.endswith(".m3u8") or head.startswith(b"#EXTM3U"):
        return "m3u8"
    if len(body) >= 8 and body[4:8] == b"ftyp":
        return "mp4"
    if "mp4" in low or low.startswith("video/"):
        return "mp4"
    return ""


def fetch_otl_media_map(
    context,
    *,
    file_id: str,
    link_id: str,
    map_ids: list[str],
    referer: str,
) -> tuple[dict[str, dict], str]:
    """POST outline media/url. Returns (map_id → entry, error).

    The page sends ``{"map_ids": [...], "file_link_id": "..."}`` as text/plain.
    Each entry may include ``original_url`` (upload) and ``media_url`` (playable).
    """
    ids = [m for m in map_ids if m]
    if not file_id or not ids:
        return {}, ""
    payload = json.dumps({"map_ids": ids, "file_link_id": link_id}, ensure_ascii=False)
    headers = {
        "Content-Type": "text/plain;charset=UTF-8",
        "Accept": "application/json",
        "Origin": "https://365.kdocs.cn",
        "Referer": referer,
    }
    last = ""
    for host in ("https://365.kdocs.cn", "https://www.kdocs.cn"):
        api = f"{host}/api/v3/office/outline/file/{file_id}/media/url"
        try:
            resp = context.request.post(api, data=payload, headers=headers, timeout=30000)
        except Exception as exc:
            last = str(exc)[:200]
            continue
        if resp.status != 200:
            last = f"HTTP {resp.status}"
            continue
        try:
            data = resp.json()
        except Exception as exc:
            last = str(exc)[:200]
            continue
        if isinstance(data, dict) and isinstance(data.get("data"), dict):
            data = data["data"]
        if isinstance(data, dict) and any(isinstance(v, dict) for v in data.values()):
            return {str(k): v for k, v in data.items() if isinstance(v, dict)}, ""
        last = "empty media map"
    return {}, last or "media/url failed"


def download_otl_videos(
    context,
    videos: list[dict],
    *,
    file_id: str,
    link_id: str,
    referer: str,
    assets_dir: Path,
    cookie_header: str,
) -> tuple[dict[str, str], set[str], list[str]]:
    """Save each OTL video as video_NNN.mp4. One failure does not stop the rest.

    Prefer ``original_url`` (the upload). Fall back to ``media_url``. An m3u8
    playlist is remuxed with ffmpeg and marked as a preview, not the upload.
    """
    from otl_to_md import video_keys

    video_map: dict[str, str] = {}
    preview_keys: set[str] = set()
    errors: list[str] = []
    if not videos:
        return video_map, preview_keys, errors

    groups: dict[str, list[str]] = {}
    for attrs in videos:
        fid = str(attrs.get("fileID") or file_id or "").strip()
        mid = str(attrs.get("mapID") or attrs.get("sourceKey") or "").strip()
        if not fid or not mid:
            continue
        bucket = groups.setdefault(fid, [])
        if mid not in bucket:
            bucket.append(mid)

    media: dict[str, dict] = {}
    for fid, ids in groups.items():
        chunk, err = fetch_otl_media_map(
            context,
            file_id=fid,
            link_id=link_id,
            map_ids=ids,
            referer=referer,
        )
        media.update(chunk)
        if err and not chunk:
            errors.append(f"media/url {fid}: {err}")

    assets_dir.mkdir(parents=True, exist_ok=True)
    headers = {"Referer": referer, "Accept": "*/*"}

    for index, attrs in enumerate(videos, 1):
        title = str(attrs.get("title") or attrs.get("videoID") or f"video {index}").strip()
        mid = str(attrs.get("mapID") or attrs.get("sourceKey") or "").strip()
        entry = media.get(mid) if mid else None
        if not isinstance(entry, dict):
            entry = {}
        candidates: list[tuple[str, str]] = []
        for label in ("original_url", "media_url"):
            raw_url = str(entry.get(label) or "").strip()
            if raw_url:
                candidates.append((label, raw_url))
        dest = assets_dir / f"video_{index:03d}.mp4"
        if not candidates:
            reason = str(entry.get("fail_reason") or "").strip()
            errors.append(f"{title}: no play url" + (f" ({reason})" if reason else ""))
            continue

        saved_kind = ""
        attempt_errors: list[str] = []
        for label, media_url in candidates:
            path_only = media_url.split("?", 1)[0].lower()
            if path_only.endswith(".m3u8"):
                remux = remux_hls_with_ffmpeg(
                    media_url,
                    dest,
                    cookie_header=cookie_header,
                    referer=referer,
                )
                if remux.get("ok"):
                    saved_kind = "m3u8"
                    break
                attempt_errors.append(f"{label} remux {str(remux.get('error') or '')[:180]}")
                continue
            try:
                resp = context.request.get(media_url, headers=headers, timeout=180000)
            except Exception as exc:
                attempt_errors.append(f"{label} {str(exc)[:160]}")
                continue
            if resp.status not in {200, 206}:
                attempt_errors.append(f"{label} HTTP {resp.status}")
                continue
            body = resp.body()
            kind = _otl_media_kind(media_url, body, resp.headers.get("content-type") or "")
            if kind == "m3u8":
                remux = remux_hls_with_ffmpeg(
                    media_url,
                    dest,
                    cookie_header=cookie_header,
                    referer=referer,
                )
                if remux.get("ok"):
                    saved_kind = "m3u8"
                    break
                attempt_errors.append(f"{label} remux {str(remux.get('error') or '')[:180]}")
                continue
            if kind == "mp4" and len(body) >= 1000:
                dest.write_bytes(body)
                saved_kind = "mp4"
                break
            attempt_errors.append(
                f"{label} not a video ({resp.headers.get('content-type') or 'unknown'})"
            )
        if not saved_kind:
            if dest.is_file():
                try:
                    dest.unlink()
                except OSError:
                    pass
            detail = "; ".join(attempt_errors) or "download failed"
            errors.append(f"{title}: {detail}")
            continue
        for key in video_keys(attrs):
            video_map[key] = dest.name
            if saved_kind == "m3u8":
                preview_keys.add(key)
    return video_map, preview_keys, errors


def fill_images_cdn_or_shapes(
    pictures: list[dict],
    cdn_ordered: list[tuple[str, bytes]],
    shaped: list[tuple[str, bytes] | None] | None,
) -> tuple[list[tuple[str, bytes] | None], str]:
    """Choose image list aligned 1:1 with pictures.

    Per slot, keep the sharper of CDN vs `/attachment/shapes` `raw` (more pixels,
    else more bytes). CDN-only when shapes are missing.

    Returns (aligned slots, strategy_name). Slot is None when missing.
    """
    n = len(pictures)
    if n == 0:
        return [], "none"
    cdn_slots: list[tuple[str, bytes] | None] = list(cdn_ordered[:n]) + [None] * max(
        0, n - len(cdn_ordered)
    )
    cdn_slots = cdn_slots[:n]
    shape_slots: list[tuple[str, bytes] | None] = [None] * n
    if shaped is not None:
        for i in range(n):
            shape_slots[i] = shaped[i] if i < len(shaped) else None

    if not any(shape_slots):
        if len(cdn_ordered) >= n:
            return cdn_slots, "otl-picture-matched"
        return cdn_slots, "otl-picture-matched-partial"

    # Incomplete CDN is not sourceKey-aligned; trust shapes only.
    if len(cdn_ordered) < n:
        return list(shape_slots), "otl-shapes-sourcekey"

    aligned: list[tuple[str, bytes] | None] = []
    from_shapes = 0
    from_cdn = 0
    for i in range(n):
        picked, src = pick_better_image_slot(cdn_slots[i], shape_slots[i])
        aligned.append(picked)
        if src == "shapes":
            from_shapes += 1
        elif src == "cdn":
            from_cdn += 1
    if from_shapes and from_cdn:
        return aligned, "otl-shapes-preferred"
    if from_shapes:
        return aligned, "otl-shapes-sourcekey"
    if from_cdn == n:
        return aligned, "otl-picture-matched"
    return aligned, "otl-picture-matched-partial"

def image_pixel_size(data: bytes) -> tuple[int, int] | None:
    import io

    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as im:
            return int(im.size[0]), int(im.size[1])
    except Exception:
        return None


def _image_slot_metrics(slot: tuple[str, bytes] | None) -> tuple[int, int]:
    if not slot or not slot[1]:
        return (0, 0)
    size = image_pixel_size(slot[1])
    pixels = int(size[0]) * int(size[1]) if size else 0
    return (pixels, len(slot[1]))


def pick_better_image_slot(
    cdn: tuple[str, bytes] | None,
    shaped: tuple[str, bytes] | None,
) -> tuple[tuple[str, bytes] | None, str]:
    """Prefer shapes raw when it is sharper (more pixels, else more bytes).

    Returns (slot, "shapes"|"cdn"|"none").
    """
    if not shaped:
        return cdn, ("cdn" if cdn else "none")
    if not cdn:
        return shaped, "shapes"
    c_px, c_n = _image_slot_metrics(cdn)
    s_px, s_n = _image_slot_metrics(shaped)
    if s_px and c_px:
        if s_px != c_px:
            return (shaped, "shapes") if s_px > c_px else (cdn, "cdn")
        return (shaped, "shapes") if s_n > c_n else (cdn, "cdn")
    if s_px and not c_px:
        return shaped, "shapes"
    if c_px and not s_px:
        return cdn, "cdn"
    return (shaped, "shapes") if s_n > c_n else (cdn, "cdn")


def _aspect(w: float, h: float) -> float:
    return w / h if h else 0.0


def match_images_to_pictures(
    pictures: list[dict],
    captured: list[tuple[str, str, bytes]],
) -> list[tuple[str, bytes]]:
    """Order captured CDN images to match OTL picture nodes (by aspect / scale).

    Returns list of (ext, bytes) aligned to `pictures`. Missing matches omit entries
    only when no candidates remain; prefer one image per picture.
    """
    # Unique candidates with pixel size
    seen: set[bytes] = set()
    candidates: list[dict] = []
    for url, ctype, body in captured:
        h = hashlib.sha256(body).digest()
        if h in seen:
            continue
        seen.add(h)
        size = image_pixel_size(body)
        if not size:
            continue
        ext = "png"
        if "webp" in ctype:
            ext = "webp"
        elif "jpeg" in ctype or "jpg" in ctype or sess.looks_like_jpeg(body):
            ext = "jpg"
        candidates.append(
            {
                "url": url,
                "ctype": ctype,
                "body": body,
                "ext": ext,
                "w": size[0],
                "h": size[1],
                "aspect": _aspect(size[0], size[1]),
            }
        )

    used: set[int] = set()
    ordered: list[tuple[str, bytes]] = []

    for attrs in pictures:
        try:
            ow = float(attrs.get("oriWidth") or 0)
            oh = float(attrs.get("oriHeight") or 0)
        except (TypeError, ValueError):
            ow = oh = 0.0
        if ow <= 0 or oh <= 0:
            # no size hint — take next unused by capture order
            for i, c in enumerate(candidates):
                if i not in used:
                    used.add(i)
                    ordered.append((c["ext"], c["body"]))
                    break
            continue

        target_aspect = _aspect(ow, oh)
        best_i = None
        best_score = 1e18
        for i, c in enumerate(candidates):
            if i in used:
                continue
            # Prefer similar aspect; also prefer scale factors close between axes
            aspect_diff = abs(c["aspect"] - target_aspect) / max(target_aspect, 1e-6)
            sx = c["w"] / ow
            sy = c["h"] / oh
            scale_skew = abs(sx - sy) / max(max(sx, sy), 1e-6)
            # Prefer scales <= 1.05 (thumbnails / originals), lightly penalize huge upscales
            scale_pen = 0.0 if sx <= 1.05 else min(sx - 1.0, 2.0)
            score = aspect_diff * 10.0 + scale_skew * 5.0 + scale_pen
            if score < best_score:
                best_score = score
                best_i = i

        if best_i is None:
            continue
        used.add(best_i)
        c = candidates[best_i]
        ordered.append((c["ext"], c["body"]))

    return ordered


def ensure_session(url: str | None = None, *, auto_login: bool = True) -> Path:
    sess.ensure_config_dir()
    if DEFAULT_STATE.is_file():
        sess.tighten_file(DEFAULT_STATE)
        return DEFAULT_STATE
    if auto_login:
        interactive_wps_login(url or "https://365.kdocs.cn/")
        if DEFAULT_STATE.is_file():
            return DEFAULT_STATE
    raise WpsError(
        f"Session not found: {DEFAULT_STATE}\n"
        "Run first:\n"
        f"  {sys.executable} {SCRIPTS / 'wps_login.py'} '<share_url>'\n"
        "Then retry."
    )


def interactive_wps_login(url: str) -> None:
    """Open headed Chrome for the user to log in; do not scrape credentials."""
    print(
        "WPS session missing or expired — opening Chrome. "
        "Complete login in the window; conversion will continue.",
        file=sys.stderr,
    )
    from wps_login import LoginError, run_login

    try:
        run_login(url)
    except LoginError as e:
        raise WpsError(str(e)) from e


def convert_office(src: Path, md_out: Path) -> dict:
    cmd = [
        sys.executable,
        str(SCRIPTS / "convert.py"),
        str(src),
        "-o",
        str(md_out),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise WpsError(proc.stderr.strip() or proc.stdout.strip() or "convert.py failed")
    stats = {}
    for line in proc.stdout.splitlines():
        if ": " in line and not line.startswith("OK"):
            k, v = line.split(": ", 1)
            stats[k] = v
    return stats


def read_pdf_viewer_label(page) -> str:
    """Read the WPS PDF toolbar page label (input value + nearby text)."""
    try:
        info = page.evaluate(
            """() => {
              const inp = document.querySelector('input.kd-input-inner-align-center');
              const val = (inp && inp.value) || '';
              const nearby = inp && inp.parentElement
                ? (inp.parentElement.innerText || '')
                : '';
              return {val, nearby};
            }"""
        )
    except Exception:
        return ""
    if not isinstance(info, dict):
        return ""
    return f"{info.get('val') or ''} {info.get('nearby') or ''}"


def goto_pdf_preview_page(page, n: int) -> None:
    loc = page.locator(PDF_PAGE_INPUT_SEL).first
    if loc.count() == 0:
        return
    loc.click(timeout=5000)
    loc.fill(str(n), timeout=5000)
    loc.press("Enter")
    page.wait_for_timeout(800)


def screenshot_visible_pdf_page(page, dest: Path) -> bool:
    """Screenshot the `.pdf-page` closest to the viewport center."""
    try:
        idx = page.evaluate(
            """() => {
              const pages = [...document.querySelectorAll('.pdf-page')];
              if (!pages.length) return -1;
              const mid = window.innerHeight / 2;
              let best = 0, bestDist = 1e9;
              pages.forEach((el, i) => {
                const r = el.getBoundingClientRect();
                const c = r.top + r.height / 2;
                const d = Math.abs(c - mid);
                if (d < bestDist) { bestDist = d; best = i; }
              });
              pages[best]?.scrollIntoView({block: 'center'});
              return best;
            }"""
        )
    except Exception:
        return False
    if not isinstance(idx, int) or idx < 0:
        return False
    page.wait_for_timeout(350)
    loc = page.locator(PDF_PAGE_SEL).nth(idx)
    try:
        loc.wait_for(state="visible", timeout=8000)
        loc.screenshot(path=str(dest))
    except Exception:
        return False
    return dest.is_file() and dest.stat().st_size > 500


def capture_pdf_preview_pages(page, assets_dir: Path) -> list[Path]:
    """Capture each PDF viewer page as PNG. Empty list if the viewer did not load."""
    try:
        page.wait_for_selector(PDF_PAGE_SEL, timeout=25000)
    except Exception:
        return []
    page.wait_for_timeout(800)
    try:
        page.set_viewport_size({"width": 1600, "height": 1000})
    except Exception:
        pass

    _, total = parse_pdf_page_label(read_pdf_viewer_label(page))
    assets_dir.mkdir(parents=True, exist_ok=True)
    sess.clear_generated_assets(assets_dir, patterns=("page_*.png",))

    saved: list[Path] = []
    seen: set[str] = set()
    limit = total or MAX_PDF_PREVIEW_PAGES
    consecutive_dupes = 0
    for n in range(1, limit + 1):
        if n > 1 or total:
            goto_pdf_preview_page(page, n)
            if n > 1 and not total and page.locator(PDF_PAGE_INPUT_SEL).count() == 0:
                try:
                    page.mouse.wheel(0, 900)
                    page.wait_for_timeout(500)
                except Exception:
                    pass
        dest = assets_dir / f"page_{n:03d}.png"
        if not screenshot_visible_pdf_page(page, dest):
            break
        digest = hashlib.sha256(dest.read_bytes()).hexdigest()
        if digest in seen:
            dest.unlink(missing_ok=True)
            consecutive_dupes += 1
            if total:
                continue
            if consecutive_dupes >= 2:
                break
            continue
        consecutive_dupes = 0
        seen.add(digest)
        saved.append(dest)
        if not total:
            _, discovered = parse_pdf_page_label(read_pdf_viewer_label(page))
            if discovered:
                total = discovered
                limit = discovered
    return saved


def _wpp_total_pages(page) -> int | None:
    try:
        n = page.evaluate("() => window.__WPSENV__ && window.__WPSENV__.wpp_total_pages")
    except Exception:
        return None
    if isinstance(n, int) and 1 <= n <= MAX_WPP_PREVIEW_PAGES:
        return n
    return None


def capture_wpp_preview_pages(page, assets_dir: Path) -> list[Path]:
    """Screenshot each WPS presentation slide (download-denied .pptx)."""
    try:
        page.wait_for_selector(WPP_SLIDE_SEL, timeout=25000)
    except Exception:
        return []
    try:
        page.set_viewport_size({"width": 1600, "height": 1000})
    except Exception:
        pass
    page.wait_for_timeout(800)
    loc = page.locator(WPP_SLIDE_SEL).first
    try:
        thumb = page.locator(".thumbnail_slide").first
        if thumb.count() > 0:
            thumb.click(timeout=5000)
            page.wait_for_timeout(700)
    except Exception:
        pass
    try:
        loc.click(timeout=5000)
    except Exception:
        pass

    total = _wpp_total_pages(page)
    assets_dir.mkdir(parents=True, exist_ok=True)
    sess.clear_generated_assets(assets_dir, patterns=("page_*.png",))

    saved: list[Path] = []
    seen: set[str] = set()
    limit = total or MAX_WPP_PREVIEW_PAGES
    consecutive_dupes = 0
    for n in range(1, limit + 1):
        if n > 1:
            prev = hashlib.sha256(saved[-1].read_bytes()).hexdigest() if saved else ""
            try:
                loc.click(timeout=3000)
            except Exception:
                pass
            page.keyboard.press("PageDown")
            changed = False
            for _ in range(20):
                page.wait_for_timeout(200)
                probe = assets_dir / ".wpp_probe.png"
                try:
                    loc.screenshot(path=str(probe))
                    digest_p = hashlib.sha256(probe.read_bytes()).hexdigest()
                except Exception:
                    digest_p = prev
                finally:
                    probe.unlink(missing_ok=True)
                if digest_p and digest_p != prev:
                    changed = True
                    break
            if not changed and not total:
                break
        dest = assets_dir / f"page_{n:03d}.png"
        try:
            loc.wait_for(state="visible", timeout=8000)
            loc.screenshot(path=str(dest))
        except Exception:
            break
        if not dest.is_file() or dest.stat().st_size < 500:
            dest.unlink(missing_ok=True)
            break
        digest = hashlib.sha256(dest.read_bytes()).hexdigest()
        if digest in seen:
            dest.unlink(missing_ok=True)
            consecutive_dupes += 1
            if total and n < total:
                continue
            if consecutive_dupes >= 2:
                break
            continue
        consecutive_dupes = 0
        seen.add(digest)
        saved.append(dest)
        if total is None:
            total = _wpp_total_pages(page)
            if total:
                limit = total
    return saved


def read_word_viewer_label(page) -> str:
    """Read the Writer status-bar label, e.g. '页面 : 1/11'."""
    try:
        text = page.evaluate(
            """() => {
              const body = (document.body && document.body.innerText) || '';
              const m = body.match(/页面\\s*[:：]\\s*(\\d+)\\s*\\/\\s*(\\d+)/);
              return m ? (m[1] + '/' + m[2]) : '';
            }"""
        )
    except Exception:
        return ""
    return str(text or "")


def read_word_page_total(page) -> int | None:
    """Prefer the Writer page-count input; fall back to '页面 : n/N'."""
    try:
        info = page.evaluate(
            """() => {
              const inputs = [...document.querySelectorAll(
                '.wo-component-input-number-wrap input'
              )].map(i => parseInt(i.value, 10)).filter(n => n > 0 && n < 1000);
              const body = (document.body && document.body.innerText) || '';
              const m = body.match(/页面\\s*[:：]\\s*(\\d+)\\s*\\/\\s*(\\d+)/);
              return {inputs, total: m ? +m[2] : null};
            }"""
        )
    except Exception:
        info = None
    if not isinstance(info, dict):
        _, total = parse_pdf_page_label(read_word_viewer_label(page))
        return total
    totals = [int(n) for n in (info.get("inputs") or []) if isinstance(n, (int, float))]
    label_total = info.get("total")
    if isinstance(label_total, (int, float)) and int(label_total) > 0:
        totals.append(int(label_total))
    if not totals:
        return None
    n = max(totals)
    if 1 <= n <= MAX_WORD_PREVIEW_PAGES:
        return n
    return None


def _word_workspace_scroll(page, top: float) -> None:
    try:
        page.evaluate(
            """(y) => {
              const ws = document.querySelector('#workspace');
              if (ws) ws.scrollTop = y;
            }""",
            float(top),
        )
    except Exception:
        pass


def _word_workspace_state(page) -> dict:
    try:
        info = page.evaluate(
            """() => {
              const ws = document.querySelector('#workspace');
              const body = (document.body && document.body.innerText) || '';
              const m = body.match(/页面\\s*[:：]\\s*(\\d+)\\s*\\/\\s*(\\d+)/);
              return {
                top: ws ? ws.scrollTop : 0,
                height: ws ? ws.scrollHeight : 0,
                client: ws ? ws.clientHeight : 0,
                cur: m ? +m[1] : null,
                total: m ? +m[2] : null,
              };
            }"""
        )
    except Exception:
        return {}
    return info if isinstance(info, dict) else {}


def _close_word_outline(page) -> None:
    """Hide the left 大纲 drawer so the page canvas is unobstructed."""
    try:
        page.evaluate(
            """() => {
              const wrap = document.querySelector('.wps-wrap.show-doc-map');
              if (!wrap) return false;
              const nodes = [
                ...document.querySelectorAll('button, [role="button"], .kd-icon-close'),
              ];
              for (const el of nodes) {
                const label = (
                  (el.getAttribute('aria-label') || '')
                  + (el.getAttribute('title') || '')
                  + (el.innerText || '')
                ).replace(/\\s+/g, '');
                if (label === '大纲' || label === '关闭' || label.includes('关闭大纲')) {
                  el.click();
                  return true;
                }
              }
              return false;
            }"""
        )
        page.wait_for_timeout(400)
    except Exception:
        pass


def _screenshot_word_page(page, dest: Path) -> bool:
    """Screenshot the Writer paper closest to the viewport center."""
    try:
        idx = page.evaluate(
            """() => {
              const pages = [...document.querySelectorAll(
                '.canvas-unit:not(.doc-pending-canvas-unit)'
              )];
              if (!pages.length) return -1;
              const mid = window.innerHeight / 2;
              let best = 0, bestDist = 1e9;
              pages.forEach((el, i) => {
                const r = el.getBoundingClientRect();
                if (r.width < 200 || r.height < 200) return;
                const c = r.top + r.height / 2;
                const d = Math.abs(c - mid);
                if (d < bestDist) { bestDist = d; best = i; }
              });
              pages[best]?.scrollIntoView({block: 'center'});
              return best;
            }"""
        )
    except Exception:
        idx = 0
    page.wait_for_timeout(350)
    loc = page.locator(WORD_PAGE_SEL)
    try:
        n = loc.count()
    except Exception:
        n = 0
    if n == 0:
        return False
    target = loc.nth(idx if isinstance(idx, int) and 0 <= idx < n else 0)
    try:
        target.wait_for(state="visible", timeout=8000)
        target.screenshot(path=str(dest))
    except Exception:
        return False
    return dest.is_file() and dest.stat().st_size > 500


def _preload_word_pages(page) -> None:
    """Scroll the writer workspace once so lazy page tiles finish laying out."""
    last_h = 0
    stable = 0
    for _ in range(40):
        st = _word_workspace_state(page)
        top = float(st.get("top") or 0)
        height = float(st.get("height") or 0)
        client = float(st.get("client") or 800)
        if height and abs(height - last_h) < 8:
            stable += 1
        else:
            stable = 0
        last_h = height
        at_end = bool(height) and top + client >= height - 16
        if at_end and stable >= 2:
            break
        _word_workspace_scroll(page, top + max(client * 0.9, 500) if not at_end else height)
        page.wait_for_timeout(280)
    _word_workspace_scroll(page, 0)
    page.wait_for_timeout(500)


def _word_page_fingerprint(path: Path) -> bytes:
    """Low-res crop so watermark / chrome jitter does not create extra pages."""
    from PIL import Image

    im = Image.open(path).convert("L")
    w, h = im.size
    if w < 40 or h < 40:
        return b""
    im = im.crop((int(w * 0.08), int(h * 0.08), int(w * 0.92), int(h * 0.88)))
    im = im.resize((48, 64), Image.Resampling.BILINEAR)
    return im.tobytes()


def _word_fp_near_dup(a: bytes, b: bytes) -> bool:
    if not a or not b or len(a) != len(b):
        return False
    diff = sum(abs(x - y) for x, y in zip(a, b)) / len(a)
    return diff < 10.0


def _word_paper_height(page) -> float:
    try:
        h = page.evaluate(
            """() => {
              const el = document.querySelector(
                '.canvas-unit:not(.doc-pending-canvas-unit)'
              );
              return el ? el.getBoundingClientRect().height : 0;
            }"""
        )
    except Exception:
        h = 0
    if isinstance(h, (int, float)) and h >= 400:
        return float(h)
    return 1056.0


def capture_word_preview_pages(page, assets_dir: Path) -> list[Path]:
    """Screenshot each WPS Writer page (download-denied .docx)."""
    try:
        page.wait_for_selector(WORD_PAGE_SEL, timeout=25000)
    except Exception:
        return []
    try:
        page.set_viewport_size({"width": 1600, "height": 1100})
    except Exception:
        pass
    _close_word_outline(page)
    page.wait_for_timeout(800)
    try:
        page.locator(WORD_PAGE_SEL).first.click(timeout=5000)
    except Exception:
        pass
    _preload_word_pages(page)

    assets_dir.mkdir(parents=True, exist_ok=True)
    sess.clear_generated_assets(assets_dir, patterns=("page_*.png",))

    saved: list[Path] = []
    seen: set[str] = set()
    fps: list[bytes] = []
    step = max(_word_paper_height(page) * 0.9, 600)
    idle = 0
    slot = 0
    for _ in range(MAX_WORD_PREVIEW_PAGES):
        slot += 1
        dest = assets_dir / f"page_{slot:03d}.png"
        if not _screenshot_word_page(page, dest):
            break
        digest = hashlib.sha256(dest.read_bytes()).hexdigest()
        fp = _word_page_fingerprint(dest)
        near = digest in seen or any(_word_fp_near_dup(fp, prev) for prev in fps[-4:])
        if near:
            dest.unlink(missing_ok=True)
            idle += 1
        else:
            seen.add(digest)
            if fp:
                fps.append(fp)
            saved.append(dest)
            idle = 0
        st = _word_workspace_state(page)
        top = float(st.get("top") or 0)
        height = float(st.get("height") or 0)
        client = float(st.get("client") or 800)
        at_end = bool(height) and top + client >= height - 16
        if at_end and idle >= 2:
            break
        if idle >= 5:
            break
        _word_workspace_scroll(page, top + step)
        page.wait_for_timeout(400)
    # Rename to contiguous page_001… after dropping near-duplicates.
    final: list[Path] = []
    for i, src in enumerate(saved, 1):
        dest = assets_dir / f"page_{i:03d}.png"
        if src != dest:
            if dest.exists():
                dest.unlink()
            src.rename(dest)
        final.append(dest)
    return final


def _clean_dbsheet_name(text: str) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    for line in reversed(lines):
        letters = re.sub(r"[^\w\u4e00-\u9fff]+", "", line, flags=re.UNICODE)
        if len(letters) >= 2:
            return line[:80]
    return (lines[-1] if lines else "")[:80]


def _dbsheet_sheet_items(page) -> list[tuple[int, str, str]]:
    loc = page.locator(DB_SHEET_ITEM_SEL)
    items: list[tuple[int, str, str]] = []
    try:
        count = loc.count()
    except Exception:
        return items
    for i in range(count):
        el = loc.nth(i)
        try:
            box = el.bounding_box()
        except Exception:
            box = None
        if not box or box.get("height", 0) < 8 or box.get("width", 0) < 8:
            continue
        try:
            content = el.locator(
                ".sheet-panel-item-content, .view-item-content, .sheet-item-name-wrapper"
            ).first
            raw = content.inner_text(timeout=1000) if content.count() else el.inner_text()
        except Exception:
            raw = ""
        name = _clean_dbsheet_name(raw)
        cls = ""
        try:
            cls = str(el.get_attribute("class") or "")
        except Exception:
            cls = ""
        if "disabled" in cls or "db-hollow-guide" in cls:
            continue
        kind = "view" if "view-item" in cls else "sheet"
        items.append((i, name, kind))
    return items


DBSHEET_VIEW_PARENT_JS = """el => {
  let p = el.previousElementSibling;
  while (p) {
    const cls = (p.className || '').toString();
    if (cls.includes('et-status-sheet-item')) {
      const n = p.querySelector('.sheet-item-name-wrapper, .sheet-panel-item-content');
      return (n && n.innerText) || p.innerText || '';
    }
    p = p.previousElementSibling;
  }
  return '';
}"""


def _dbsheet_view_parent(el) -> str:
    try:
        return _clean_dbsheet_name(el.evaluate(DBSHEET_VIEW_PARENT_JS) or "")
    except Exception:
        return ""


def _dbsheet_clip(page) -> dict | None:
    """Viewport clip of the main view, excluding the left sheet rail."""
    try:
        box = page.evaluate(
            """() => {
              const panel = document.querySelector('.sheet-panel');
              const main = document.querySelector('.workbench-main-content')
                || document.querySelector('.workbench-view-content')
                || document.querySelector('.div_et_grid')
                || document.querySelector('.grid-view')
                || document.querySelector('.db-grid-view-wrapper')
                || document.querySelector('.workbench-content.main')
                || document.querySelector('.workbench-content');
              if (!main) return null;
              const r = main.getBoundingClientRect();
              const left = panel ? Math.max(r.left, panel.getBoundingClientRect().right) : r.left;
              const x = Math.max(0, Math.floor(left));
              const y = Math.max(0, Math.floor(r.top));
              const width = Math.floor(r.right - x);
              const height = Math.floor(r.bottom - y);
              if (width < 80 || height < 80) return null;
              return {x, y, width, height};
            }"""
        )
    except Exception:
        return None
    if not isinstance(box, dict):
        return None
    return box


def capture_dbsheet_preview_pages(page, assets_dir: Path) -> list[tuple[Path, str]]:
    """Screenshot each visible dbsheet / dashboard view (download notAllowType)."""
    try:
        page.set_viewport_size({"width": 1600, "height": 1000})
    except Exception:
        pass
    try:
        page.wait_for_selector(f"{DB_VIEW_SEL}, {DB_SHEET_ITEM_SEL}", timeout=25000)
    except Exception:
        return []
    page.wait_for_timeout(800)
    items = _dbsheet_sheet_items(page)
    assets_dir.mkdir(parents=True, exist_ok=True)
    sess.clear_generated_assets(assets_dir, patterns=("page_*.png",))

    def _shot(dest: Path) -> bool:
        clip = _dbsheet_clip(page)
        try:
            if clip:
                page.screenshot(path=str(dest), clip=clip)
            else:
                view = page.locator(DB_VIEW_SEL).first
                if view.count() > 0:
                    view.screenshot(path=str(dest))
                else:
                    page.screenshot(path=str(dest))
        except Exception:
            return False
        return dest.is_file() and dest.stat().st_size >= 500

    saved: list[tuple[Path, str]] = []
    seen: set[str] = set()
    if not items:
        dest = assets_dir / "page_001.png"
        if _shot(dest):
            return [(dest, "当前视图")]
        dest.unlink(missing_ok=True)
        return []

    clicked: set[str] = set()
    n = 0
    while n < MAX_DBSHEET_SHEETS:
        loc = page.locator(DB_SHEET_ITEM_SEL)
        pending = []
        for idx, name, kind in _dbsheet_sheet_items(page):
            parent_name = _dbsheet_view_parent(loc.nth(idx)) if kind == "view" else ""
            key = f"{kind}:{parent_name}:{name or idx}"
            if key not in clicked:
                pending.append((idx, name, kind, key, parent_name))
        if not pending:
            break
        idx, name, kind, key, parent_name = pending[0]
        clicked.add(key)
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        try:
            loc.nth(idx).click(timeout=5000, force=True)
        except Exception:
            continue
        page.wait_for_timeout(1600)
        n += 1
        dest = assets_dir / f"page_{n:03d}.png"
        if not _shot(dest):
            dest.unlink(missing_ok=True)
            n -= 1
            continue
        digest = hashlib.sha256(dest.read_bytes()).hexdigest()
        if digest in seen and kind == "view":
            dest.unlink(missing_ok=True)
            n -= 1
            continue
        seen.add(digest)
        label = name
        if kind == "view" and parent_name and name:
            label = f"{parent_name} / {name}"
        saved.append((dest, label or f"视图 {len(saved) + 1}"))
    return saved


def _spreadsheet_sheet_items(page) -> list[tuple[int, str]]:
    loc = page.locator(ET_SHEET_ITEM_SEL)
    items: list[tuple[int, str]] = []
    try:
        count = loc.count()
    except Exception:
        return items
    for i in range(count):
        el = loc.nth(i)
        try:
            box = el.bounding_box()
        except Exception:
            box = None
        if not box or box.get("height", 0) < 8 or box.get("width", 0) < 8:
            continue
        try:
            name_el = el.locator(ET_SHEET_NAME_SEL).first
            raw = name_el.inner_text(timeout=1000) if name_el.count() else el.inner_text()
        except Exception:
            raw = ""
        items.append((i, _clean_dbsheet_name(raw)))
    return items


def _spreadsheet_clip(page) -> dict | None:
    """Viewport clip of the ET grid, excluding ribbon / formula / sheet bar."""
    try:
        box = page.evaluate(
            """() => {
              const grid = document.querySelector('.et-grid-view-wrap')
                || document.querySelector('.div_et_grid');
              if (!grid) return null;
              const r = grid.getBoundingClientRect();
              const x = Math.max(0, Math.floor(r.left));
              const y = Math.max(0, Math.floor(r.top));
              const width = Math.floor(r.right - x);
              const height = Math.floor(r.bottom - y);
              if (width < 80 || height < 80) return null;
              return {x, y, width, height};
            }"""
        )
    except Exception:
        return None
    if not isinstance(box, dict):
        return None
    return box


def capture_spreadsheet_preview_pages(page, assets_dir: Path) -> list[tuple[Path, str]]:
    """Screenshot each visible ET / Excel / ksheet tab (download forbidden)."""
    try:
        page.set_viewport_size({"width": 1600, "height": 1000})
    except Exception:
        pass
    try:
        page.wait_for_selector(f"{ET_GRID_SEL}, {ET_SHEET_ITEM_SEL}", timeout=25000)
    except Exception:
        return []
    page.wait_for_timeout(800)
    items = _spreadsheet_sheet_items(page)
    assets_dir.mkdir(parents=True, exist_ok=True)
    sess.clear_generated_assets(assets_dir, patterns=("page_*.png",))

    def _shot(dest: Path) -> bool:
        clip = _spreadsheet_clip(page)
        try:
            if clip:
                page.screenshot(path=str(dest), clip=clip)
            else:
                view = page.locator(ET_GRID_SEL).first
                if view.count() > 0:
                    view.screenshot(path=str(dest))
                else:
                    page.screenshot(path=str(dest))
        except Exception:
            return False
        return dest.is_file() and dest.stat().st_size >= 500

    if not items:
        dest = assets_dir / "page_001.png"
        if _shot(dest):
            return [(dest, "当前工作表")]
        dest.unlink(missing_ok=True)
        return []

    saved: list[tuple[Path, str]] = []
    seen: set[str] = set()
    clicked: set[int] = set()
    n = 0
    while n < MAX_SPREADSHEET_SHEETS:
        pending = [(idx, name) for idx, name in _spreadsheet_sheet_items(page) if idx not in clicked]
        if not pending:
            break
        idx, name = pending[0]
        clicked.add(idx)
        try:
            page.locator(ET_SHEET_ITEM_SEL).nth(idx).click(timeout=5000, force=True)
        except Exception:
            continue
        page.wait_for_timeout(1200)
        n += 1
        dest = assets_dir / f"page_{n:03d}.png"
        if not _shot(dest):
            dest.unlink(missing_ok=True)
            n -= 1
            continue
        digest = hashlib.sha256(dest.read_bytes()).hexdigest()
        if digest in seen:
            dest.unlink(missing_ok=True)
            n -= 1
            continue
        seen.add(digest)
        saved.append((dest, name or f"工作表 {len(saved) + 1}"))
    return saved


def _processon_frame(page):
    """ProcessOn editor/view frame inside WPS `#dotviewIframe` (not oauth)."""
    try:
        page.wait_for_selector(PO_IFRAME_SEL, timeout=25000)
    except Exception:
        return None
    for _ in range(40):
        for fr in page.frames:
            url = fr.url or ""
            if "processon.com" not in url:
                continue
            if "oauth" in url or "callback" in url:
                continue
            return fr
        page.wait_for_timeout(250)
    return None


def _diagram_kind(fname: str = "", frame=None) -> str:
    kind = diagram_kind_from_name(fname)
    if kind != "diagram":
        return kind
    if frame is None:
        return kind
    try:
        mind = frame.locator(PO_MIND_SEL).first
        if mind.count():
            box = mind.bounding_box()
            if box and box.get("height", 0) > 80:
                return "mindmap"
    except Exception:
        pass
    try:
        flow = frame.locator(PO_FLOW_SEL).first
        if flow.count():
            box = flow.bounding_box()
            if box and box.get("height", 0) > 80:
                return "flowchart"
    except Exception:
        pass
    return "diagram"


def _diagram_shot_target(frame, page):
    for sel in (PO_MIND_SEL, PO_FLOW_SEL):
        loc = frame.locator(sel).first
        try:
            if loc.count() == 0:
                continue
            box = loc.bounding_box()
        except Exception:
            continue
        if box and box.get("width", 0) >= 80 and box.get("height", 0) >= 80:
            return loc
    return page.locator(PO_IFRAME_SEL).first


def _page_has_processon_iframe(page) -> bool:
    try:
        loc = page.locator(PO_IFRAME_SEL)
        if loc.count() == 0:
            return False
        src = str(loc.first.get_attribute("src") or "")
        return "processon.com" in src
    except Exception:
        return False


def capture_diagram_preview_pages(page, assets_dir: Path) -> list[tuple[Path, str]]:
    """Screenshot each ProcessOn canvas tab (WPS .pof / .pom / .pos)."""
    frame = _processon_frame(page)
    if frame is None:
        return []
    try:
        page.set_viewport_size({"width": 1600, "height": 1000})
    except Exception:
        pass
    try:
        frame.wait_for_selector(
            f"{PO_MIND_SEL}, {PO_FLOW_SEL}, canvas, svg", timeout=20000
        )
    except Exception:
        pass
    page.wait_for_timeout(800)
    for _ in range(2):
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        page.wait_for_timeout(200)
    assets_dir.mkdir(parents=True, exist_ok=True)
    sess.clear_generated_assets(assets_dir, patterns=("page_*.png",))

    def _shot(dest: Path) -> bool:
        loc = _diagram_shot_target(frame, page)
        try:
            loc.screenshot(path=str(dest))
        except Exception:
            try:
                page.locator(PO_IFRAME_SEL).screenshot(path=str(dest))
            except Exception:
                return False
        return dest.is_file() and dest.stat().st_size >= 500

    tabs: list[tuple[int, str]] = []
    loc_tabs = frame.locator(PO_CANVAS_TAB_SEL)
    try:
        count = loc_tabs.count()
    except Exception:
        count = 0
    for i in range(min(count, MAX_DIAGRAM_CANVASES)):
        el = loc_tabs.nth(i)
        try:
            box = el.bounding_box()
        except Exception:
            box = None
        if not box or box.get("width", 0) < 12 or box.get("height", 0) < 8:
            continue
        try:
            raw = el.inner_text(timeout=1000)
        except Exception:
            raw = ""
        name = _clean_dbsheet_name(raw) or f"画布 {i + 1}"
        if name in {"+", "＋"}:
            continue
        tabs.append((i, name))

    saved: list[tuple[Path, str]] = []
    seen: set[str] = set()
    if not tabs:
        dest = assets_dir / "page_001.png"
        if _shot(dest):
            return [(dest, "画布 1")]
        dest.unlink(missing_ok=True)
        return []

    for n, (idx, name) in enumerate(tabs, 1):
        try:
            loc_tabs.nth(idx).click(timeout=4000)
        except Exception:
            continue
        page.wait_for_timeout(900)
        dest = assets_dir / f"page_{n:03d}.png"
        if not _shot(dest):
            dest.unlink(missing_ok=True)
            continue
        digest = hashlib.sha256(dest.read_bytes()).hexdigest()
        if digest in seen:
            dest.unlink(missing_ok=True)
            continue
        seen.add(digest)
        saved.append((dest, name))
    return saved


def _page_has_whiteboard(page) -> bool:
    try:
        return page.locator(".kw_container, #whiteboard_svg").count() > 0
    except Exception:
        return False


def capture_board_preview_pages(page, assets_dir: Path) -> list[tuple[Path, str]]:
    """Screenshot the WPS whiteboard canvas (office_type=b / .kw)."""
    try:
        page.set_viewport_size({"width": 1600, "height": 1000})
    except Exception:
        pass
    try:
        page.wait_for_selector(BOARD_VIEW_SEL, timeout=25000)
    except Exception:
        return []
    page.wait_for_timeout(800)
    for _ in range(2):
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        page.wait_for_timeout(200)
    assets_dir.mkdir(parents=True, exist_ok=True)
    sess.clear_generated_assets(assets_dir, patterns=("page_*.png",))

    loc = None
    for sel in (".kw_container", "#workspace", "#whiteboard_svg"):
        cand = page.locator(sel).first
        try:
            if cand.count() == 0:
                continue
            box = cand.bounding_box()
        except Exception:
            continue
        if box and box.get("width", 0) >= 80 and box.get("height", 0) >= 80:
            loc = cand
            break
    dest = assets_dir / "page_001.png"
    try:
        if loc is not None:
            loc.screenshot(path=str(dest))
        else:
            page.screenshot(path=str(dest))
    except Exception:
        dest.unlink(missing_ok=True)
        return []
    if not dest.is_file() or dest.stat().st_size < 500:
        dest.unlink(missing_ok=True)
        return []
    return [(dest, "画布")]


def write_pdf_preview_markdown(
    *,
    title: str,
    source_url: str,
    output_md: Path,
    page_files: list[Path],
    kind: str = "pdf",
    ocr: bool = True,
    headings: list[str] | None = None,
) -> dict:
    from convert import ocr_image_text

    assets_dir = page_files[0].parent if page_files else output_md.parent
    pages: list[tuple[str, str]] = []
    engines: set[str] = set()
    for img in page_files:
        rel = f"{assets_dir.name}/{img.name}"
        text = ""
        if ocr:
            text, engine = ocr_image_text(img)
            engines.add(engine)
        pages.append((rel, text))
    md = build_pdf_preview_markdown(
        title=title,
        source_url=source_url,
        pages=pages,
        kind=kind,
        headings=headings,
    )
    output_md.parent.mkdir(parents=True, exist_ok=True)
    output_md.write_text(md, encoding="utf-8")
    return {
        "pages": len(page_files),
        "ocr_engines": sorted(engines),
        "markdown_chars": len(md),
        "assets_dir": str(assets_dir),
    }


def convert_otl(otl_json: Path, md_out: Path, assets_dir: Path, source_url: str) -> dict:
    from otl_to_md import convert_file

    return convert_file(
        otl_json,
        md_out,
        assets_dir=assets_dir,
        source_url=source_url,
    )


NESTED_HREF_RE = re.compile(r"https?://[^\s)>\"\]]+", re.IGNORECASE)


NESTED_SLOW_NOTE = (
    "Note: nested card conversion can take a long time when the parent has many files."
)


def resolve_nested_depth(*, recursive: bool = False, max_depth: int | None = None) -> int:
    """`--recursive` means depth 1. Explicit `--max-depth` wins."""
    if max_depth is not None:
        if max_depth < 0:
            raise ValueError("--max-depth must be >= 0")
        return max_depth
    return 1 if recursive else 0


def warn_if_nested_depth(depth: int, *, file=None) -> None:
    if depth > 0:
        print(NESTED_SLOW_NOTE, file=file or sys.stderr)


def relative_nested_path(dest: Path, start_dir: Path) -> str:
    """POSIX relative path from start_dir to dest (3.11-safe)."""
    return Path(os.path.relpath(dest.resolve(), start_dir.resolve())).as_posix()


def markdown_records_share(path: Path, share_id: str) -> bool:
    """True when a local Markdown file already came from this share id."""
    sid = (share_id or "").strip()
    if not sid:
        return False
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")[:8000]
    except OSError:
        return False
    return re.search(rf"/l/{re.escape(sid)}(?![A-Za-z0-9])", text) is not None


def rewrite_nested_share_links(md: str, replacements: dict[str, str]) -> str:
    """Replace kdocs/wps share URLs with local relative paths, keyed by share id."""
    if not replacements:
        return md

    def repl(match: re.Match[str]) -> str:
        url = match.group(0)
        try:
            sid = extract_share_id(url)
        except (WpsError, ValueError):
            return url
        return replacements.get(sid) or url

    return NESTED_HREF_RE.sub(repl, md)


def nested_originals_dir(parent_md: Path) -> Path:
    """Office originals for nested cards live beside the parent Markdown."""
    return parent_md.parent / f"{parent_md.stem}_files"


def keep_downloaded_original(
    src: Path, originals_dir: Path, *, dest_name: str | None = None
) -> Path:
    """Copy a downloaded Office file into the durable originals directory."""
    originals_dir.mkdir(parents=True, exist_ok=True)
    dest = originals_dir / (dest_name or src.name)
    if src.resolve() != dest.resolve():
        shutil.copy2(src, dest)
    return dest


def append_original_links(md: str, pairs: list[tuple[str, str]]) -> str:
    """After each local Markdown link, add （[原件](file)） once."""
    for md_rel, original_rel in pairs:
        suffix = f"（[原件]({original_rel})）"
        needle = f"]({md_rel})"
        pattern = re.escape(needle) + rf"(?!{re.escape(suffix)})"
        md = re.sub(pattern, needle + suffix, md)
    return md


def _find_existing_original(originals_dir: Path, stem: str) -> Path | None:
    if not originals_dir.is_dir():
        return None
    for cand in sorted(originals_dir.glob(f"{stem}.*")):
        if cand.is_file():
            return cand.resolve()
    return None


def expand_nested_otl_documents(
    raw: dict,
    parent_md: Path,
    *,
    max_depth: int,
    visited: set[str],
    auto_login: bool = False,
    convert_child=None,
    keep_work: bool = False,
    outputs: dict[str, Path] | None = None,
    originals: dict[str, Path] | None = None,
) -> list[dict]:
    """Convert unique nested WPSDocument cards one level (or max_depth) down.

    Success: rewrite parent Markdown links to `{parent}_nested/{child}.md`.
    Already-converted share: rewrite to the existing file (relpath).
    Failure / in-progress cycle: keep the original kdocs URL. Never fails the parent.
    """
    from otl_to_md import iter_wps_document_cards

    reports: list[dict] = []
    if max_depth < 1:
        return reports

    converter = convert_child or share_to_markdown
    parent_md = parent_md.expanduser().resolve()
    nested_dir = parent_md.parent / f"{parent_md.stem}_nested"
    replacements: dict[str, str] = {}
    original_pairs: list[tuple[str, str]] = []
    used_stems: set[str] = set()
    output_map = outputs if outputs is not None else {}
    originals_map = originals if originals is not None else {}
    originals_dir = nested_originals_dir(parent_md)

    for card in iter_wps_document_cards(raw):
        href = str(card.get("href") or "").strip()
        name = str(card.get("name") or "").strip()
        dtype = str(card.get("type") or "").strip()
        if not href:
            reports.append(
                {
                    "ok": False,
                    "name": name,
                    "type": dtype,
                    "skipped": "no share url",
                }
            )
            continue
        try:
            child_sid = extract_share_id(href)
        except WpsError as e:
            reports.append(
                {
                    "ok": False,
                    "name": name,
                    "href": href,
                    "type": dtype,
                    "error": str(e)[:300],
                }
            )
            continue
        if child_sid in visited:
            dest = output_map.get(child_sid)
            if dest is not None and dest.is_file():
                md_rel = relative_nested_path(dest, parent_md.parent)
                replacements[child_sid] = md_rel
                kept = originals_map.get(child_sid)
                if kept is not None and kept.is_file():
                    original_pairs.append((md_rel, relative_nested_path(kept, parent_md.parent)))
                reports.append(
                    {
                        "ok": True,
                        "name": name,
                        "share_id": child_sid,
                        "type": dtype,
                        "output": str(dest),
                        "reused": True,
                    }
                )
            else:
                reports.append(
                    {
                        "ok": False,
                        "name": name,
                        "share_id": child_sid,
                        "type": dtype,
                        "skipped": "already visited",
                    }
                )
            continue

        stem = safe_stem(name or child_sid)
        existing = nested_dir / f"{stem}.md"
        if existing.is_file() and markdown_records_share(existing, child_sid):
            dest = existing.resolve()
            visited.add(child_sid)
            output_map[child_sid] = dest
            used_stems.add(stem)
            md_rel = relative_nested_path(dest, parent_md.parent)
            replacements[child_sid] = md_rel
            kept = _find_existing_original(originals_dir, stem)
            if kept is not None:
                originals_map[child_sid] = kept
                original_pairs.append((md_rel, relative_nested_path(kept, parent_md.parent)))
            reports.append(
                {
                    "ok": True,
                    "name": name,
                    "share_id": child_sid,
                    "type": dtype,
                    "output": str(dest),
                    "reused": True,
                }
            )
            continue
        if stem in used_stems or existing.is_file():
            stem = f"{stem}_{child_sid[:8]}"
        used_stems.add(stem)
        dest = nested_dir / f"{stem}.md"
        try:
            nested_dir.mkdir(parents=True, exist_ok=True)
            child_result = converter(
                href,
                dest,
                auto_login=auto_login,
                max_depth=max_depth - 1,
                _visited=visited,
                keep_work=keep_work,
                _outputs=output_map,
                originals_dir=originals_dir,
            )
            dest = dest.expanduser().resolve()
            visited.add(child_sid)
            output_map[child_sid] = dest
            md_rel = relative_nested_path(dest, parent_md.parent)
            replacements[child_sid] = md_rel
            kept = placed_original(child_result, originals_dir, stem=stem)
            if kept is not None:
                originals_map[child_sid] = kept
                original_pairs.append((md_rel, relative_nested_path(kept, parent_md.parent)))
            reports.append(
                {
                    "ok": True,
                    "name": name,
                    "share_id": child_sid,
                    "type": dtype,
                    "output": str(dest),
                    "mode": (child_result or {}).get("mode") if isinstance(child_result, dict) else None,
                }
            )
        except Exception as e:
            reports.append(
                {
                    "ok": False,
                    "name": name,
                    "share_id": child_sid,
                    "href": href,
                    "type": dtype,
                    "error": str(e)[:300],
                }
            )

    if parent_md.is_file() and (replacements or original_pairs):
        text = parent_md.read_text(encoding="utf-8")
        if replacements:
            text = rewrite_nested_share_links(text, replacements)
        if original_pairs:
            text = append_original_links(text, original_pairs)
        parent_md.write_text(text, encoding="utf-8")
    return reports


def placed_original(
    result: object, originals_dir: Path, *, stem: str | None = None
) -> Path | None:
    """Copy a still-present Office download into ``originals_dir``."""
    if not isinstance(result, dict):
        return None
    raw = result.get("original_file")
    if not raw:
        return None
    src = Path(str(raw))
    if not src.is_file():
        return None
    dest_name = f"{stem}{src.suffix}" if stem else src.name
    return keep_downloaded_original(src, originals_dir, dest_name=dest_name)


def share_to_markdown(
    url: str,
    output_md: Path,
    *,
    auto_login: bool = True,
    _login_retried: bool = False,
    max_depth: int = 0,
    _visited: set[str] | None = None,
    keep_work: bool = False,
    _outputs: dict[str, Path] | None = None,
    originals_dir: Path | None = None,
) -> dict:
    url = normalize_url(url)
    visited = _visited if _visited is not None else set()
    outputs = _outputs if _outputs is not None else {}
    try:
        return _share_to_markdown_once(
            url,
            output_md,
            auto_login=auto_login,
            max_depth=max_depth,
            visited=visited,
            keep_work=keep_work,
            outputs=outputs,
            originals_dir=originals_dir,
        )
    except _SessionExpired:
        if auto_login and not _login_retried:
            interactive_wps_login(url)
            return share_to_markdown(
                url,
                output_md,
                auto_login=auto_login,
                _login_retried=True,
                max_depth=max_depth,
                _visited=visited,
                keep_work=keep_work,
                _outputs=outputs,
                originals_dir=originals_dir,
            )
        raise WpsError(
            "Failed to load share meta. Session may be expired — re-run wps_login.py."
        )


class _SessionExpired(WpsError):
    """Internal: share meta failed; wrapper may prompt login and retry once."""


class ShareClosed(WpsError):
    """The share URL is closed. Logging in again will not open it."""


class SharePermission(WpsError):
    """The signed-in account cannot open this share. Logging in again will not grant it."""


# API result codes that mean the session itself is missing or invalid.
LOGIN_META_RESULTS = frozenset(
    {"userNotLogin", "notLogin", "InvalidSid", "SessionExpired", "NeedLogin", "reLogin"}
)


def share_meta_error(payload: object) -> WpsError | None:
    """Classify a non-success link-meta body. None means try the next URL."""
    if not isinstance(payload, dict):
        return None
    result = str(payload.get("result") or "")
    if result == "linkClosed":
        return ShareClosed("Share link is closed. This URL no longer opens the file.")
    if result == "permissionDenied":
        return SharePermission(
            "Current account cannot open this share (permissionDenied). "
            "Logging in again will not grant access."
        )
    if result in LOGIN_META_RESULTS:
        return _SessionExpired("WPS login is missing or invalid.")
    return None


def meta_gave_up(*, login: WpsError | None, permission: WpsError | None) -> WpsError:
    """Error when every share-meta URL failed. Login is only for an explicit login result."""
    if login is not None:
        return login
    if permission is not None:
        return permission
    return WpsError(
        "Failed to load share meta. The share API did not return the file. "
        "This is not a login failure."
    )


def _share_to_markdown_once(
    url: str,
    output_md: Path,
    *,
    auto_login: bool = True,
    max_depth: int = 0,
    visited: set[str] | None = None,
    keep_work: bool = False,
    outputs: dict[str, Path] | None = None,
    originals_dir: Path | None = None,
) -> dict:
    sid = extract_share_id(url)
    output_md = output_md.expanduser().resolve()
    output_md.parent.mkdir(parents=True, exist_ok=True)
    work = sess.make_work_dir(f"wps_{sid}", keep=keep_work, beside=output_md)
    try:
        result = _share_to_markdown_body(
            url,
            output_md,
            auto_login=auto_login,
            max_depth=max_depth,
            visited=visited,
            work=work,
            keep_work=keep_work,
            outputs=outputs,
            originals_dir=originals_dir,
        )
        if keep_work:
            result["work_dir"] = str(work)
        else:
            result.pop("otl_json", None)
        return result
    finally:
        sess.cleanup_work_dir(work, keep=keep_work)


def _share_to_markdown_body(
    url: str,
    output_md: Path,
    *,
    auto_login: bool = True,
    max_depth: int = 0,
    visited: set[str] | None = None,
    work: Path,
    keep_work: bool = False,
    outputs: dict[str, Path] | None = None,
    originals_dir: Path | None = None,
) -> dict:
    from playwright.sync_api import sync_playwright
    from otl_to_md import convert_file, iter_otl_video_attrs, load_otl

    sid = extract_share_id(url)
    seen = visited if visited is not None else set()
    seen.add(sid)
    output_map = outputs if outputs is not None else {}
    state = ensure_session(url, auto_login=auto_login)
    output_md = output_md.expanduser().resolve()
    output_md.parent.mkdir(parents=True, exist_ok=True)

    result: dict = {"url": url, "share_id": sid, "mode": None, "output": str(output_md)}
    nested_otl_path: Path | None = None

    def _close_quietly(b) -> None:
        try:
            b.close()
        except Exception:
            pass

    with sync_playwright() as p, contextlib.ExitStack() as stack:
        browser = p.chromium.launch(channel="chrome", headless=True)
        stack.callback(_close_quietly, browser)
        context = browser.new_context(storage_state=str(state))

        # --- link meta ---
        # Prefer 365 / www first: drive.kdocs.cn often hangs from some networks.
        # drive.wps.cn works well for plus.wps.cn media shares.
        meta = None
        resolved_sid = sid
        login_err: WpsError | None = None
        permission_err: WpsError | None = None
        for cand in share_id_candidates(url):
            meta_urls = [
                f"https://drive.wps.cn/api/v5/links/{cand}?review=true",
                f"https://365.kdocs.cn/3rd/drive/api/v5/links/{cand}",
                f"https://www.kdocs.cn/3rd/drive/api/v5/links/{cand}",
                f"https://drive.kdocs.cn/api/v5/links/{cand}",
            ]
            for mu in meta_urls:
                try:
                    r = context.request.get(
                        mu,
                        headers={
                            "Accept": "application/json",
                            "Referer": url,
                            "Origin": "https://365.kdocs.cn",
                        },
                        timeout=15000,
                    )
                except Exception:
                    continue
                try:
                    payload = r.json()
                except Exception:
                    payload = None
                if isinstance(payload, dict) and r.status == 200:
                    fi_try = payload.get("fileinfo") or {}
                    if fi_try.get("id") or fi_try.get("fname") or fi_try.get("name"):
                        meta = payload
                        resolved_sid = cand
                        break
                err = share_meta_error(payload)
                if isinstance(err, ShareClosed):
                    browser.close()
                    raise err
                if isinstance(err, _SessionExpired):
                    login_err = err
                elif isinstance(err, SharePermission):
                    permission_err = err
            if meta:
                break
        if not meta:
            browser.close()
            raise meta_gave_up(login=login_err, permission=permission_err)

        sid = resolved_sid
        result["share_id"] = sid
        seen.add(sid)
        open_url = viewer_share_url(sid)

        fi = meta.get("fileinfo") or {}
        file_id = str(fi.get("id") or "")
        group_id = str(fi.get("groupid") or "")
        fname = str(fi.get("fname") or fi.get("name") or sid)
        ftype = str(fi.get("ftype") or "")
        result.update(
            {
                "file_id": file_id,
                "group_id": group_id,
                "name": fname,
                "ftype": ftype,
            }
        )

        is_otl = fname.lower().endswith(".otl") or ftype.lower() in {"otl", "o", "outline"}
        is_media = is_media_filename(fname) or "/view/media/" in url.lower()
        is_pdf = is_pdf_share(fname, ftype=ftype)
        is_wpp = is_presentation_share(fname)
        is_word = is_word_share(fname)
        is_dbt = is_dbsheet_share(fname)
        is_sheet = is_spreadsheet_share(fname)
        is_diagram = is_wps_diagram_share(fname)
        is_board = is_wps_board_share(fname, ftype=ftype)

        # --- media / video share: Markdown card + cover (no Office body) ---
        if is_media and file_id and group_id:
            output_md = titled_output_md(output_md, fname, sid)
            result["output"] = str(output_md)

            assets_dir = output_md.parent / f"{output_md.stem}_assets"
            assets_dir.mkdir(parents=True, exist_ok=True)
            cover_rel = None
            stream_path = None
            download_blocked = True
            permission = str(
                (meta.get("user_permission") or (meta.get("linkinfo") or {}).get("link_permission") or "")
            )
            fsize = (meta.get("fileinfo") or {}).get("fsize")
            try:
                fsize_i = int(fsize) if fsize is not None else None
            except (TypeError, ValueError):
                fsize_i = None

            preview_urls = [
                f"https://api.wps.cn/office/v5/extensions/preview/groups/{group_id}/files/{file_id}/media/preview?preview_style=link",
                f"https://plus.wps.cn/office/v5/extensions/preview/groups/{group_id}/files/{file_id}/media/preview?preview_style=link",
            ]
            preview = None
            for pu in preview_urls:
                try:
                    pr = context.request.get(
                        pu,
                        headers={"Accept": "application/json", "Referer": url},
                        timeout=20000,
                    )
                except Exception:
                    continue
                if pr.status != 200:
                    continue
                try:
                    preview = pr.json()
                    break
                except Exception:
                    continue

            if isinstance(preview, dict):
                pdata = preview.get("data") if isinstance(preview.get("data"), dict) else preview
                if isinstance(pdata, dict):
                    stream_path = pdata.get("stream_path") or pdata.get("streamPath")
                    cover_url = pdata.get("video_cover") or pdata.get("videoCover")
                    if cover_url:
                        try:
                            cr = context.request.get(str(cover_url), timeout=30000)
                            if cr.status == 200:
                                body = cr.body()
                                ctype = (cr.headers.get("content-type") or "").lower()
                                ext = ".jpg"
                                if "png" in ctype:
                                    ext = ".png"
                                elif "webp" in ctype:
                                    ext = ".webp"
                                cover_name = f"cover{ext}"
                                (assets_dir / cover_name).write_bytes(body)
                                cover_rel = f"{assets_dir.name}/{cover_name}"
                                result["cover"] = str(assets_dir / cover_name)
                        except Exception as e:
                            result["cover_error"] = str(e)[:200]

            # Probe original download (usually denied for link shares)
            try:
                dr = context.request.get(
                    f"https://drive.wps.cn/api/v3/groups/{group_id}/files/{file_id}/download",
                    headers={"Accept": "application/json", "Referer": url},
                    timeout=15000,
                )
                if dr.status == 200:
                    download_blocked = False
                    result["download_probe"] = "ok"
                else:
                    try:
                        result["download_probe"] = dr.json()
                    except Exception:
                        result["download_probe"] = {"status": dr.status, "text": dr.text()[:200]}
            except Exception as e:
                result["download_probe"] = {"error": str(e)[:200]}

            preview_rel = None
            preview_bytes = None
            # Optional: remux HLS preview with ffmpeg when original download is blocked
            if stream_path and download_blocked and find_ffmpeg():
                try:
                    page = context.new_page()
                    page.goto(url, wait_until="domcontentloaded", timeout=90000)
                    page.wait_for_timeout(1500)
                    cookie_header = cookie_header_from_playwright(context.cookies())
                    page.close()
                except Exception as e:
                    cookie_header = ""
                    result["preview_cookie_error"] = str(e)[:200]
                if cookie_header:
                    mp4_path = assets_dir / "preview.mp4"
                    remux = remux_hls_with_ffmpeg(
                        str(stream_path),
                        mp4_path,
                        cookie_header=cookie_header,
                        referer=url,
                    )
                    result["preview_remux"] = {
                        k: v for k, v in remux.items() if k != "error" or not remux.get("ok")
                    }
                    if remux.get("ok"):
                        preview_rel = f"{assets_dir.name}/preview.mp4"
                        preview_bytes = int(remux["bytes"])
                    else:
                        result["preview_remux_error"] = str(remux.get("error") or "")[:500]
            elif stream_path and download_blocked and not find_ffmpeg():
                result["preview_remux"] = {"ok": False, "error": "ffmpeg not found"}

            title = share_title(fname, sid)
            md = build_media_markdown(
                title=title,
                source_url=url,
                fname=fname,
                fsize=fsize_i,
                cover_rel=cover_rel,
                stream_path=str(stream_path) if stream_path else None,
                download_blocked=download_blocked,
                permission=permission or None,
                preview_rel=preview_rel,
                preview_bytes=preview_bytes,
            )
            output_md.parent.mkdir(parents=True, exist_ok=True)
            output_md.write_text(md, encoding="utf-8")
            if stream_path:
                (work / "stream_path.txt").write_text(str(stream_path) + "\n", encoding="utf-8")
            result["mode"] = "media"
            result["stream_path"] = stream_path
            result["download_blocked"] = download_blocked
            result["preview_video"] = str(assets_dir / "preview.mp4") if preview_rel else None
            result["markdown_chars"] = len(md)
            result["assets_dir"] = (
                str(assets_dir) if (cover_rel or preview_rel) else None
            )
            browser.close()
            return result

        # --- try binary download for Office files ---
        downloaded: Path | None = None
        if file_id and group_id and not is_otl and not is_diagram and not is_board:
            dl_apis = [
                (
                    f"https://365.kdocs.cn/3rd/drive/api/v5/groups/{group_id}/files/{file_id}/download"
                    f"?isblocks=false&support_checksums=md5,sha1"
                ),
                (
                    f"https://www.kdocs.cn/3rd/drive/api/v5/groups/{group_id}/files/{file_id}/download"
                    f"?isblocks=false&support_checksums=md5,sha1"
                ),
                (
                    f"https://drive.kdocs.cn/api/v5/groups/{group_id}/files/{file_id}/download"
                    f"?isblocks=false&support_checksums=md5,sha1"
                ),
            ]
            for api in dl_apis:
                try:
                    r = context.request.get(
                        api,
                        headers={
                            "Accept": "application/json",
                            "Referer": url,
                            "Origin": "https://365.kdocs.cn",
                        },
                        timeout=15000,
                    )
                except Exception as e:
                    result["download_error"] = {"timeout_or_error": str(e)[:200]}
                    continue
                if r.status != 200:
                    # notAllowType / auth errors → fall through to OTL path
                    try:
                        err = r.json()
                    except Exception:
                        err = {"raw": r.text()[:200]}
                    result["download_error"] = err
                    continue
                payload = r.json()
                dl_url = (
                    payload.get("url")
                    or (payload.get("data") or {}).get("url")
                    or (payload.get("fileinfo") or {}).get("url")
                )
                if not dl_url:
                    continue
                try:
                    fr = context.request.get(dl_url, timeout=60000)
                except Exception:
                    continue
                if fr.status != 200:
                    continue
                data = fr.body()
                ext = detect_office_ext(data)
                if ext == "bin":
                    continue
                downloaded = work / f"{safe_stem(fname)}.{ext}"
                downloaded.write_bytes(data)
                break

        if downloaded and downloaded.is_file():
            output_md = titled_output_md(output_md, fname, sid)
            result["output"] = str(output_md)
            result["mode"] = "office"
            result["source_file"] = str(downloaded)
            if originals_dir is not None:
                dest_name = f"{output_md.stem}{downloaded.suffix}"
                result["original_file"] = str(
                    keep_downloaded_original(downloaded, originals_dir, dest_name=dest_name)
                )
            browser.close()
            stats = convert_office(downloaded, output_md)
            result["convert"] = stats
            return result

        # --- PDF web viewer (download denied) / OTL / online-only ---
        otl_bytes: dict[str, bytes | None] = {"data": None}
        images: list[tuple[str, str, bytes]] = []
        shapes_map: dict[str, dict] = {}

        page = context.new_page()

        def on_response(resp) -> None:
            u = resp.url
            ctype = resp.headers.get("content-type") or ""
            if resp.status != 200:
                return
            if "/attachment/shapes" in u:
                try:
                    merge_shapes_payload(resp.json(), shapes_map)
                except Exception:
                    pass
                return
            if "/open/otl" in u and "octet-stream" in ctype:
                try:
                    otl_bytes["data"] = resp.body()
                except Exception:
                    pass
                return
            if "image/" not in ctype:
                return
            if "weboffice-temporary" not in u and "ks3" not in u:
                return
            try:
                body = resp.body()
            except Exception:
                return
            if len(body) < 20000:
                return
            images.append((u, ctype, body))

        page.on("response", on_response)
        # WPS weboffice keeps websockets/polling alive — networkidle often never settles.
        page.goto(open_url, wait_until="domcontentloaded", timeout=120000)
        try:
            page.wait_for_load_state("load", timeout=30000)
        except Exception:
            pass
        page.wait_for_timeout(4000)

        # Fallback: read __WPSENV__ and confirm office type
        try:
            env = page.evaluate("() => window.__WPSENV__")
            if isinstance(env, dict):
                result["office_type"] = env.get("office_type")
                fobj = ((env.get("file_info") or {}).get("file")) or {}
                if fobj.get("name") and not fname:
                    fname = str(fobj["name"])
                if not is_pdf:
                    is_pdf = is_pdf_share(
                        fname,
                        office_type=str(env.get("office_type") or ""),
                        ftype=ftype,
                    )
                is_wpp = is_wpp or is_presentation_share(
                    fname, office_type=str(env.get("office_type") or "")
                )
                is_word = is_word or is_word_share(
                    fname, office_type=str(env.get("office_type") or "")
                )
                is_dbt = is_dbt or is_dbsheet_share(
                    fname, office_type=str(env.get("office_type") or "")
                )
                is_sheet = is_sheet or is_spreadsheet_share(
                    fname, office_type=str(env.get("office_type") or "")
                )
                is_diagram = is_diagram or is_wps_diagram_share(
                    fname, office_type=str(env.get("office_type") or "")
                )
                is_board = is_board or is_wps_board_share(
                    fname,
                    office_type=str(env.get("office_type") or ""),
                    ftype=ftype,
                )
        except Exception:
            pass

        # PDF shares often deny original download; capture the web viewer pages.
        pdf_ready = False
        if is_pdf or page.locator(PDF_PAGE_SEL).count() > 0:
            try:
                page.wait_for_selector(PDF_PAGE_SEL, timeout=15000)
                pdf_ready = True
            except Exception:
                pdf_ready = False
        if pdf_ready:
            output_md = titled_output_md(output_md, fname, sid)
            result["output"] = str(output_md)
            assets_dir = output_md.parent / f"{output_md.stem}_assets"
            page_files = capture_pdf_preview_pages(page, assets_dir)
            browser.close()
            if not page_files:
                raise WpsError(
                    "Could not capture PDF preview pages. "
                    "Re-run wps_login.py, or export the file from the WPS UI and run convert.py."
                )
            stats = write_pdf_preview_markdown(
                title=share_title(fname, sid),
                source_url=url,
                output_md=output_md,
                page_files=page_files,
            )
            result["mode"] = "pdf-preview"
            result["convert"] = stats
            result["pages"] = stats.get("pages")
            result["assets_dir"] = stats.get("assets_dir")
            result["markdown_chars"] = stats.get("markdown_chars")
            return result

        # Whiteboard (.kw / office_type=b) also uses .slide-uil-view — capture before PPT.
        is_board = is_board or _page_has_whiteboard(page)
        board_ready = False
        if is_board or _page_has_whiteboard(page):
            try:
                page.wait_for_selector(BOARD_VIEW_SEL, timeout=15000)
                board_ready = True
            except Exception:
                board_ready = False
        if board_ready:
            output_md = titled_output_md(output_md, fname, sid)
            result["output"] = str(output_md)
            assets_dir = output_md.parent / f"{output_md.stem}_assets"
            captured = capture_board_preview_pages(page, assets_dir)
            if not captured:
                try:
                    browser.close()
                except Exception:
                    pass
                raise WpsError(
                    "Could not capture the whiteboard canvas. "
                    "Re-run wps_login.py, or export PNG from the WPS UI and run convert.py."
                )
            page_files = [p for p, _ in captured]
            headings = [name for _, name in captured]
            stats = write_pdf_preview_markdown(
                title=share_title(fname, sid),
                source_url=url,
                output_md=output_md,
                page_files=page_files,
                kind="whiteboard",
                headings=headings,
                ocr=False,
            )
            try:
                browser.close()
            except Exception:
                pass
            result["mode"] = "board-preview"
            result["convert"] = stats
            result["pages"] = stats.get("pages")
            result["views"] = headings
            result["assets_dir"] = stats.get("assets_dir")
            result["markdown_chars"] = stats.get("markdown_chars")
            return result

        if is_board:
            browser.close()
            raise WpsError(
                "Could not load the whiteboard web viewer. "
                "Re-run wps_login.py, or export PNG from the WPS UI and run convert.py."
            )

        # Presentation shares often deny original download; screenshot each slide.
        wpp_ready = False
        if (is_wpp or page.locator(WPP_SLIDE_SEL).count() > 0) and not is_board:
            try:
                page.wait_for_selector(WPP_SLIDE_SEL, timeout=15000)
                wpp_ready = True
            except Exception:
                wpp_ready = False
        if wpp_ready:
            output_md = titled_output_md(output_md, fname, sid)
            result["output"] = str(output_md)
            assets_dir = output_md.parent / f"{output_md.stem}_assets"
            page_files = capture_wpp_preview_pages(page, assets_dir)
            browser.close()
            if not page_files:
                raise WpsError(
                    "Could not capture presentation slides. "
                    "Re-run wps_login.py, or export the .pptx from the WPS UI and run convert.py."
                )
            stats = write_pdf_preview_markdown(
                title=share_title(fname, sid),
                source_url=url,
                output_md=output_md,
                page_files=page_files,
                kind="presentation",
                ocr=False,
            )
            result["mode"] = "wpp-preview"
            result["convert"] = stats
            result["pages"] = stats.get("pages")
            result["assets_dir"] = stats.get("assets_dir")
            result["markdown_chars"] = stats.get("markdown_chars")
            return result

        # Flowchart / mind map: ProcessOn iframe; screenshot each canvas tab.
        is_diagram = is_diagram or _page_has_processon_iframe(page)
        diagram_ready = False
        if is_diagram or page.locator(PO_IFRAME_SEL).count() > 0:
            try:
                page.wait_for_selector(PO_IFRAME_SEL, timeout=15000)
                diagram_ready = _processon_frame(page) is not None or _page_has_processon_iframe(
                    page
                )
            except Exception:
                diagram_ready = False
        if diagram_ready:
            output_md = titled_output_md(output_md, fname, sid)
            result["output"] = str(output_md)
            assets_dir = output_md.parent / f"{output_md.stem}_assets"
            captured = capture_diagram_preview_pages(page, assets_dir)
            kind = _diagram_kind(fname, _processon_frame(page))
            if not captured:
                try:
                    browser.close()
                except Exception:
                    pass
                raise WpsError(
                    "Could not capture flowchart/mind-map canvases. "
                    "Re-run wps_login.py, or export PNG from the WPS UI and run convert.py."
                )
            page_files = [p for p, _ in captured]
            headings = [name for _, name in captured]
            stats = write_pdf_preview_markdown(
                title=share_title(fname, sid),
                source_url=url,
                output_md=output_md,
                page_files=page_files,
                kind=kind,
                headings=headings,
                ocr=False,
            )
            try:
                browser.close()
            except Exception:
                pass
            result["mode"] = "diagram-preview"
            result["diagram_kind"] = kind
            result["convert"] = stats
            result["pages"] = stats.get("pages")
            result["views"] = headings
            result["assets_dir"] = stats.get("assets_dir")
            result["markdown_chars"] = stats.get("markdown_chars")
            return result

        if is_diagram:
            browser.close()
            raise WpsError(
                "Could not load the flowchart/mind-map web viewer. "
                "Re-run wps_login.py, or export PNG from the WPS UI and run convert.py."
            )

        # Dbsheet shares deny original download (notAllowType); screenshot each view.
        dbt_ready = False
        if is_dbt:
            try:
                page.wait_for_selector(
                    f"{DB_VIEW_SEL}, {DB_SHEET_ITEM_SEL}", timeout=15000
                )
                dbt_ready = True
            except Exception:
                dbt_ready = False
        if dbt_ready:
            output_md = titled_output_md(output_md, fname, sid)
            result["output"] = str(output_md)
            assets_dir = output_md.parent / f"{output_md.stem}_assets"
            captured = capture_dbsheet_preview_pages(page, assets_dir)
            browser.close()
            if not captured:
                raise WpsError(
                    "Could not capture dbsheet views. "
                    "Re-run wps_login.py, or export from the WPS UI and run convert.py."
                )
            page_files = [p for p, _ in captured]
            headings = [name for _, name in captured]
            stats = write_pdf_preview_markdown(
                title=share_title(fname, sid),
                source_url=url,
                output_md=output_md,
                page_files=page_files,
                kind="dbsheet",
                headings=headings,
            )
            result["mode"] = "dbt-preview"
            result["convert"] = stats
            result["pages"] = stats.get("pages")
            result["views"] = headings
            result["assets_dir"] = stats.get("assets_dir")
            result["markdown_chars"] = stats.get("markdown_chars")
            return result

        if is_dbt:
            browser.close()
            raise WpsError(
                "Could not load the dbsheet web viewer. "
                "Re-run wps_login.py, or export from the WPS UI and run convert.py."
            )

        # Spreadsheet / ksheet: download often ErrForbidDownloadLinkFile; screenshot each tab.
        sheet_ready = False
        if is_sheet or page.locator(ET_GRID_SEL).count() > 0:
            try:
                page.wait_for_selector(f"{ET_GRID_SEL}, {ET_SHEET_ITEM_SEL}", timeout=15000)
                sheet_ready = page.locator(ET_GRID_SEL).count() > 0
            except Exception:
                sheet_ready = False
        if sheet_ready:
            output_md = titled_output_md(output_md, fname, sid)
            result["output"] = str(output_md)
            assets_dir = output_md.parent / f"{output_md.stem}_assets"
            captured = capture_spreadsheet_preview_pages(page, assets_dir)
            browser.close()
            if not captured:
                raise WpsError(
                    "Could not capture spreadsheet sheets. "
                    "Re-run wps_login.py, or export the .xlsx from the WPS UI and run convert.py."
                )
            page_files = [p for p, _ in captured]
            headings = [name for _, name in captured]
            stats = write_pdf_preview_markdown(
                title=share_title(fname, sid),
                source_url=url,
                output_md=output_md,
                page_files=page_files,
                kind="spreadsheet",
                headings=headings,
            )
            result["mode"] = "et-preview"
            result["convert"] = stats
            result["pages"] = stats.get("pages")
            result["sheets"] = headings
            result["assets_dir"] = stats.get("assets_dir")
            result["markdown_chars"] = stats.get("markdown_chars")
            return result

        if is_sheet:
            browser.close()
            raise WpsError(
                "Could not load the spreadsheet web viewer. "
                "Re-run wps_login.py, or export the .xlsx from the WPS UI and run convert.py."
            )

        # Word / writer: download often ErrForbidDownloadLinkFile; screenshot each page.
        word_ready = False
        if is_word or page.locator(WORD_PAGE_SEL).count() > 0:
            try:
                page.wait_for_selector(WORD_PAGE_SEL, timeout=15000)
                word_ready = page.locator(WORD_PAGE_SEL).count() > 0
            except Exception:
                word_ready = False
        if word_ready:
            output_md = titled_output_md(output_md, fname, sid)
            result["output"] = str(output_md)
            from wps_word_model import (
                capture_loose_word_pictures,
                capture_word_figures,
                extract_word_model,
                figure_captions_from_paras,
                write_word_model_markdown,
            )

            model = extract_word_model(page)
            if model:
                assets_dir = output_md.parent / f"{output_md.stem}_assets"
                captions = figure_captions_from_paras(list(model.get("paras") or []))
                figures = (
                    capture_word_figures(page, assets_dir, captions) if captions else {}
                )
                loose_images = capture_loose_word_pictures(page, assets_dir, model)
                browser.close()
                stats = write_word_model_markdown(
                    title=share_title(fname, sid),
                    source_url=url,
                    output_md=output_md,
                    model=model,
                    figures=figures,
                    loose_images=loose_images,
                )
                result["mode"] = "word-model"
                result["convert"] = stats
                result["paragraphs"] = stats.get("paragraphs")
                result["markdown_chars"] = stats.get("markdown_chars")
                result["assets_dir"] = stats.get("assets_dir")
                result["images"] = stats.get("images")
                return result
            assets_dir = output_md.parent / f"{output_md.stem}_assets"
            page_files = capture_word_preview_pages(page, assets_dir)
            browser.close()
            if not page_files:
                raise WpsError(
                    "Could not capture Word preview pages. "
                    "Re-run wps_login.py, or export the .docx from the WPS UI and run convert.py."
                )
            stats = write_pdf_preview_markdown(
                title=share_title(fname, sid),
                source_url=url,
                output_md=output_md,
                page_files=page_files,
                kind="word",
            )
            result["mode"] = "word-preview"
            result["convert"] = stats
            result["pages"] = stats.get("pages")
            result["assets_dir"] = stats.get("assets_dir")
            result["markdown_chars"] = stats.get("markdown_chars")
            return result

        if is_word:
            browser.close()
            raise WpsError(
                "Could not load the Word web viewer. "
                "Re-run wps_login.py, or export the .docx from the WPS UI and run convert.py."
            )

        # OTL path: scroll to lazy-load CDN images / shapes.
        try:
            page.mouse.wheel(0, 2500)
            page.wait_for_timeout(2500)
        except Exception:
            pass

        data = otl_bytes["data"]
        if not data:
            browser.close()
            raise WpsError(
                "Could not capture open/otl content. "
                "Session may lack permission, or the doc type is unsupported. "
                "Export manually from WPS UI and run convert.py."
            )

        stem = safe_stem(fname or sid)
        otl_path = work / f"{stem}.otl.json"
        try:
            parsed = json.loads(data.decode("utf-8"))
            otl_path.write_text(json.dumps(parsed, ensure_ascii=False), encoding="utf-8")
        except Exception:
            otl_path.write_bytes(data)
            parsed = json.loads(otl_path.read_text(encoding="utf-8"))

        pictures = iter_otl_pictures(parsed)
        cdn_ordered = match_images_to_pictures(pictures, images)

        shaped: list[tuple[str, bytes] | None] | None = None
        if pictures:
            # Always try shapes `raw` so architecture diagrams can beat CDN previews.
            scroll_until_shapes(page, pictures, shapes_map)
            shaped = fetch_images_by_source_keys(
                context, pictures, shapes_map, referer=url
            )
            if any(x is None for x in shaped):
                scroll_until_shapes(page, pictures, shapes_map, max_rounds=40)
                shaped = fetch_images_by_source_keys(
                    context, pictures, shapes_map, referer=url
                )
            result["shapes_keys"] = len(shapes_map)
            result["shapes_downloaded"] = sum(1 for x in shaped if x is not None)

        output_md = titled_output_md(output_md, fname, sid)
        result["output"] = str(output_md)
        assets_dir = output_md.parent / f"{output_md.stem}_assets"
        assets_dir.mkdir(parents=True, exist_ok=True)
        sess.clear_generated_assets(assets_dir, patterns=("image_*", "video_*"))

        videos = iter_otl_video_attrs(parsed)
        video_map: dict[str, str] = {}
        video_preview: set[str] = set()
        video_errors: list[str] = []
        if videos:
            try:
                cookie_header = cookie_header_from_playwright(context.cookies())
            except Exception:
                cookie_header = ""
            video_map, video_preview, video_errors = download_otl_videos(
                context,
                videos,
                file_id=file_id,
                link_id=sid,
                referer=url,
                assets_dir=assets_dir,
                cookie_header=cookie_header,
            )

        browser.close()

        aligned, order_name = fill_images_cdn_or_shapes(pictures, cdn_ordered, shaped)

        image_files: list[Path | None] = []
        saved = 0
        for i, slot in enumerate(aligned, 1):
            if slot is None:
                image_files.append(None)
                continue
            ext, body = slot
            name = f"image_{i:03d}.{ext}"
            dest = assets_dir / name
            dest.write_bytes(body)
            image_files.append(dest)
            saved += 1

        stats = convert_file(
            otl_path,
            output_md,
            assets_dir=assets_dir,
            image_files=image_files,
            source_url=url,
            video_map=video_map,
            video_preview_keys=video_preview,
        )
        result["mode"] = "otl"
        result["otl_json"] = str(otl_path)
        result["pictures_in_otl"] = len(pictures)
        result["images"] = saved
        result["videos_in_otl"] = len(videos)
        result["videos_saved"] = len({name for name in video_map.values() if name})
        if video_errors:
            result["video_errors"] = video_errors
        result["image_order"] = order_name
        result["convert"] = stats
        if max_depth > 0:
            nested_otl_path = otl_path

    if output_md.is_file():
        output_map[sid] = output_md
    if nested_otl_path is not None:
        result["nested"] = expand_nested_otl_documents(
            load_otl(nested_otl_path),
            output_md,
            max_depth=max_depth,
            visited=seen,
            auto_login=False,
            keep_work=keep_work,
            outputs=output_map,
        )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Convert WPS/kdocs share link to Markdown.")
    parser.add_argument("url", help="Share URL (kdocs.cn / 365.kdocs.cn)")
    parser.add_argument("-o", "--output", type=Path, required=True, help="Output .md path")
    parser.add_argument(
        "--no-login",
        action="store_true",
        help="Do not open Chrome if the WPS session is missing or expired",
    )
    parser.add_argument(
        "--recursive",
        action="store_true",
        help="Convert nested OTL file cards one level (same as --max-depth 1)",
    )
    parser.add_argument(
        "--max-depth",
        type=int,
        default=None,
        metavar="N",
        help="Nested OTL conversion depth (0=links only; default 0, or 1 with --recursive)",
    )
    parser.add_argument(
        "--keep-work",
        action="store_true",
        help="Keep .doc2md_work_* next to the Markdown (OTL JSON / stream URLs). Default: temp dir, deleted after convert.",
    )
    args = parser.parse_args(argv)

    # Allow importing sibling modules
    sys.path.insert(0, str(SCRIPTS))

    try:
        depth = resolve_nested_depth(recursive=args.recursive, max_depth=args.max_depth)
        warn_if_nested_depth(depth)
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    try:
        result = share_to_markdown(
            args.url,
            args.output,
            auto_login=not args.no_login,
            max_depth=depth,
            keep_work=args.keep_work,
        )
    except WpsError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        print(
            f"ERROR: Unexpected failure: {e}\n"
            "Re-run wps_login.py, or export the file manually and use convert.py.",
            file=sys.stderr,
        )
        return 1

    print("OK")
    for k, v in result.items():
        if k == "convert" and isinstance(v, dict):
            for ck, cv in v.items():
                print(f"convert.{ck}: {cv}")
        elif k == "nested" and isinstance(v, list):
            print(f"nested: {len(v)}")
            for i, item in enumerate(v, 1):
                print(f"nested.{i}: {item}")
        else:
            print(f"{k}: {v}")
    written = Path(str(result.get("output") or args.output))
    if written.is_file():
        from calibrate import emit_calibration

        emit_calibration(written, result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
