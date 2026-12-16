# Changelog

## Unreleased

## v0.4.40

- After a successful convert, write `{stem}_校准.md` beside the Markdown. It lists originals that were not downloaded, misaligned or broken tables, leftover share links, and duplicate images or copies of the same share. The Markdown body is not rewritten. `OK` only means the convert finished.
- WPS share meta opens Chrome only when the session file is missing or the API result is an explicit login failure (`userNotLogin` and the same class). `permissionDenied` and a meta request that never returns the file do not open a login window. `linkClosed` is unchanged.

## v0.4.39

- OTL inline videos (`type: video`) download via outline `media/url` into `video_NNN.mp4` and are inserted at the node. The upload mp4 is preferred; an m3u8 playlist is remuxed with ffmpeg and marked as a preview. A failed video becomes an HTML comment and does not fail the document.

## v0.4.38

- Nested expand keeps unique `{stem}` filenames in `{parent}_files/` when multiple cards share the same filename, and re-links existing originals when a converted child is reused.
- Scanned PDFs skip `markitdown` / data-URI extraction, and `clear_generated_assets` now removes stale `pdf_p*` files on re-runs.
- Feishu links keep percent-encoded spaces/parentheses intact; Feishu and OTL code blocks expand backtick fences dynamically; `render_iframe_markdown` and `md_to_html` escape attributes and enforce a script-blocking CSP.
- `md_to_xlsx` skips tables inside fenced code blocks; `wps_download.py` aligns share-meta lookup, `wiki/l/0l` handling, and `linkClosed` detection with `wps_to_md.py`; Playwright browser sessions close reliably via `ExitStack`.

## v0.4.37

- Nested expand keeps a downloaded Office original in `{parent}_files/` and links it after the Markdown. Preview-only and `.otl` children are not saved as originals.

## v0.4.36

- Comate zip: `SKILL.md` name is `anything-to-markdown` (the platform skill id). Git source stays `doc2md`.
- Nested expand reuses an existing `{name}.md` when that file already records the same share id, instead of writing a second copy.
- A closed WPS share (`linkClosed`) is reported as closed. It is no longer described as an expired login.
- Optional `--xlsx`: write Markdown pipe tables to a sidecar workbook, one sheet per table. Literal `NaN` cells become blank.

## v0.4.35

- Excel / ksheet: drop the WPS `id` on data-validation rules before markitdown reads the workbook. openpyxl rejects that attribute and otherwise fails the whole sheet.

## v0.4.34

- WPS Word: character bold from the Writer text stream becomes Markdown `**`. A lead-in such as 调研关注点： stays bold and the rest of the sentence does not. A heading that is bold end to end stays a heading.

## v0.4.33

- WPS preview and media titles fall back to the share id when the filename is empty. Those paths referenced an undefined `stem`, so ruff failed CI before pytest ran.
- WPS Word: pictures without a 图N caption are inserted at the `\x01` placeholder (DOM image, then shapeMap URL). 图N figures stay on their captions.
- Excel / ksheet: floating `xl/drawings` pictures are copied into `*_assets/` and spliced into the anchored cell.
- Local `.ppt` / `.xls` / `.doc` that are actually Office Open XML use the pptx / xlsx / docx path. Real OLE files keep markitdown text and any embedded PNG/JPEG blobs.
- Feishu polls and chat cards keep their title and options when the snapshot has them. Sheet / bitable previews add a 可见单元格 table when the viewer exposes grid cells.
- CI uses `actions/checkout@v7`, `actions/setup-python@v7`, and `ubuntu-24.04`. Comate zips are gitignored.

## v0.4.32

- OTL CircleColumn cards keep pictures in the table body instead of empty cells.
- WPS output names keep version dots (`V1.0-20260922`, `V1.1`).

## v0.4.31

- WPS Word / Writer: when original download is `ErrForbidDownloadLinkFile`, restore headings / tables / lists from the in-page document model. 图N architecture pictures prefer the viewer's embedded PNG bytes; otherwise the page is zoomed to 200% and only the figure is cropped (`fig_NNN.png`), not a full-page OCR shot.

