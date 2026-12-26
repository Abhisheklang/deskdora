"""Wave 3 regression tests for vibe CR3 and CR4."""
import time

from fastapi.testclient import TestClient

from deskdora import server


def test_status_caches_ollama_probe(monkeypatch):
    calls = []
    class FakePlanner:
        def __init__(self, model=None):
            pass
        def available(self):
            calls.append(1)
            return True
    monkeypatch.setattr(server, "OllamaPlanner", FakePlanner)
    server._ollama_probe_cache.update(
        ts=0.0, available=False, refreshing=False)
    client = TestClient(server.app)
    # The probe refreshes in the background; polls converge on the
    # fresh value without ever waiting for the probe itself.
    deadline = time.time() + 5
    value = False
    while time.time() < deadline and value is not True:
        value = client.get(
            "/api/status").json()["ollama_available"]
        time.sleep(0.05)
    assert value is True
    assert client.get("/api/status").json()["ollama_available"] is True
    assert len(calls) == 1  # later polls served from the cache


def test_status_never_blocks_on_slow_ollama_probe(monkeypatch):
    # Windows CI 2026-12-26: a 3 s probe inline in /api/status,
    # polled with a shorter client timeout, retried into the same
    # stall forever.  The poll must answer from cache immediately.
    class SlowPlanner:
        def __init__(self, model=None):
            pass
        def available(self):
            time.sleep(3)
            return True
    monkeypatch.setattr(server, "OllamaPlanner", SlowPlanner)
    server._ollama_probe_cache.update(
        ts=0.0, available=False, refreshing=False)
    started = time.time()
    assert server._ollama_available("qwen2.5:1.5b") is False
    assert time.time() - started < 1
    # Single-flight: a second poll does not start another probe.
    assert server._ollama_available("qwen2.5:1.5b") is False
    deadline = time.time() + 5
    while time.time() < deadline:
        if server._ollama_available("qwen2.5:1.5b") is True:
            break
        time.sleep(0.05)
    assert server._ollama_available("qwen2.5:1.5b") is True


def test_voice_transcribe_rejects_oversized_upload(monkeypatch):
    monkeypatch.setattr(server.voice, "transcribe",
                        lambda path: "should not happen")
    client = TestClient(server.app)
    big = b"0" * (26 * 1024 * 1024)
    res = client.post("/api/voice/transcribe",
                      files={"file": ("clip.wav", big, "audio/wav")})
    assert res.status_code == 413
