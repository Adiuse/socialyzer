"""Model caching must honor a changed model/device/compute type."""
from dataclasses import replace
import sys
from types import SimpleNamespace

import pytest

from reel_mcp import transcribe
from reel_mcp.config import Settings


def test_model_cache_switches_by_config_and_recovers_from_failure(monkeypatch):
    monkeypatch.setattr(transcribe, "_model", None)
    monkeypatch.setattr(transcribe, "_model_key", None)
    calls = []

    def loader(model_name, *, device, compute_type):
        calls.append((model_name, device, compute_type))
        if model_name == "broken":
            raise RuntimeError("model unavailable")
        return object()

    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=loader))
    base = Settings(whisper_model="base", whisper_device="cpu", whisper_compute_type="int8")
    initial = transcribe._get_model(base)
    assert transcribe._get_model(base) is initial
    medium = replace(base, whisper_model="medium")
    next_model = transcribe._get_model(medium)
    assert next_model is not initial
    assert transcribe._get_model(medium) is next_model
    cuda = replace(medium, whisper_device="cuda")
    assert transcribe._get_model(cuda) is not next_model
    fp16 = replace(cuda, whisper_compute_type="float16")
    transcribe._get_model(fp16)
    with pytest.raises(RuntimeError, match="model unavailable"):
        transcribe._get_model(replace(base, whisper_model="broken"))
    assert transcribe._model is None and transcribe._model_key is None
    assert transcribe._get_model(base) is not initial
    assert calls == [
        ("base", "cpu", "int8"), ("medium", "cpu", "int8"), ("medium", "cuda", "int8"),
        ("medium", "cuda", "float16"), ("broken", "cpu", "int8"), ("base", "cpu", "int8"),
    ]