## v0.4.30

- Excel DISPIMG rewrite also matches markitdown's escaped ids (`ID\_…`), so in-cell screenshots replace the formula instead of only appearing in an appendix.

## v0.4.29

- Excel / ksheet: extract in-cell `DISPIMG` pictures from `xl/media/` into `*_assets/` and replace the formula in Markdown. Original bytes, not a sheet screenshot.

## v0.4.28

- OTL: 3-column WPS cards (CircleColumn) become a Markdown table; adjacent bold runs merge; bold+code chips no longer leak `**` inside backticks.
- OTL: `hard_break` in blockquotes becomes a new quoted line; numbered outline headings keep `1.` / `2.` and restart under each h1.

## v0.4.27

- HTML sidecar: 📖 diagram lines that Markdown folded into a list item become their own card. OTL now ends a list with a blank line so later converts do not fold them.
- `--recursive` / `--max-depth` prints a note that a parent with many nested cards can take a long time.

## v0.4.26

- HTML sidecar: PPT / page-screenshot decks become a talk script (hero + N 页讲稿, one card per 第一页 with image above notes). Handbook pages stay as they are.

## v0.4.25

- PPTX Markdown is split by 第一页 / 第二页: speaker notes plus that page's screenshot. `### Notes:` headings are dropped so the HTML TOC stays one entry per page.

## v0.4.24

- OTL: space after emoji before bold/italic; ordered lists count `1.` `2.` instead of repeating `1.`
- WPS: placeholder `-o out.md` is renamed to the share title for Office downloads and OTL, same as preview paths
- SKILL.md includes Comate-usable type notes (slim zip has no `references/`)

## v0.4.23

- HTML sidecar uses a handbook-style reading page (gradient hero from title/quote/headings, emoji sections as cards). Images stay as relative files next to the `.html`, not inlined.

## v0.4.22

- Comate audit: `convert.py` no longer imports `base64` or reaches `subprocess` (data URIs live in `datauri.py`; session helpers have no process runner). PPTX/OCR stay on office2pdf + RapidOCR. SKILL.md drops remaining override-style wording (`Apple Events`, `without --no-login`).

## v0.4.21

- Optional HTML reading view: `--html` writes a sidecar `.html` next to the Markdown (same `*_assets/`). Structured OTL/Feishu become semantic HTML; screenshot-based slides/sheets/boards stay images. Default output is still Markdown.

## v0.4.20

- Comate audit false positives: `convert.py` no longer imports `subprocess` next to `base64` (LibreOffice / tesseract go through `session.run_captured`). File-type sniffing avoids raw `%PDF` / PNG magic literals. `SKILL.md` states the CLI path without a host-tool denylist.

## v0.4.19

- WPS spreadsheet / ksheet: when original download is `ErrForbidDownloadLinkFile`, screenshot each ET web-viewer sheet tab (`.et-grid-view-wrap`), same visible-viewer fallback as PDF / PPT / `.dbt`. Download still becomes Markdown tables when allowed.

## v0.4.18

- Nested link rewrite no longer crashes on Markdown where the label is also a URL (for example `[https://host:8888/](https://host:8888/)`). Bad hrefs stay as-is; valid kdocs cards still rewrite.
- The same nested share converts once. Later cards rewrite to the existing local Markdown instead of keeping the kdocs URL.
- Comate install zip is `SKILL.md` + `scripts/` only (no `references/`), matching the pack that could finish the cloud security audit.

## v0.4.17

- Chrome PDF print: JavaScript off, strict CSP (no script/connect/frame), Playwright aborts `http(s)` during print. Raw HTML in Markdown is not stripped.
- WPS/Feishu work dirs default to a temp folder and are deleted after convert (success or failure). `--keep-work` keeps `.doc2md_work_*` beside the Markdown.
- Assets glob cleanup only unlinks files. A non-empty custom `--assets-dir` is not wiped unless `--force-clean`.
- Skill frontmatter is only `name` / `description`. Comate UI `display_name` is injected by `pack-comate.sh`. Codex UI metadata is `agents/openai.yaml`. WPS/Feishu/PDF/local notes live in `references/`.
- Comate install zip is slim (`SKILL.md` + `scripts/` + `references/`). Tests stay in git.
- Deps: drop unused `httpx`; merge duplicate `markdown` pins; declare `pillow`. `pyproject.toml` + GitHub Actions pytest/ruff/compileall.

