"""Evidence reports (HTML, optional Excel) and the SHA-256 manifest that makes tampering detectable."""

import base64
import hashlib
import html
import json
import re
from pathlib import Path

from tirai.export import outcome

MANIFEST = "manifest.sha256"
SHARE_HEADER = "# tirai-share-v1"
MANIFEST_SIDECARS = {MANIFEST + suffix for suffix in (".sig", ".pub", ".tsr")}
SHARE_REQUIRED = {"junit.xml", "suite.md"}
SHARE_CASE = re.compile(r"case-[0-9]{3,}\.(?:html|mp4)\Z")
EVIDENCE_GLOBS = [
    "final.mp4",
    "subtitles*.srt",
    "report.*",
    "timeline*.json",
    "step-*.png",
    "seg-*.mp4",
    "junit.xml",
    "xray.json",
    "testrail.csv",
]


def load_timeline(rec_dir, path=None):
    """Return (path, timeline), preferring composed data from the same capture."""
    rec_dir = Path(rec_dir)
    raw, final = rec_dir / "timeline.json", rec_dir / "timeline.final.json"
    if path is not None:
        return path, json.loads(path.read_text(encoding="utf-8"))
    if not raw.is_file():
        return final, json.loads(final.read_text(encoding="utf-8"))
    timeline = json.loads(raw.read_text(encoding="utf-8"))
    if final.is_file():
        composed = json.loads(final.read_text(encoding="utf-8"))
        if timeline.get("capture_id") == composed.get("capture_id"):
            return final, composed
    return raw, timeline


def _mmss(sec):
    sec = int(sec or 0)
    return f"{sec // 60:02d}:{sec % 60:02d}"


def _checks(step):
    return [(c["type"], c["ok"], c.get("expected"), c.get("actual")) for c in step.get("checks", [])]


def extra_md(tl):
    """Markdown sections for data written, failed requests/console errors and cleanup (empty when none)."""
    out = []
    writes = [s for s in tl["steps"] if s.get("writes")]
    if writes:
        out += ["", "## Data written", "", "| Step | What | Saved values |", "|---|---|---|"]
        for s in writes:
            saved = ", ".join(f"{k}={v}" for k, v in (s.get("saved") or {}).items()) or "-"
            out.append(f"| {s['id']} | {s['writes']} | {saved} |")
    noisy = [s for s in tl["steps"] if s.get("failed_requests") or s.get("console_errors")]
    if noisy:
        out += ["", "## Failed requests and console errors", ""]
        for s in noisy:
            for r in s.get("failed_requests") or []:
                out.append(f"- {s['id']} request: `{r}`")
            for c in s.get("console_errors") or []:
                out.append(f"- {s['id']} console: `{c}`")
    if tl.get("cleanup"):
        out += ["", "## Cleanup", ""]
        out += [
            f"- {c['id']}: {c['status'].upper()}" + (f" ({c['error']})" if c.get("error") else "")
            for c in tl["cleanup"]
        ]
    return out


def _extra_html(tl):
    e = html.escape
    parts = []
    writes = [s for s in tl["steps"] if s.get("writes")]
    if writes:
        rows = "".join(
            f"<tr><td>{e(s['id'])}</td><td>{e(str(s['writes']))}</td>"
            f"<td>{e(', '.join(f'{k}={v}' for k, v in (s.get('saved') or {}).items()) or '-')}</td></tr>"
            for s in writes
        )
        parts.append(f"<h2>Data written</h2><table><tr><th>Step</th><th>What</th><th>Saved</th></tr>{rows}</table>")
    items = [
        f"<li>{e(s['id'])} {kind}: <code>{e(x)}</code></li>"
        for s in tl["steps"]
        for kind, key in (("request", "failed_requests"), ("console", "console_errors"))
        for x in s.get(key) or []
    ]
    if items:
        parts.append(f"<h2>Failed requests and console errors</h2><ul>{''.join(items)}</ul>")
    if tl.get("cleanup"):
        li = "".join(f"<li>{e(c['id'])}: {e(c['status'].upper())} {e(c.get('error', ''))}</li>" for c in tl["cleanup"])
        parts.append(f"<h2>Cleanup</h2><ul>{li}</ul>")
    return "".join(parts)


