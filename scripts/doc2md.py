#!/usr/bin/env python3
"""Unified doc2md entry: local file, WPS share, or Feishu/Lark URL → Markdown.

Usage:
  doc2md.py <path_or_url> [-o OUTPUT.md]
  doc2md.py <path_or_url> -o out.md --html   # also write out.html (same assets)

Routes:
  local path              → convert.py
  kdocs / wps share URL   → wps_to_md.py
  feishu / lark wiki|docx → feishu_to_md.py
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

Kind = str  # "local" | "wps" | "feishu"


def looks_like_url(raw: str) -> bool:
    text = (raw or "").strip()
    if text.startswith(("http://", "https://")):
        return True
    return bool(
        re.search(
            r"(?:kdocs\.cn|wps\.cn|feishu\.cn|larksuite\.com|larkoffice\.com)/",
            text,
            re.IGNORECASE,
        )
    )


def classify(raw: str) -> Kind:
    """Classify input as local / wps / feishu. Raises ValueError if unknown."""
    text = (raw or "").strip()
    if not text:
        raise ValueError("empty input")

    path = Path(text).expanduser()
    if path.is_file():
        return "local"

    if looks_like_url(text) or "feishu.cn" in text.lower() or "larksuite.com" in text.lower():
        from feishu_to_md import FeishuError, parse_feishu_url
        from wps_to_md import WpsError, parse_wps_url

        url = text if text.startswith(("http://", "https://")) else f"https://{text}"
        try:
            parse_wps_url(url)
            return "wps"
        except WpsError:
            pass
        try:
            parse_feishu_url(url)
            return "feishu"
        except FeishuError:
            pass
        raise ValueError(
            f"Unrecognized cloud URL (need kdocs/wps share or feishu wiki/docx): {raw}"
        )

    if path.exists() and path.is_dir():
        raise ValueError(f"Input is a directory, not a file: {path}")
    raise ValueError(f"Input is not a local file or a supported URL: {raw}")


def default_output(raw: str, kind: Kind) -> Path:
    if kind == "local":
        return Path(raw).expanduser().resolve().with_suffix(".md")
    if kind == "wps":
        from wps_to_md import extract_share_id, normalize_url

        sid = extract_share_id(normalize_url(raw))
        return Path.cwd() / f"wps_{sid}.md"
    from feishu_to_md import parse_feishu_url

    info = parse_feishu_url(raw)
    return Path.cwd() / f"feishu_{info['token']}.md"


def _emit_calibration(written: Path, result: dict | None) -> None:
    if not written.is_file():
        return
    from calibrate import emit_calibration

    emit_calibration(written, result)


def _print_result(payload: object) -> None:
    if not isinstance(payload, dict):
        print(payload)
        return
    for key, value in payload.items():
        if key == "ok":
            continue
        if key == "convert" and isinstance(value, dict):
            for ck, cv in value.items():
                print(f"convert.{ck}: {cv}")
        elif key == "nested" and isinstance(value, list):
            print(f"nested: {len(value)}")
            for i, item in enumerate(value, 1):
                print(f"nested.{i}: {item}")
        else:
            print(f"{key}: {value}")


def run_convert(
    raw: str,
    output: Path,
    *,
    assets_dir: Path | None = None,
    force_clean: bool = False,
) -> tuple[int, Path | None]:
    from convert import convert

    input_path = Path(raw).expanduser().resolve()
    stats = convert(input_path, output, assets_dir, force_clean=force_clean)
    print("OK")
    print("route: local")
    _print_result(stats)
    written = Path(str(stats.get("output") or output)) if isinstance(stats, dict) else output
    _emit_calibration(written, stats if isinstance(stats, dict) else None)
    return 0, written if written.is_file() else output


def run_wps(
    raw: str,
    output: Path,
    *,
    auto_login: bool = True,
    max_depth: int = 0,
    keep_work: bool = False,
) -> tuple[int, Path | None]:
    from wps_to_md import WpsError, normalize_url, share_to_markdown

    try:
        result = share_to_markdown(
            normalize_url(raw),
            output,
            auto_login=auto_login,
            max_depth=max_depth,
            keep_work=keep_work,
        )
    except WpsError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        if not auto_login:
            print("Hint: re-run wps_login.py if the WPS session expired.", file=sys.stderr)
        return 1, None
    print("OK")
    print("route: wps")
    _print_result(result)
    written = Path(str(result.get("output") or output))
    _emit_calibration(written, result if isinstance(result, dict) else None)
    return 0, written


def run_feishu(
    raw: str,
    output: Path,
    *,
    headed: bool = False,
    timeout_ms: int = 60000,
    auto_login: bool = True,
    insecure: bool = False,
    keep_work: bool = False,
) -> tuple[int, Path | None]:
    from feishu_to_md import FeishuError, normalize_url, share_to_markdown

    try:
        result = share_to_markdown(
            normalize_url(raw),
            output,
            headless=not headed,
            timeout_ms=timeout_ms,
            auto_login=auto_login,
            insecure=insecure,
            keep_work=keep_work,
        )
    except FeishuError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        if not auto_login:
            print("Hint: re-run feishu_login.py if the Feishu session expired.", file=sys.stderr)
        return 1, None
    print("OK")
    print("route: feishu")
    _print_result(result)
    written = Path(str(result.get("output") or output))
    _emit_calibration(written, result if isinstance(result, dict) else None)
    return 0, written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Convert a local document or WPS/Feishu share URL to Markdown."
    )
    parser.add_argument("input", help="Local file path, or WPS / Feishu / Lark URL")
    parser.add_argument("-o", "--output", type=Path, default=None, help="Output .md path")
    parser.add_argument(
        "--assets-dir",
        type=Path,
        default=None,
        help="Assets directory (local files only)",
    )
    parser.add_argument(
        "--force-clean",
        action="store_true",
        help="Local files: wipe generated image_* / slide_* / page_* even in a non-empty custom --assets-dir",
    )
    parser.add_argument("--headed", action="store_true", help="Show browser (Feishu)")
    parser.add_argument("--timeout-ms", type=int, default=60000, help="Feishu page timeout")
    parser.add_argument(
        "--no-login",
        action="store_true",
        help="Do not open Chrome if a WPS/Feishu session is missing or expired",
    )
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="Feishu only: disable HTTPS certificate checks (enterprise MITM/proxy)",
    )
    parser.add_argument(
        "--recursive",
        action="store_true",
        help="WPS OTL: convert nested file cards one level (same as --max-depth 1)",
    )
    parser.add_argument(
        "--max-depth",
        type=int,
        default=None,
        metavar="N",
        help="WPS OTL nested conversion depth (0=links only; default 0, or 1 with --recursive)",
    )
    parser.add_argument(
        "--keep-work",
        action="store_true",
        help="Keep .doc2md_work_* next to the Markdown (WPS/Feishu debug dumps). Default: temp/deleted.",
    )
    parser.add_argument(
        "--html",
        action="store_true",
        help="Also write a readable .html sidecar next to the Markdown (same assets)",
    )
    parser.add_argument(
        "--xlsx",
        action="store_true",
        help="Also write Markdown pipe tables to a .xlsx sidecar (one sheet per table)",
    )
    args = parser.parse_args(argv)

    try:
        kind = classify(args.input)
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    output = args.output.expanduser().resolve() if args.output else default_output(args.input, kind)
    output.parent.mkdir(parents=True, exist_ok=True)

    try:
        if kind == "local":
            assets = args.assets_dir.expanduser().resolve() if args.assets_dir else None
            rc, written = run_convert(
                args.input, output, assets_dir=assets, force_clean=args.force_clean
            )
        elif kind == "wps":
            from wps_to_md import resolve_nested_depth, warn_if_nested_depth

            depth = resolve_nested_depth(recursive=args.recursive, max_depth=args.max_depth)
            warn_if_nested_depth(depth)
            rc, written = run_wps(
                args.input,
                output,
                auto_login=not args.no_login,
                max_depth=depth,
                keep_work=args.keep_work,
            )
        else:
            rc, written = run_feishu(
                args.input,
                output,
                headed=args.headed,
                timeout_ms=args.timeout_ms,
                auto_login=not args.no_login,
                insecure=args.insecure,
                keep_work=args.keep_work,
            )
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    if rc == 0 and args.html:
        from md_to_html import write_sidecar_html

        md_path = written if written and written.is_file() else output
        try:
            html_path = write_sidecar_html(md_path)
        except Exception as e:
            print(f"ERROR: HTML sidecar failed: {e}", file=sys.stderr)
            return 1
        print(f"html: {html_path}")
    if rc == 0 and args.xlsx:
        from md_to_xlsx import write_sidecar_xlsx

        md_path = written if written and written.is_file() else output
        try:
            xlsx_path = write_sidecar_xlsx(md_path)
        except Exception as e:
            print(f"ERROR: Excel sidecar failed: {e}", file=sys.stderr)
            return 1
        print(f"xlsx: {xlsx_path}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