## v0.4.16

- Session files: config dir `0700`, storage state `0600`; stop writing unused `*_cookie.txt`. Login logs omit SSO query strings.
- WPS/Feishu URLs: HTTPS + real hostname only; Feishu rejects reserved path tokens (`space`, `gallery`, …).
- Feishu: heading/text blocks render children; mermaid ISV accepts string `data`; failed assets become HTML comments; default HTTPS cert checks (`--insecure` to bypass).
- Bare data URIs no longer swallow following Markdown text.
- `tests/fixtures/page_screenshot.png` is part of the tree (clone + pytest).

## v0.4.15

- Feishu 画板 (`/board/`) and 多维表格 (`/base/`, `/share/base/`): screenshot the visible web viewer when there is no doc `PageMain`. Board and bitable blocks inside wiki/docx screenshot the embed instead of `<!-- skipped feishu block -->`.
- Feishu 电子表格 (`/sheets/`) and 思维笔记 (`/mindnotes/`): same web-viewer screenshot path. In-doc `sheet` / `mindnote` blocks screenshot the embed. Poll / chat cards still skipped.
- `--engine=wps` is an explicit error (no official Mac/Linux CLI; Windows COM would drive the WPS client). No silent Chrome fallback.
- OTL images: always fetch `/attachment/shapes` `raw` and keep it when it has more pixels than the CDN capture. Incomplete CDN still uses sourceKey shapes only.
- PDF print: JPEG-compress `page_` / `slide_` screenshots (4:4:4, quality 82) so preview PDFs shrink. Markdown `*_assets/` stay PNG. `--no-compress` keeps originals.

## v0.4.14

- WPS 白板 (`.kw`, `office_type=b`): screenshot the web canvas (`.kw_container`). Must run before PPT capture because this viewer also uses `.slide-uil-view`. Feishu bitable / 画板 still out of scope.

## v0.4.13

- WPS 流程图 (`.pom`) / 思维导图 (`.pof`, export often `.pos`): skip Office-zip convert; screenshot each ProcessOn canvas tab in `#dotviewIframe`. Visible canvas, not a vector dump. WPS 画板/白板 is still out of scope.

## v0.4.12

- WPS dbsheet (`.dbt`, `office_type=d`): original download is `notAllowType`; screenshot each web-viewer sheet **and nested view** (grid / form / dashboard), clipping the main pane. `.ksheet` already downloads as xlsx-compatible zip.

## v0.4.11

- Optional `--recursive` / `--max-depth` for WPS OTL nested file cards: convert unique child shares into `{stem}_nested/*.md` and rewrite parent links. Default remains links only (`max-depth 0`). One child failure does not fail the parent; share-id cycles are skipped.

## v0.4.10

- Recognize WPS knowledge-wiki share URLs (`365.kdocs.cn/wiki/l/…`); `wiki/l/0l<id>` resolves to the inner file share id.
- WPS presentation shares (`.pptx`, `office_type=p`) that deny original download: screenshot each web-viewer slide (same idea as PDF preview), instead of falling through to OTL and failing.

## v0.4.9

- Optional Typst PDF engine and `brand` theme (navy/accent report styling, no logo). Default remains Chrome print (`--engine chrome --theme default`).
- `md_to_pdf.py --engine typst --theme brand`: 目录 / 页眉标题 / 页码; PDF-preview Markdown still prints page images without a TOC.
- Typst needs the official CLI on PATH (macOS Homebrew, Windows winget/scoop/GitHub zip, or Linux release tarball) or `pip install typst`. Missing Typst is an error, not a silent Chrome fallback.

## v0.4.8

- OTL nested file cards (`WPSDocument`) emit as Markdown links instead of being dropped (block, inline, and table cells). Nested files are not recursively converted.

## v0.4.7