def write_html(rec_dir, tl, video_name, filename="report.html"):
    """Single self-contained file: screenshots are embedded, step times jump the video player."""
    rec_dir = Path(rec_dir)
    e = html.escape
    rows = []
    for s in tl["steps"]:
        shot = rec_dir / s.get("screenshot", "")
        img = ""
        if s.get("screenshot") and shot.is_file():
            data = base64.b64encode(shot.read_bytes()).decode()
            img = f'<img src="data:image/png;base64,{data}" alt="{e(s["id"])}">'
        checks = "".join(
            f'<li class="{"ok" if ok else "fail"}"><b>{e(t)}</b> {e(str(exp))}'
            + ("" if ok else f"<br><small>actual: {e(str(act))}</small>")
            + "</li>"
            for t, ok, exp, act in _checks(s)
        )
        if s.get("error"):
            checks += f'<li class="fail"><b>error</b> {e(s["error"])}</li>'
        when = ""
        if "final_start" in s:
            when = f'<a href="#" onclick="seek({s["final_start"]});return false">{_mmss(s["final_start"])}</a>'
        status = s["status"].upper()
        capture = s.get("capture_id")
        source = f'<div class="sub">Capture {e(capture)}</div>' if capture else ""
        rows.append(
            f"<tr><td>{e(s['id'])}{source}</td><td>{e(tl['tabs'][s['tab']]['label'])}</td>"
            f'<td>{e(s["title"])}<div class="sub">{e(s.get("subtitle", ""))}</div></td>'
            f'<td><span class="st {status.lower()}">{status}</span></td><td>{when}</td>'
            f"<td><ul>{checks}</ul></td><td>{img}</td></tr>"
        )
    passed = sum(s["status"] == "passed" for s in tl["steps"])
    status = tl.get("outcome") or outcome(tl)
    video = f'<video id="v" src="{e(video_name)}" controls></video>' if video_name else ""
    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>{e(tl["scenario"])} — evidence</title>
