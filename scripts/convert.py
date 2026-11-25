#!/usr/bin/env python3
"""Convert documents to Markdown with images extracted to a local assets folder.

Usage:
  convert.py <input_file> [-o OUTPUT.md] [--assets-dir DIR]

Images embedded as data URIs are decoded and saved under <stem>_assets/.
For PDF, markitdown drops images; PyMuPDF extracts them per page and appends
markdown image links after each page's content.
For PPTX, each slide becomes speaker notes (or theme text) + one
full-slide screenshot, headed 第一页 / 第二页 (office2pdf → PDF → PNG).
For xlsx / ksheet, DISPIMG cell pictures are copied from xl/media.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import session as sess
from datauri import _ext_for_mime, extract_data_uris


def extract_pdf_images(pdf_path: Path, assets_dir: Path, rel_prefix: str) -> list[tuple[int, list[str]]]:
    """Return list of (1-based page_number, [relative image paths])."""
    import fitz  # PyMuPDF

    assets_dir.mkdir(parents=True, exist_ok=True)
    doc = fitz.open(pdf_path)
    results: list[tuple[int, list[str]]] = []
    global_idx = 0
    for page_index in range(len(doc)):
        page = doc[page_index]
        refs: list[str] = []
        for img in page.get_images(full=True):
            xref = img[0]
            try:
                extracted = doc.extract_image(xref)
            except Exception:
                continue
            ext = extracted.get("ext", "png")
            global_idx += 1
            filename = f"pdf_p{page_index + 1:03d}_{global_idx:03d}.{ext}"
            (assets_dir / filename).write_bytes(extracted["image"])
            refs.append(f"{rel_prefix}/{filename}")
        if refs:
            results.append((page_index + 1, refs))
    doc.close()
    return results


def inject_pdf_images(markdown: str, page_images: list[tuple[int, list[str]]]) -> str:
    """Append per-page image blocks. markitdown PDF output is usually continuous text;
    we append a dedicated section so images are not lost.
    """
    if not page_images:
        return markdown

    note = (
        "\n\n---\n\n"
        "> **Note:** PDF embedded images were extracted with PyMuPDF and grouped by page "
        "(approximate placement, not pixel-perfect original layout).\n"
    )
    blocks: list[str] = []
    for page_no, refs in page_images:
        lines = [f"\n### Page {page_no} images\n"]
        for i, rel in enumerate(refs, 1):
            lines.append(f"![Page {page_no} image {i}]({rel})")
        blocks.append("\n".join(lines))
    return markdown.rstrip() + note + "\n".join(blocks) + "\n"


def analyze_pdf_pages(pdf_path: Path, *, min_chars: int = 10) -> list[tuple[int, int]]:
    """Return [(page_no, text_len), ...] for every page. Used to detect scanned pages."""
    import fitz

    doc = fitz.open(pdf_path)
    out: list[tuple[int, int]] = []
    for i in range(len(doc)):
        out.append((i + 1, len(doc[i].get_text("text").strip())))
    doc.close()
    return out


def ocr_pdf_pages(
    pdf_path: Path,
    pages: list[int],
    assets_dir: Path,
    rel_prefix: str,
    *,
    dpi: int = 200,
) -> list[tuple[int, str, str, str]]:
    """Render given 1-based page numbers to PNG and OCR them.

    Returns list of (page_no, image_rel, ocr_text, engine_name).
    """
    import fitz

    assets_dir.mkdir(parents=True, exist_ok=True)
    doc = fitz.open(pdf_path)
    zoom = dpi / 72.0
    matrix = fitz.Matrix(zoom, zoom)
    out: list[tuple[int, str, str, str]] = []
    for pn in pages:
        if pn < 1 or pn > len(doc):
            continue
        page = doc[pn - 1]
        pix = page.get_pixmap(matrix=matrix, alpha=False)
        filename = f"pdf_page_{pn:03d}.png"
        pix.save(str(assets_dir / filename))
        rel = f"{rel_prefix}/{filename}"
        ocr, engine = ocr_image_text(assets_dir / filename)
        out.append((pn, rel, ocr, engine))
    doc.close()
    return out


def build_scan_markdown(
    title: str, scan_pages: list[tuple[int, str, str, str]]
) -> str:
    """Build Markdown body for a fully-scanned PDF: per-page image + OCR text."""
    parts: list[str] = [f"# {title}\n"]
    parts.append(
        "> **Note:** 该 PDF 为扫描件 / 图片型文档，文字由页面渲染 + OCR 提取，"
        "版面可能与原稿有差异，以页面图片为准。\n"
    )
    for page_no, rel, ocr, engine in scan_pages:
        parts.append(f"## Page {page_no}\n")
        parts.append(f"![Page {page_no}]({rel})\n")
        if ocr:
            parts.append(f"**OCR 文本（引擎: {engine}）**\n")
            parts.append(ocr + "\n")
        parts.append("")
    return "\n".join(parts).strip() + "\n"


def inject_pdf_scan_ocr(
    markdown: str, scan_pages: list[tuple[int, str, str, str]]
) -> str:
    """Append an OCR section for sparse/scanned pages in an otherwise text PDF."""
    if not scan_pages:
        return markdown
    note = (
        "\n\n---\n\n"
        "> **Note:** 以下页面文字稀少（疑似扫描页），已渲染并 OCR 补充文本。\n"
    )
    blocks: list[str] = []
    for page_no, rel, ocr, engine in scan_pages:
        lines = [f"\n### Page {page_no} (scanned)\n", f"![Page {page_no}]({rel})\n"]
        if ocr:
            lines.append(f"**OCR 文本（引擎: {engine}）**\n")
            lines.append(ocr + "\n")
        blocks.append("\n".join(lines))
    return markdown.rstrip() + note + "\n".join(blocks) + "\n"


MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
SLIDE_SPLIT_RE = re.compile(r"<!--\s*Slide number:\s*(\d+)\s*-->", re.IGNORECASE)
SLIDE_NOTES_RE = re.compile(r"^###\s*Notes:?\s*$", re.IGNORECASE | re.MULTILINE)
_CN_DIGITS = "零一二三四五六七八九"


def cn_int(n: int) -> str:
    """1 → 一, 15 → 十五, 21 → 二十一."""
    if n < 0:
        return str(n)
    if n < 10:
        return _CN_DIGITS[n]
    if n == 10:
        return "十"
    if n < 20:
        return "十" + _CN_DIGITS[n - 10]
    if n < 100:
        tens, ones = divmod(n, 10)
        head = _CN_DIGITS[tens] + "十"
        return head if ones == 0 else head + _CN_DIGITS[ones]
    return str(n)


def cn_page_heading(n: int) -> str:
    return f"第{cn_int(n)}页"


def split_slide_theme_and_notes(body: str) -> tuple[str, str]:
    """Split markitdown slide body into (theme text, speaker notes)."""
    text = (body or "").strip()
    if not text:
        return "", ""
    match = SLIDE_NOTES_RE.search(text)
    if not match:
        return text, ""
    theme = text[: match.start()].strip()
    notes = text[match.end() :].strip()
    return theme, notes


def format_pptx_slides_markdown(texts: list[str], slide_refs: list[str]) -> str:
    """One section per page: speaker notes (or theme text) + that slide's image."""
    n = max(len(texts), len(slide_refs), 0)
    blocks: list[str] = [
        "> **Note:** PPTX is exported as per-page speaker notes + full-slide screenshots "
        "(via office2pdf; not individual icons).\n"
    ]
    for i in range(n):
        title = cn_page_heading(i + 1)
        raw = texts[i].strip() if i < len(texts) else ""
        theme, notes = split_slide_theme_and_notes(raw)
        body = notes or theme
        blocks.append(f"## {title}\n")
        if body:
            blocks.append(body + "\n")
        if i < len(slide_refs):
            blocks.append(f"![{title}]({slide_refs[i]})\n")
        blocks.append("")
    return "\n".join(blocks).strip() + "\n"