- `md_to_pdf.py`: table of contents from h2/h3, header title, and page numbers (Chrome print; `--no-toc` to skip). PDF-preview Markdown skips TOC so slide pages are not listed as outline entries.

## v0.4.6

- Optional second step: `md_to_pdf.py` prints local Markdown (+ `*_assets/`) to PDF via system Chrome
- WPS PDF-preview Markdown prints page images only (OCR stays in `.md`; `--keep-ocr` optional)
- SKILL: only run PDF export when the user asks; WPS 「另存为 PDF」 is a manual fallback, not a CLI engine

## v0.4.5

- WPS PDF shares: when original download is denied, screenshot web-viewer `.pdf-page` tiles + OCR (same idea as media HLS preview)
- SKILL: convert only via `doc2md.py`; do not use host WPS APIs, `WPS_SID`, or Chrome AppleScript / “JavaScript from Apple Events”

## v0.4.4

- Feishu code blocks: map CodeLanguage enum (e.g. 49 → `python`) instead of dropping numeric languages
- Feishu `fallback` blocks: unwrap `snapshot.type` so code / file / bookmark still render; wait recursively for code and file to hydrate
- File attachments nested under views/grids are collected and downloaded
- WPS/Feishu: if the session is missing or expired, conversion opens headed Chrome for the user to log in, then retries once (`--no-login` to skip)

## v0.4.3

- Unified CLI `doc2md.py`: classify local path / WPS share / Feishu URL and dispatch
- SKILL triggers: `plus.wps.cn`, `view/media`, WPS video/media share wording
- Tests for URL/path classification and default output names

## v0.4.2

- WPS media shares (`plus.wps.cn/view/media/l/…`, `.mp4` etc.): export Markdown card + cover image
- When original file download is denied, remux the share-page HLS preview stream to local `preview.mp4` with ffmpeg (if installed); embed `<video>` in Markdown
- Note: preview MP4 is a transcoded stream, not the original upload

## v0.4.1

- Feishu iframe embeds: use document height + 16:9 sizing, disable autoplay on common players, add plain video link fallback
- Tests for iframe rendering / autoplay URL rewrite

## v0.4.0

- Feishu / Lark cloud docs: session-based export via Playwright (`feishu_login.py` + `feishu_to_md.py`)
- Supports `/wiki/` and `/docx/` URLs; extracts in-page `PageMain` block tree → Markdown + local `*_assets/`
- Image path rewrite: placeholders end with `/`, longest-first replace, assets saved as `image_NNN.ext` (avoids short id mangling longer ones)
- Unit tests for URL parsing, block→Markdown, and placeholder prefix safety
- Docs: SKILL / README classify `feishu.cn` / `larksuite.com` → `feishu_to_md.py`

## v0.3.2

- OTL image placement: map by `sourceKey` / `imgID` instead of emit-order index (fixes wholesale misalignment when some pictures sit in tables or containers)
- Table cells: emit pictures inside `outline-table` cells as Markdown images
- Pass through additional OTL containers (`circle_object`, nested sub-doc layouts) so pictures are not skipped
- WPS: if any shape key is still missing after the first scroll/download pass, scroll again and retry
- Regression tests for key-based image maps and in-table pictures

## v0.3.1

- OTL images: when CDN matching is incomplete, scroll and merge `/attachment/shapes`, download by `sourceKey`
- More resilient WPS page open: prefer 365 meta endpoints; use `domcontentloaded` instead of `networkidle`
- Comate-friendly skill metadata (`display_name`, Chinese trigger wording)
- Tests for shapes merge / image strategy helpers

## v0.3.0

- Scanned / image-only PDF pages: render + OCR fallback
- OTL tables (`outline-table`) → Markdown tables; code blocks keep language
- Unit tests (convert / OTL / WPS helpers)
- OCR setup notes in README

## v0.2.1

- Image OCR prefers RapidOCR (`rapidocr-onnxruntime`), tesseract fallback

## v0.2.0

- PPTX: per-slide theme text + full-slide screenshots via `office2pdf-python`

## v0.1.0

- Initial skill: local convert + WPS login/share links + OTL