<style>
body{{font:14px/1.45 system-ui,sans-serif;margin:24px;color:#1f2328}}h1{{margin:0 0 4px}}
.meta{{color:#59636e;margin-bottom:16px}}video{{width:100%;max-width:960px;border-radius:8px;background:#000}}
table{{border-collapse:collapse;width:100%;margin-top:16px}}td,th{{border-top:1px solid #d1d9e0;padding:8px;
vertical-align:top;text-align:left}}th{{background:#f6f8fa}}img{{max-width:320px;border:1px solid #d1d9e0;
border-radius:4px}}ul{{margin:0;padding-left:18px}}li.ok{{color:#1a7f37}}li.fail{{color:#d1242f}}
.sub{{color:#59636e;font-size:12px}}.st{{padding:2px 8px;border-radius:10px;color:#fff;font-weight:600}}
.st.passed{{background:#1a7f37}}.st.failed,.st.error{{background:#d1242f}}
</style></head><body>
<h1>{e(tl["scenario"])}</h1>
<div class="meta">Recorded {e(tl["created"])} · {status.upper()} ·
{passed}/{tl.get("total_steps", len(tl["steps"]))} steps passed ·
integrity: <code>{MANIFEST}</code> (check with <code>tirai verify</code>)</div>
{video}
<table><tr><th>Step</th><th>Tab</th><th>Title</th><th>Status</th><th>Video</th><th>Checks</th><th>Screenshot</th></tr>
{"".join(rows)}</table>
{_extra_html(tl)}
<script>function seek(t){{const v=document.getElementById('v');v.currentTime=t;v.play();}}</script>
</body></html>
"""
    out = rec_dir / filename
    out.write_text(page, encoding="utf-8")
    return out


def write_xlsx(rec_dir, tl, video_name):
    """Excel evidence sheet (one row per step with its screenshot); skipped when openpyxl is missing."""
    try:
        import PIL  # noqa: F401  (openpyxl needs Pillow to embed screenshots)
        from openpyxl import Workbook
        from openpyxl.drawing.image import Image
        from openpyxl.styles import Alignment, Font, PatternFill
    except ImportError:
        return None
    rec_dir = Path(rec_dir)
    wb = Workbook()
    ws = wb.active
    ws.title = "Evidence"
    ws.append([tl["scenario"]])
    ws["A1"].font = Font(bold=True, size=14)
    ws.append([f"Recorded {tl['created']} · video {video_name}"])
    header = ["Step", "Tab", "Title", "Expected", "Actual", "Status", "Video time", "Screenshot"]
    ws.append(header)
    for cell in ws[3]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="F6F8FA")
    widths = [8, 14, 36, 48, 48, 10, 12, 60]
    for i, w in enumerate(widths):
        ws.column_dimensions[chr(65 + i)].width = w
    for s in tl["steps"]:
        checks = _checks(s)
        expected = "\n".join(f"{t}: {exp}" for t, _, exp, _ in checks)
        actual = "\n".join(f"{t}: {'OK' if ok else act}" for t, ok, _, act in checks) + (
            f"\nerror: {s['error']}" if s.get("error") else ""
        )
        when = _mmss(s["final_start"]) if "final_start" in s else ""
        ws.append([s["id"], tl["tabs"][s["tab"]]["label"], s["title"], expected, actual, s["status"].upper(), when])
        r = ws.max_row
        for cell in ws[r]:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
        ws.cell(r, 6).font = Font(bold=True, color="1A7F37" if s["status"] == "passed" else "D1242F")
        shot = rec_dir / s.get("screenshot", "")
        if s.get("screenshot") and shot.is_file():
            img = Image(str(shot))
            scale = 420 / img.width
            img.width, img.height = 420, int(img.height * scale)
            ws.add_image(img, f"H{r}")
            ws.row_dimensions[r].height = img.height * 0.75 + 6
    out = rec_dir / "report.xlsx"
    wb.save(out)
    return out


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_manifest(rec_dir, *, shared=False):
    rec_dir = Path(rec_dir)
    out = rec_dir / MANIFEST
    if not shared and is_share_bundle(rec_dir):
        raise ValueError("the share bundle is immutable; work in the local recording folder")
    if shared:
        files = sorted(p for p in rec_dir.iterdir() if p.name not in ({MANIFEST} | MANIFEST_SIDECARS))
    else:
        files = sorted({p for g in EVIDENCE_GLOBS for p in rec_dir.glob(g) if p.is_file() and p.name != MANIFEST})
    lines = [SHARE_HEADER] if shared else []
    lines.extend(f"{_sha256(p)}  {p.name}" for p in files)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def is_share_bundle(rec_dir):
    manifest = Path(rec_dir) / MANIFEST
    if not manifest.is_file():
        return False
    with manifest.open("rb") as f:
        return f.readline(len(SHARE_HEADER) + 2).rstrip(b"\r\n") == SHARE_HEADER.encode()


def verify(rec_dir, *, strict=False):
    """Return a list of problems; empty means every file still matches the manifest."""
    rec_dir = Path(rec_dir)
    manifest = rec_dir / MANIFEST
    if not manifest.is_file() or manifest.is_symlink():
        return [f"{MANIFEST} not found in {rec_dir}"]
    problems = []
    try:
        lines = manifest.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return [f"cannot read {MANIFEST}"]
    shared = bool(lines and lines[0] == SHARE_HEADER)
    if strict and not shared:
        return ["expected a share bundle manifest"]
    entries = {}
    for num, line in enumerate(lines[1:] if shared else lines, 2 if shared else 1):
        if not line.strip():
            continue
        digest, _, name = line.partition("  ")
        safe_name = name and not any(c in name for c in "/\\:\x00") and name not in {".", "..", MANIFEST}
        if not re.fullmatch(r"[a-fA-F0-9]{64}", digest) or not safe_name or name in MANIFEST_SIDECARS:
            problems.append(f"invalid manifest entry on line {num}")
            continue
        if name.casefold() in entries:
            problems.append(f"duplicate manifest entry on line {num}")
            continue
        entries[name.casefold()] = name
        path = rec_dir / name
        if path.is_symlink() or not path.is_file():
            problems.append(f"missing: {name}")
        elif _sha256(path) != digest.lower():
            problems.append(f"modified: {name}")
    if shared:
        names = set(entries.values())
        for required in sorted(SHARE_REQUIRED - names):
            problems.append(f"missing manifest entry: {required}")
        for name in sorted(names - SHARE_REQUIRED):
            if not SHARE_CASE.fullmatch(name):
                problems.append(f"unexpected manifest entry: {name}")
            elif name.endswith(".mp4") and name.removesuffix(".mp4") + ".html" not in names:
                problems.append(f"video has no report: {name}")
        for path in sorted(rec_dir.iterdir()):
            if path.name == MANIFEST:
                continue
            if (
                path.is_symlink()
                or not path.is_file()
                or (path.name not in names and path.name not in MANIFEST_SIDECARS)
            ):
                problems.append(f"unlisted: {path.name}")
    return problems