def pptx_to_pdf(pptx_path: Path, out_dir: Path) -> Path:
    """Convert PPTX to PDF via pure-Python office2pdf (no helper binaries)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / "_slides_preview.pdf"
    hint = "Install the Python package: pip install office2pdf-python"
    try:
        from office2pdf import Format, convert_bytes

        result = convert_bytes(pptx_path.read_bytes(), Format.PPTX)
        dest.write_bytes(result.pdf)
        return dest
    except ImportError as e:
        raise RuntimeError(f"No PPTX→PDF backend available.\n{hint}") from e
    except Exception as e:
        raise RuntimeError(f"PPTX→PDF via office2pdf failed: {e}\n{hint}") from e


def render_pdf_pages(
    pdf_path: Path, assets_dir: Path, rel_prefix: str, *, dpi: int = 144, clear: bool = True
) -> list[str]:
    """Render each PDF page to PNG. Returns relative markdown paths in page order."""
    import fitz

    assets_dir.mkdir(parents=True, exist_ok=True)
    if clear:
        sess.clear_generated_assets(assets_dir, patterns=("slide_*.png",))

    doc = fitz.open(pdf_path)
    zoom = dpi / 72.0
    matrix = fitz.Matrix(zoom, zoom)
    refs: list[str] = []
    for i in range(len(doc)):
        page = doc[i]
        pix = page.get_pixmap(matrix=matrix, alpha=False)
        filename = f"slide_{i + 1:03d}.png"
        pix.save(str(assets_dir / filename))
        refs.append(f"{rel_prefix}/{filename}")
    doc.close()
    return refs


def extract_slide_texts(pptx_path: Path) -> list[str]:
    """Get thematic text per slide via markitdown, stripping per-shape image placeholders."""
    from markitdown import MarkItDown

    raw = MarkItDown().convert(str(pptx_path), keep_data_uris=False).text_content or ""
    parts = SLIDE_SPLIT_RE.split(raw)
    # parts: [preamble, num1, body1, num2, body2, ...]
    slides: dict[int, str] = {}
    if len(parts) >= 3:
        for i in range(1, len(parts), 2):
            try:
                num = int(parts[i])
            except ValueError:
                continue
            body = parts[i + 1] if i + 1 < len(parts) else ""
            # Drop markitdown's fake image placeholders and empty noise
            body = MD_IMAGE_RE.sub("", body)
            body = re.sub(r"\n{3,}", "\n\n", body).strip()
            # Drop lonely "### Notes:" with no content
            if re.fullmatch(r"### Notes:\s*", body):
                body = ""
            body = re.sub(r"\n### Notes:\s*$", "", body).strip()
            slides[num] = body
    if slides:
        max_n = max(slides)
        return [slides.get(i, "") for i in range(1, max_n + 1)]

    # Fallback: whole deck as one text block
    text = MD_IMAGE_RE.sub("", raw)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return [text] if text else [""]


def convert_pptx_as_slides(
    pptx_path: Path, assets_dir: Path, rel_prefix: str, *, dpi: int = 144, clear: bool = True
) -> tuple[str, int]:
    """Build Markdown: per-page speaker notes + one full-slide screenshot.

    Does NOT extract individual icons/pictures from the deck.
    """
    import tempfile

    texts = extract_slide_texts(pptx_path)
    if clear:
        sess.clear_generated_assets(assets_dir, patterns=("image_*", "slide_*"))

    with tempfile.TemporaryDirectory(prefix="doc2md_pptx_render_") as tmp:
        pdf = pptx_to_pdf(pptx_path, Path(tmp))
        slide_refs = render_pdf_pages(pdf, assets_dir, rel_prefix, dpi=dpi, clear=False)

    return format_pptx_slides_markdown(texts, slide_refs), len(slide_refs)


IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
LEGACY_OFFICE_SUFFIXES = {".doc", ".dot", ".wps", ".xls", ".xlt", ".ppt", ".pps"}
_OLE_MAGIC = b"\xd0\xcf\x11\xe0"
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _sort_ocr_lines(items: list) -> list[str]:
    """Sort RapidOCR boxes top-to-bottom, left-to-right; return text lines."""
    rows: list[tuple[float, float, str]] = []
    for item in items:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        box, text = item[0], item[1]
        if not text or not isinstance(box, (list, tuple)) or len(box) < 2:
            continue
        try:
            ys = [p[1] for p in box]
            xs = [p[0] for p in box]
            y = sum(ys) / len(ys)
            x = min(xs)
        except Exception:
            y, x = 0.0, 0.0
        rows.append((y, x, str(text).strip()))
    rows.sort(key=lambda t: (round(t[0] / 12) * 12, t[1]))  # cluster nearby rows
    return [t[2] for t in rows if t[2]]


def ocr_image_text(image_path: Path) -> tuple[str, str]:
    """OCR image text. Returns (text, engine_name). RapidOCR only (no helper binaries)."""
    try:
        from rapidocr_onnxruntime import RapidOCR

        engine = RapidOCR()
        result, _elapse = engine(str(image_path))
        if result:
            lines = _sort_ocr_lines(result)
            if lines:
                return "\n".join(lines), "rapidocr"
    except ImportError:
        pass
    except Exception:
        pass
    return "", "none"


def convert_image_file(
    image_path: Path, assets_dir: Path, rel_prefix: str, *, title: str | None = None, clear: bool = True
) -> tuple[str, int]:
    """Keep the original image in assets and OCR text into Markdown."""
    import shutil

    assets_dir.mkdir(parents=True, exist_ok=True)
    if clear:
        sess.clear_generated_assets(assets_dir, patterns=("image_*",))

    ext = image_path.suffix.lower().lstrip(".") or "png"
    if ext == "jpeg":
        ext = "jpg"
    dest_name = f"image_001.{ext}"
    dest = assets_dir / dest_name
    shutil.copy2(image_path, dest)

    heading = title or image_path.stem
    ocr, engine = ocr_image_text(image_path)
    parts = [
        f"# {heading}\n",
        f"![{heading}]({rel_prefix}/{dest_name})\n",
    ]
    if ocr:
        parts.append(f"## OCR 文本（引擎: {engine}）\n")
        parts.append(ocr + "\n")
    else:
        parts.append(
            "> **Note:** 未提取到 OCR 文本。可安装 `rapidocr-onnxruntime`（推荐，中文更好）。\n"
        )
    return "\n".join(parts).strip() + "\n", 1


def ooxml_package_kind(path: Path) -> str | None:
    """Return pptx / docx / xlsx when a file is an Office zip, whatever the suffix is."""
    import zipfile

    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
    except Exception:
        return None
    if any(name.startswith("ppt/") for name in names):
        return "pptx"
    if any(name.startswith("word/") for name in names):
        return "docx"
    if any(name.startswith("xl/") for name in names):
        return "xlsx"
    return None


def _copy_with_suffix(src: Path, suffix: str) -> tuple[Path, tempfile.TemporaryDirectory[str]]:
    holder = tempfile.TemporaryDirectory(prefix="doc2md_ooxml_")
    dest = Path(holder.name) / f"{src.stem}{suffix}"
    dest.write_bytes(src.read_bytes())
    return dest, holder


def extract_ole_embedded_images(
    data: bytes, assets_dir: Path, rel_prefix: str
) -> list[str]:
    """Pull PNG/JPEG blobs out of a legacy OLE Office file."""
    if not data.startswith(_OLE_MAGIC):
        return []
    blobs: list[tuple[str, bytes]] = []
    seen: set[str] = set()

    def keep(ext: str, blob: bytes) -> None:
        if len(blob) < 800 or len(blob) > 15_000_000:
            return
        digest = hashlib.sha256(blob).hexdigest()
        if digest in seen:
            return
        seen.add(digest)
        blobs.append((ext, blob))

    start = 0
    while len(blobs) < 40:
        i = data.find(_PNG_MAGIC, start)
        if i < 0:
            break
        end = data.find(b"IEND", i + 8)
        start = i + 8
        if end < 0:
            continue
        keep("png", data[i : end + 8])

    start = 0
    while len(blobs) < 40:
        i = data.find(b"\xff\xd8\xff", start)
        if i < 0:
            break
        end = data.find(b"\xff\xd9", i + 3)
        start = i + 3
        if end < 0:
            break
        keep("jpg", data[i : end + 2])

    if not blobs:
        return []
    assets_dir.mkdir(parents=True, exist_ok=True)
    rels: list[str] = []
    for n, (ext, blob) in enumerate(blobs, start=1):
        filename = f"image_ole_{n:03d}.{ext}"
        (assets_dir / filename).write_bytes(blob)
        rels.append(f"{rel_prefix}/{filename}")
    return rels


def convert(
    input_path: Path,
    output_path: Path,
    assets_dir: Path | None = None,
    *,
    force_clean: bool = False,
) -> dict:
    if not input_path.is_file():
        raise FileNotFoundError(f"Input not found: {input_path}")

    # WPS intelligent-document JSON (from wps_download / open/otl)
    name_l = input_path.name.lower()
    if name_l.endswith(".otl.json") or name_l.endswith(".otl") or (
        input_path.suffix.lower() == ".json"
        and '"schemaVersion"' in input_path.read_text(encoding="utf-8", errors="ignore")[:2000]
    ):
        from otl_to_md import convert_file

        return convert_file(input_path, output_path, assets_dir=assets_dir)

    from markitdown import MarkItDown

    output_path.parent.mkdir(parents=True, exist_ok=True)
    stem = output_path.stem
    default_assets = output_path.parent / f"{stem}_assets"
    if assets_dir is None:
        assets_dir = default_assets
    do_clear = sess.should_clear_generated_assets(
        assets_dir, default_dir=default_assets, force=force_clean
    )
    if do_clear:
        sess.clear_generated_assets(assets_dir)
    # Relative path from markdown file to assets (POSIX style for markdown)
    try:
        rel_prefix = assets_dir.resolve().relative_to(output_path.parent.resolve()).as_posix()
    except ValueError:
        rel_prefix = assets_dir.as_posix()

    suffix = input_path.suffix.lower()
    work_path = input_path
    holder: tempfile.TemporaryDirectory[str] | None = None
    kind = ooxml_package_kind(input_path)
    if kind == "pptx" and suffix not in {".pptx", ".pptm"}:
        work_path, holder = _copy_with_suffix(input_path, ".pptx")
        suffix = ".pptx"
    elif kind == "docx" and suffix not in {".docx", ".docm", ".dotx"}:
        work_path, holder = _copy_with_suffix(input_path, ".docx")
        suffix = ".docx"
    elif kind == "xlsx" and suffix not in {".xlsx", ".xlsm", ".xltx", ".xltm", ".ksheet"}:
        work_path, holder = _copy_with_suffix(input_path, ".xlsx")
        suffix = ".xlsx"
    dv_holder: tempfile.TemporaryDirectory[str] | None = None
    from xlsx_images import is_xlsx_like, workbook_without_validation_ids

    if is_xlsx_like(work_path):
        stripped, dv_holder = workbook_without_validation_ids(work_path)
        if stripped != work_path:
            work_path = stripped
            suffix = work_path.suffix.lower()
    md = MarkItDown()
    uri_count = 0
    pdf_count = 0
    pptx_count = 0
    image_count = 0
    xlsx_count = 0
    ole_count = 0

    try:
        if suffix in IMAGE_SUFFIXES:
            text, image_count = convert_image_file(
                work_path, assets_dir, rel_prefix, title=stem, clear=False
            )
        # PPTX: one screenshot per slide + theme text (not per-icon extraction).
        elif suffix in {".pptx", ".pptm"}:
            text, pptx_count = convert_pptx_as_slides(
                work_path, assets_dir, rel_prefix, clear=False
            )
        elif suffix == ".pdf":
            page_texts = analyze_pdf_pages(input_path)
            sparse_pages = [pn for pn, n in page_texts if n < 10]
            if sparse_pages and len(sparse_pages) == len(page_texts):
                # Fully scanned PDF: render + OCR is the body; skip markitdown
                # and embedded image extraction (would duplicate the page render).
                scan = ocr_pdf_pages(input_path, sparse_pages, assets_dir, rel_prefix)
                text = build_scan_markdown(stem, scan)
                pdf_count = len(scan)
            else:
                result = md.convert(str(work_path), keep_data_uris=True)
                text = result.text_content or ""
                text, uri_count = extract_data_uris(text, assets_dir, rel_prefix)
                page_images = extract_pdf_images(input_path, assets_dir, rel_prefix)
                pdf_count = sum(len(refs) for _, refs in page_images)
                text = inject_pdf_images(text, page_images)
                if sparse_pages:
                    scan = ocr_pdf_pages(
                        input_path, sparse_pages, assets_dir, rel_prefix
                    )
                    text = inject_pdf_scan_ocr(text, scan)
                    pdf_count += len(scan)
        else:
            # keep_data_uris must be passed to convert(), not __init__
            legacy = input_path.suffix.lower() in LEGACY_OFFICE_SUFFIXES and kind is None
            try:
                result = md.convert(str(work_path), keep_data_uris=True)
                text = result.text_content or ""
            except Exception:
                if not legacy:
                    raise
                text = (
                    f"> **Note:** 未能从 `{input_path.name}` 抽出正文。"
                    "旧版 Office 二进制没有逐页截图；下面只保留文件里嵌着的图片。\n"
                )
            text, uri_count = extract_data_uris(text, assets_dir, rel_prefix)

            from xlsx_images import inject_xlsx_cell_images, inject_xlsx_drawing_images, is_xlsx_like

            if is_xlsx_like(work_path):
                text, cell_count = inject_xlsx_cell_images(
                    work_path, text, assets_dir, rel_prefix
                )
                text, draw_count = inject_xlsx_drawing_images(
                    work_path, text, assets_dir, rel_prefix
                )
                xlsx_count = cell_count + draw_count
            elif legacy:
                ole_rels = extract_ole_embedded_images(
                    input_path.read_bytes(), assets_dir, rel_prefix
                )
                ole_count = len(ole_rels)
                if ole_rels:
                    body = "\n\n".join(f"![]({rel})" for rel in ole_rels)
                    text = text.rstrip() + "\n\n## 内嵌图片\n\n" + body + "\n"
    finally:
        if holder is not None:
            holder.cleanup()
        if dv_holder is not None:
            dv_holder.cleanup()

    output_path.write_text(text, encoding="utf-8")

    # Clean empty assets dir if nothing was saved
    if assets_dir.exists() and not any(assets_dir.iterdir()):
        assets_dir.rmdir()
        assets_dir_str = None
    else:
        assets_dir_str = str(assets_dir)

    stats = {
        "input": str(input_path),
        "output": str(output_path),
        "assets_dir": assets_dir_str,
        "images_from_data_uri": uri_count,
        "images_from_pdf": pdf_count,
        "images_from_pptx": pptx_count,
        "images_from_image_file": image_count,
        "images_from_xlsx": xlsx_count,
        "images_from_ole": ole_count,
        "images_total": uri_count + pdf_count + pptx_count + image_count + xlsx_count + ole_count,
        "markdown_chars": len(text),
    }
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Convert documents to Markdown with local image assets.")
    parser.add_argument("input", type=Path, help="Input document path")
    parser.add_argument("-o", "--output", type=Path, default=None, help="Output .md path")
    parser.add_argument("--assets-dir", type=Path, default=None, help="Directory for extracted images")
    parser.add_argument(
        "--force-clean",
        action="store_true",
        help="Wipe generated image_* / slide_* / page_* files even in a non-empty custom --assets-dir",
    )
    args = parser.parse_args(argv)

    input_path = args.input.expanduser().resolve()
    if args.output:
        output_path = args.output.expanduser().resolve()
    else:
        output_path = input_path.with_suffix(".md")

    assets_dir = args.assets_dir.expanduser().resolve() if args.assets_dir else None

    try:
        stats = convert(input_path, output_path, assets_dir, force_clean=args.force_clean)
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    print("OK")
    for k, v in stats.items():
        print(f"{k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
