"""Report artifacts and permanent per-report deletion in the local WebUI."""
from __future__ import annotations

import importlib.util
import io
import json
import shutil
import subprocess
import time
import wave
import zipfile
from pathlib import Path

import pytest
from starlette.testclient import TestClient

BASE = "http://127.0.0.1:8767"
HEADERS = {"Origin": BASE, "X-Reel-UI": "1"}


@pytest.fixture
def ui(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_ROOT", str(tmp_path))
    monkeypatch.setenv("REEL_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("REEL_MAX_DURATION_S", "300")
    monkeypatch.setenv("REEL_MAX_VIDEO_MB", "150")
    path = Path(__file__).resolve().parents[2] / "webui" / "app.py"
    spec = importlib.util.spec_from_file_location("socialyzer_reports_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with TestClient(module.app, base_url=BASE) as client:
        try:
            yield module, client
        finally:
            module.EXEC.shutdown(wait=True)


@pytest.fixture
def make_clip(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")

    def make(audio):
        path = tmp_path / ("with-audio.mp4" if audio else "silent.mp4")
        cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=160x96:r=10"]
        if audio:
            cmd += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100", "-c:a", "aac"]
        subprocess.run(cmd + ["-t", "1", "-c:v", "libx264", str(path)], check=True)
        return path

    return make


def analyse_clip(client, clip, transcribe, keep_video=False, whisper_model=None):
    response = client.post("/api/upload?filename=clip.mp4", headers=HEADERS, content=clip.read_bytes())
    assert response.status_code == 200, response.text
    upload = response.json()["video_file"]
    response = client.post("/api/jobs", headers=HEADERS, json={
        "video_file": upload, "max_frames": 2, "frame_width": 256,
        "transcribe": transcribe, "include_frames": True, "keep_video": keep_video,
        **({"whisper_model": whisper_model} if whisper_model is not None else {}),
    })
    assert response.status_code == 202, response.text
    jid = response.json()["id"]
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        job = client.get("/api/jobs/" + jid).json()
        if job["status"] != "running":
            break
        time.sleep(.05)
    assert job["status"] == "done", job
    return job, upload


@pytest.mark.parametrize("transcribe", [True, False])
def test_audio_download_is_the_exact_extracted_wav(ui, make_clip, monkeypatch, transcribe):
    webui, client = ui
    calls = []
    observed_wav = []
    extract = webui.mx.extract_audio_wav

    def track_extract(*args):
        calls.append(args)
        return extract(*args)

    def fake_transcribe(wav, settings):
        observed_wav.append(wav.read_bytes())
        return {"available": True, "model": "base", "language": "en",
                "language_probability": 1.0, "speech_detected": True, "text": "test",
                "segments": [{"start_s": 0.0, "end_s": 1.0, "text": "test"}]}

    monkeypatch.setattr(webui.mx, "extract_audio_wav", track_extract)
    monkeypatch.setattr(webui.analysis.stt, "transcribe", fake_transcribe)
    job, _ = analyse_clip(client, make_clip(True), transcribe)
    jid = job["id"]
    assert len(calls) == 1
    assert "audio.wav" in job["files"]
    response = client.get(f"/api/files/{jid}/audio.wav")
    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/wav"
    assert "attachment" in response.headers["content-disposition"]
    assert response.content == (webui.REPORTS / jid / "audio.wav").read_bytes()
    assert observed_wav == ([response.content] if transcribe else [])
    with wave.open(io.BytesIO(response.content)) as wav:
        assert wav.getframerate() == 16000
        assert wav.getnchannels() == 1
        assert wav.getsampwidth() == 2
        assert wav.getnframes() > 0
    assert "audio.wav" in client.get("/api/history").json()[0]["files"]
    archive = client.get(f"/api/files/{jid}/analysis.zip")
    with zipfile.ZipFile(io.BytesIO(archive.content)) as z:
        assert "report.md" in z.namelist()
        assert "audio.wav" not in z.namelist()


def test_no_audio_track_no_download(ui, make_clip):
    webui, client = ui
    job, _ = analyse_clip(client, make_clip(False), False)
    assert "audio.wav" not in job["files"]
    assert not (webui.REPORTS / job["id"] / "audio.wav").exists()
    assert client.get(f"/api/files/{job['id']}/audio.wav").status_code == 404


def make_old_report(webui, jid, status="done"):
    folder = webui.REPORTS / jid
    folder.mkdir()
    (folder / "report.md").write_text("old report")
    (folder / "manifest.json").write_text(json.dumps({
        "id": jid, "status": status, "created_at": "2025-01-01", "files": ["report.md"]
    }))
    return folder


def test_delete_removes_whole_report_but_not_other_reports_or_uploads(ui, make_clip):
    webui, client = ui
    job, upload = analyse_clip(client, make_clip(True), False, keep_video=True)
    jid = job["id"]
    folder = webui.REPORTS / jid
    assert (folder / "frames").is_dir()
    assert (folder / "video.mp4").is_file()
    assert (folder / "audio.wav").is_file()
    older = make_old_report(webui, "a" * 32)
    upload_path = webui.SETTINGS.inbox_dir / upload
    cache = webui.SETTINGS.cache_dir / "shared.mp4"
    cache.write_bytes(b"cache")
    # Symlinks within the report are deleted as links, not followed.
    (folder / "external").symlink_to(cache)
    assert client.delete(f"/api/jobs/{jid}").status_code == 403
    assert client.delete(f"/api/jobs/{jid}", headers={**HEADERS, "Origin": "https://example.com"}).status_code == 403
    assert folder.exists()
    response = client.delete(f"/api/jobs/{jid}", headers=HEADERS)
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "id": jid}
    assert not folder.exists()
    assert upload_path.exists() and cache.read_bytes() == b"cache" and older.exists()
    assert [entry["id"] for entry in client.get("/api/history").json()] == ["a" * 32]
    assert client.get(f"/api/jobs/{jid}").status_code == 404
    assert client.get(f"/api/files/{jid}/audio.wav").status_code == 404
    assert client.delete(f"/api/jobs/{jid}", headers=HEADERS).status_code == 404
    # Reports created before the new audio feature remain deletable.
    assert client.delete("/api/jobs/" + "a" * 32, headers=HEADERS).status_code == 200
    assert not older.exists()


def test_delete_rejects_active_invalid_and_symlinked_reports(ui, tmp_path):
    webui, client = ui
    jid = "b" * 32
    folder = make_old_report(webui, jid)
    webui.ACTIVE = {"id": jid}
    assert client.delete(f"/api/jobs/{jid}", headers=HEADERS).status_code == 409
    webui.ACTIVE = None
    assert folder.exists()
    assert client.delete("/api/jobs/not-a-job", headers=HEADERS).status_code == 404
    outside = tmp_path / "outside"
    outside.mkdir()
    linked_id = "c" * 32
    (outside / "manifest.json").write_text(json.dumps({"id": linked_id, "status": "done"}))
    (outside / "important").write_text("keep")
    (webui.REPORTS / linked_id).symlink_to(outside, target_is_directory=True)
    assert client.delete(f"/api/jobs/{linked_id}", headers=HEADERS).status_code == 404
    assert (outside / "important").read_text() == "keep"
    assert [entry["id"] for entry in client.get("/api/history").json()] == [jid]


def test_whisper_selection_is_applied_per_job_and_reported(ui, make_clip, monkeypatch):
    webui, client = ui
    seen = []
    default_model = webui.SETTINGS.whisper_model

    def fake_transcribe(wav, settings):
        seen.append(settings.whisper_model)
        return {"available": True, "model": settings.whisper_model, "language": "fa",
                "language_probability": 1.0, "speech_detected": True, "text": "test",
                "segments": [{"start_s": 0.0, "end_s": 1.0, "text": "test"}]}

    monkeypatch.setattr(webui.analysis.stt, "transcribe", fake_transcribe)
    status = client.get("/api/status").json()
    assert status["whisper_model"] == default_model
    assert {"tiny", "base", "small", "medium", "large-v3", "turbo"} <= set(status["whisper_models"])
    clip = make_clip(True)
    for selected, expected in [("medium", "medium"), ("tiny", "tiny"), (None, default_model)]:
        job, _ = analyse_clip(client, clip, True, whisper_model=selected)
        assert job["whisper_model"] == expected
        assert job["summary"]["whisper_model"] == expected
        jid = job["id"]
        assert client.get(f"/api/files/{jid}/report.json").json()["audio"]["transcript"]["model"] == expected
        assert f"Whisper model: {expected}" in client.get(f"/api/files/{jid}/report.md").text
    assert seen == ["medium", "tiny", default_model]
    assert webui.SETTINGS.whisper_model == default_model


@pytest.mark.parametrize("invalid", ["../../model", "https://example.com/model", "unknown", "", [], 42])
def test_whisper_model_rejects_untrusted_paths_and_invalid_values(ui, invalid):
    webui, client = ui
    response = client.post("/api/jobs", headers=HEADERS, json={
        "video_file": "clip.mp4", "whisper_model": invalid,
    })
    assert response.status_code == 400
    assert "Whisper model" in response.json()["error"]
    assert webui.ACTIVE is None
