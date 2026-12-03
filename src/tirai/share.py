"""Stage a portable suite artifact from selected results, without copying the diagnostic tree."""

import html
import os
import re
import tempfile
from pathlib import Path
from xml.etree import ElementTree as ET

from tirai import export, ocr, report, scenario, sign
from tirai.system import ffmpeg_bin, run_text


def _label(value, fallback, patterns):
    # Labels come from scenario source, before variable interpolation or runtime data is available.
    if not isinstance(value, str) or "${" in value or "{{" in value:
        return fallback
    return patterns.sub("[redacted]", " ".join(value.split())) or fallback


def _project(tl, authored, status, sequence):
    patterns = ocr.rules_regex(patterns=(tl.get("privacy") or {}).get("patterns"))
    name = _label(authored.get("name"), f"Scenario {sequence}", patterns)
    authored_steps = {s["id"]: s for s in authored.get("steps", [])}
    steps = []
    for number, result in enumerate(tl["steps"], 1):
        author = authored_steps.get(result["id"], {})
        projected = {
            "id": _label(author.get("id"), f"S{number}", patterns),
            "title": _label(author.get("title"), f"Step {number}", patterns),
            "tab": "target",
            "status": result["status"],
            "checks": [{"type": "assertion", "ok": c["ok"]} for c in result.get("checks", [])],
        }
        if re.fullmatch(r"[0-9a-f]{32}", result.get("capture_id", "")):
            projected["capture_id"] = result["capture_id"]
        projected.update({k: result[k] for k in ("final_start", "final_end") if k in result})
        steps.append(projected)
    return {
        "scenario": name,
        "steps": steps,
        "total_steps": tl.get("total_steps", len(steps)),
        "tabs": {"target": {"label": "Target"}},
        "created": tl.get("created", ""),
        "outcome": status,
        "cleanup": [{"id": str(n), "status": c["status"]} for n, c in enumerate(tl.get("cleanup", []), 1)],
    }


def _video(source, target, privacy):
    ffmpeg = ffmpeg_bin()
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required to share video")
    # Audio, extra streams, and container metadata can carry data the OCR pass cannot see.
    result = run_text(
        [ffmpeg, "-v", "error", "-i", str(source), "-map", "0:v:0", "-map_metadata", "-1", "-map_metadata:s:v", "-1",
         "-map_chapters", "-1", "-c:v", "copy", str(target)],
        timeout=1800,
    )  # fmt: skip
    if result.returncode:
        raise RuntimeError("could not prepare the shared video")
    if ocr.scan(target, patterns=privacy.get("patterns")):
        raise RuntimeError("potential PII in a shared video; inspect the local recording before sharing")


def write(out, results, destination, include_video=False):
    from tirai.suite import read_timeline

    destination = Path(destination)
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"share destination already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        staging = Path(tmp) / "bundle"
        staging.mkdir()
        rows = ["# TIRAI evidence", "", "| Scenario | Result | Report |", "|---|---|---|"]
        junit = ET.Element("testsuites", name="tirai evidence")
        for sequence, result in enumerate(results, 1):
            tl = read_timeline(out, result)
            try:
                authored = scenario.load(result["scenario"])
            except (OSError, scenario.ScenarioError):
                authored = {}  # a failed scenario may not even have valid YAML
            case = f"case-{sequence:03}"
            projected = _project(tl, authored, result["status"], sequence)
            video = None
            if include_video and result.get("video"):
                video = f"{case}.mp4"
                _video(out / result["video"], staging / video, tl.get("privacy") or {})
            for step in projected["steps"]:
                if video is None:
                    step.pop("final_start", None)
                    step.pop("final_end", None)
            report.write_html(staging, projected, video, filename=f"{case}.html")
            name = html.escape(projected["scenario"]).replace("|", "&#124;")
            rows.append(f"| {name} | {result['status'].upper()} | [{case}]({case}.html) |")
            error = "tool error; see the local suite output" if result.get("error") else None
            junit.append(export.junit_suite(projected, video, run_error=error))
        ET.indent(junit)
        ET.ElementTree(junit).write(staging / "junit.xml", encoding="utf-8", xml_declaration=True)
        (staging / "suite.md").write_text("\n".join(rows) + "\n", encoding="utf-8")
        report.write_manifest(staging, shared=True)
        if key := os.environ.get("TIRAI_SIGN_KEY"):
            sign.sign(staging, key, tsa=os.environ.get("TIRAI_TSA_URL"))
        if problems := report.verify(staging, strict=True):
            raise RuntimeError("; ".join(problems))
        staging.rename(destination)
    return destination
