#!/usr/bin/env python3
"""Download a WPS / 金山文档 share link to a local file.

Preferred path for Markdown output: use wps_to_md.py instead.

Usage:
  wps_download.py <share_url> [-o OUTPUT_PATH]

Requires prior login:
  wps_login.py <share_url>

Uses Playwright storage (~/.config/doc2md/wps_storage_state.json).
For intelligent docs (.otl) that cannot be downloaded as Office files,
saves <name>.otl.json instead (convert with otl_to_md.py or wps_to_md.py).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

CFG = Path.home() / ".config" / "doc2md"
DEFAULT_STATE = CFG / "wps_storage_state.json"
SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

from wps_to_md import (  # noqa: E402
    WpsError,
    _SessionExpired,
    extract_share_id as extract_share_id_strict,
    meta_gave_up,
    normalize_url as normalize_share_url,
    share_id_candidates,
    share_meta_error,
    ShareClosed,
    SharePermission,
)

SAFE_NAME_RE = re.compile(r"[^\w.\u4e00-\u9fff\-]+")


class WpsDownloadError(Exception):
    pass


def extract_share_id(url: str) -> str | None:
    try:
        return extract_share_id_strict(url)
    except WpsError:
        return None


def safe_name(name: str) -> str:
    return SAFE_NAME_RE.sub("_", name).strip("._") or "wps_document"


def download_share(url: str, output: Path | None, *, auto_login: bool = True) -> Path:
    import contextlib
    import io
    import zipfile
    from playwright.sync_api import sync_playwright

    import session as sess

    try:
        url = normalize_share_url(url)
        sid = extract_share_id_strict(url)
    except WpsError as e:
        raise WpsDownloadError(str(e)) from e
    if not DEFAULT_STATE.is_file():
        if auto_login:
            print(
                "WPS session missing — opening Chrome. "
                "Complete login in the window; download will continue.",
                file=sys.stderr,
            )
            from wps_login import LoginError, run_login

            try:
                run_login(url)
            except LoginError as e:
                raise WpsDownloadError(str(e)) from e
        if not DEFAULT_STATE.is_file():
            raise WpsDownloadError(
                f"Session not found: {DEFAULT_STATE}\n"
                f"Run: {sys.executable} {SCRIPTS / 'wps_login.py'} '{url}'"
            )

    def _close_quietly(b) -> None:
        try:
            b.close()
        except Exception:
            pass

    with sync_playwright() as p, contextlib.ExitStack() as stack:
        browser = p.chromium.launch(channel="chrome", headless=True)
        stack.callback(_close_quietly, browser)
        context = browser.new_context(storage_state=str(DEFAULT_STATE))

        meta = None
        resolved_sid = sid
        login_err: WpsError | None = None
        permission_err: WpsError | None = None
        for cand in share_id_candidates(url):
            for mu in (
                f"https://drive.wps.cn/api/v5/links/{cand}?review=true",
                f"https://365.kdocs.cn/3rd/drive/api/v5/links/{cand}",
                f"https://www.kdocs.cn/3rd/drive/api/v5/links/{cand}",
                f"https://drive.kdocs.cn/api/v5/links/{cand}",
            ):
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
                    raise WpsDownloadError(str(err))
                if isinstance(err, _SessionExpired):
                    login_err = err
                elif isinstance(err, SharePermission):
                    permission_err = err
            if meta:
                break
        if not meta:
            raise WpsDownloadError(str(meta_gave_up(login=login_err, permission=permission_err)))
        sid = resolved_sid

        fi = meta.get("fileinfo") or {}
        file_id = str(fi.get("id") or "")
        group_id = str(fi.get("groupid") or "")
        name = str(fi.get("fname") or fi.get("name") or sid)
        is_otl = name.lower().endswith(".otl")

        out: Path | None = None
        if output is not None:
            out = output.expanduser().resolve()
        else:
            out = Path.cwd() / safe_name(name)

        # Try Office download
        if file_id and group_id and not is_otl:
            for api in (
                f"https://365.kdocs.cn/3rd/drive/api/v5/groups/{group_id}/files/{file_id}/download"
                "?isblocks=false&support_checksums=md5,sha1",
                f"https://www.kdocs.cn/3rd/drive/api/v5/groups/{group_id}/files/{file_id}/download"
                "?isblocks=false&support_checksums=md5,sha1",
                f"https://drive.kdocs.cn/api/v5/groups/{group_id}/files/{file_id}/download"
                "?isblocks=false&support_checksums=md5,sha1",
            ):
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
                except Exception:
                    continue
                if r.status != 200:
                    continue
                payload = r.json()
                dl_url = payload.get("url") or (payload.get("data") or {}).get("url")
                if not dl_url:
                    continue
                fr = context.request.get(dl_url, timeout=60000)
                if fr.status == 200:
                    data = fr.body()
                    out.parent.mkdir(parents=True, exist_ok=True)
                    # fix extension if needed
                    if out.suffix.lower() in {"", ".bin"}:
                        ext = "bin"
                        if sess.looks_like_pdf(data):
                            ext = "pdf"
                        elif sess.looks_like_zip(data):
                            try:
                                with zipfile.ZipFile(io.BytesIO(data)) as z:
                                    names = z.namelist()
                                if any(n.startswith("word/") for n in names):
                                    ext = "docx"
                                elif any(n.startswith("ppt/") for n in names):
                                    ext = "pptx"
                                elif any(n.startswith("xl/") for n in names):
                                    ext = "xlsx"
                            except Exception:
                                ext = "docx"
                        out = out.with_suffix(f".{ext}")
                    out.write_bytes(data)
                    print("OK")
                    print(f"url: {url}")
                    print(f"file_id: {file_id}")
                    print(f"group_id: {group_id}")
                    print(f"name: {name}")
                    print(f"output: {out}")
                    print(f"size_bytes: {out.stat().st_size}")
                    print("mode: office")
                    return out

        # OTL capture
        otl_bytes: dict[str, bytes | None] = {"data": None}
        page = context.new_page()

        def on_response(resp) -> None:
            if resp.status == 200 and "/open/otl" in resp.url:
                ctype = resp.headers.get("content-type") or ""
                if "octet-stream" in ctype or "json" in ctype or "text" in ctype:
                    try:
                        body = resp.body()
                        if body[:1] == b"{":
                            otl_bytes["data"] = body
                    except Exception:
                        pass

        page.on("response", on_response)
        page.goto(url, wait_until="domcontentloaded", timeout=120000)
        try:
            page.wait_for_load_state("load", timeout=30000)
        except Exception:
            pass
        page.wait_for_timeout(5000)
        browser.close()

        data = otl_bytes["data"]
        if not data:
            raise WpsDownloadError(
                "Binary download blocked and open/otl not captured. "
                "Use wps_to_md.py, or export manually from WPS UI."
            )

        if out.suffix.lower() not in {".otl", ".json", ".otl.json"}:
            out = out.with_suffix(".otl.json")
        out.parent.mkdir(parents=True, exist_ok=True)
        try:
            parsed = json.loads(data.decode("utf-8"))
            out.write_text(json.dumps(parsed, ensure_ascii=False), encoding="utf-8")
        except Exception:
            out.write_bytes(data)

        print("OK")
        print(f"url: {url}")
        print(f"file_id: {file_id}")
        print(f"group_id: {group_id}")
        print(f"name: {name}")
        print(f"output: {out}")
        print(f"size_bytes: {out.stat().st_size}")
        print("mode: otl")
        print(
            "hint: Prefer wps_to_md.py for OTL→Markdown with images, "
            "or otl_to_md.py on this JSON file."
        )
        return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Download WPS/kdocs share link. Prefer wps_to_md.py for Markdown."
    )
    parser.add_argument("url", help="Share URL")
    parser.add_argument("-o", "--output", type=Path, default=None)
    # keep old flag for compatibility (ignored; session uses storage_state)
    parser.add_argument("--cookie-file", type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument(
        "--no-login",
        action="store_true",
        help="Do not open Chrome if the WPS session is missing",
    )
    args = parser.parse_args(argv)

    try:
        download_share(args.url, args.output, auto_login=not args.no_login)
    except WpsDownloadError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        print(
            f"ERROR: Unexpected failure: {e}\n"
            "Re-run wps_login.py, or export manually and use convert.py.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
