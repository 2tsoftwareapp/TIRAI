import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tirai import cli, report, share


@pytest.fixture
def evidence(tmp_path, monkeypatch):
    monkeypatch.delenv("TIRAI_SIGN_KEY", raising=False)
    out = tmp_path / "out"
    local = out / "private" / "record"
    local.mkdir(parents=True)
    authored = tmp_path / "scenario.yaml"
    authored.write_text(
        "name: Approval\ntabs: {app: {url: 'http://a.test/'}}\nsteps:\n"
        "  - {id: S1, tab: app, title: 'Review user@example.test', expect: [{visible: '#order'}]}\n"
        "  - {id: S2, tab: app, title: 'Review {{order}}', expect: [{visible: '#order'}]}\n"
    )
    tl = {
        "scenario": "Approval", "created": "2026-12-03 12:00:00", "total_steps": 2,
        "privacy": {"keep": ["user@example.test"]},
        "steps": [
            {"id": "S1", "status": "failed", "final_start": 1, "final_end": 2,
             "capture_id": "a" * 32, "error": "fake-runtime-secret", "screenshot": "step-S1.png",
             "checks": [{"ok": False, "expected": "fake-runtime-secret", "actual": "fake-runtime-secret"}]},
            {"id": "S2", "status": "passed", "title": "fake-runtime-secret"},
        ],
    }  # fmt: skip
    (local / "timeline.final.json").write_text(json.dumps(tl))
    for name in ("timeline.json", "seg-01-app.mp4", "step-S1.png", "final.mp4", "report.html", "suite.log"):
        (local / name).write_text("fake-runtime-secret")
    result = {
        "scenario": str(authored), "status": "failed", "timeline": "private/record/timeline.final.json",
        "video": "private/record/final.mp4",
    }  # fmt: skip
    return out, result


def test_share_bundle_excludes_diagnostics_and_catches_modified_missing_and_extra_files(tmp_path, evidence):
    out, result = evidence
    bundle = share.write(out, [result], tmp_path / "handoff")
    assert set(p.name for p in bundle.iterdir()) == {"suite.md", "junit.xml", "case-001.html", report.MANIFEST}
    contents = "\n".join(p.read_text() for p in bundle.iterdir())
    assert "[redacted]" in contents and "Capture " + "a" * 32 in contents
    assert all(text not in contents for text in ("fake-runtime-secret", "user@example.test", "<video", "step-S1.png"))
    assert report.verify(bundle, strict=True) == []
    (bundle / "case-001.html").write_text("edited")
    (bundle / "junit.xml").unlink()
    (bundle / "debug.log").touch()
    assert set(report.verify(bundle)) == {"modified: case-001.html", "missing: junit.xml", "unlisted: debug.log"}


def test_share_video_blocks_detected_pii_and_only_publishes_after_scan(tmp_path, evidence, monkeypatch):
    out, result = evidence

    def copy_video(cmd, **kwargs):
        assert cmd[cmd.index("-map") + 1] == "0:v:0" and cmd[cmd.index("-map_metadata") + 1] == "-1"
        Path(cmd[-1]).write_bytes(b"synthetic video")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(share, "ffmpeg_bin", lambda: "ffmpeg")
    monkeypatch.setattr(share, "run_text", copy_video)
    monkeypatch.setattr(share.ocr, "scan", lambda video, **opts: [True])
    destination = tmp_path / "handoff"
    with pytest.raises(RuntimeError, match="potential PII"):
        share.write(out, [result], destination, include_video=True)
    assert not destination.exists()

    monkeypatch.setattr(share.ocr, "scan", lambda video, **opts: [])
    share.write(out, [result], destination, include_video=True)
    assert (destination / "case-001.mp4").is_file() and report.verify(destination, strict=True) == []
    with pytest.raises(SystemExit) as status:
        cli.main(["verify", str(destination), "--strict"])
    assert status.value.code == 0
