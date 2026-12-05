import subprocess
import threading
import time
from pathlib import Path

from reel_mcp import proxy_pool


def _seed_sources(tmp_path, count=24):
    sources = [f"{11 + i}.22.33.44:1080" for i in range(count)]
    proxy_pool._save(tmp_path, {"sources": sources, "fetched_at": time.time()})
    return sources


def test_parse_only_public_socks5_endpoints():
    assert proxy_pool.parse_proxy("1.1.1.1:1080") == "1.1.1.1:1080"
    assert proxy_pool.parse_proxy("socks5://8.8.8.8:1080") == "8.8.8.8:1080"
    assert proxy_pool.parse_proxy("socks5h://[2606:4700:4700::1111]:1080") == "[2606:4700:4700::1111]:1080"
    assert proxy_pool.parse_proxy("127.0.0.1:1080") is None
    assert proxy_pool.parse_proxy("10.0.0.1:1080") is None
    assert proxy_pool.parse_proxy("http://1.1.1.1:8080") is None
    assert proxy_pool.parse_proxy("socks5://user:pass@1.1.1.1:1080") is None
    assert proxy_pool.parse_proxy("1.1.1.1:99999") is None


def test_proxy_url_uses_remote_dns():
    assert proxy_pool.proxy_url("1.1.1.1:1080") == "socks5h://1.1.1.1:1080"


def test_refresh_fetches_lists_without_probing(tmp_path, monkeypatch):
    calls = []
    def fake_fetch(url):
        calls.append(url)
        return ["1.1.1.1:1080", "8.8.8.8:1080"] if "monosans" in url else ["9.9.9.9:1080"]
    monkeypatch.setattr(proxy_pool, "_fetch_source", fake_fetch)
    monkeypatch.setattr(proxy_pool, "probe", lambda _proxy: (_ for _ in ()).throw(AssertionError("must not probe")))
    result = proxy_pool.refresh(tmp_path, force=True)
    assert result["updated"] is True
    assert result["candidate_count"] == 3
    assert len(calls) == 2


def test_load_targets_creates_editable_default_list(tmp_path):
    targets = proxy_pool.load_targets(tmp_path)
    path = tmp_path / "proxy_pool" / "test_targets.txt"
    assert len(targets) == 20
    assert path.is_file()
    assert len(path.read_text().splitlines()) == 20


def test_target_file_rejects_urls_paths_and_duplicates(tmp_path):
    path = tmp_path / "proxy_pool" / "test_targets.txt"
    path.parent.mkdir()
    path.write_text("example.com\nhttps://bad.example\nexample.com/path\nexample.com\n")
    assert proxy_pool.load_targets(tmp_path) == ["example.com"]


def test_curl_target_uses_socks5h_and_accepts_http_403(tmp_path, monkeypatch):
    captured = {}
    class FakeProcess:
        returncode = 0
        def __init__(self, command, **kwargs):
            captured["command"] = command
            captured["process"] = self
            captured["env"] = kwargs["env"]
        def poll(self): return 0
        def communicate(self, timeout=None):
            return ("403\t0\t0.240000\t203.0.113.10", "")
    monkeypatch.setattr(proxy_pool.subprocess, "Popen", FakeProcess)
    result = proxy_pool.probe_target("1.1.1.1:1080", "xvideos.com")
    assert result["ok"] is True
    assert result["http_status"] == 403
    assert "--socks5-hostname" in captured["command"]
    assert "xvideos.com" in captured["command"][-1]
    assert "--head" in captured["command"]
    assert "--location" not in captured["command"]
    assert "HTTP_PROXY" not in captured["env"]


def test_select_next_uses_four_workers_and_stops_after_first_winner(tmp_path, monkeypatch):
    sources = _seed_sources(tmp_path, 40)
    calls = []
    lock = threading.Lock()
    active = 0
    max_active = 0
    def fake_probe(proxy, target, cancel_event=None):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            calls.append((proxy, target))
        try:
            if proxy == sources[0]:
                return {"ok": True, "target": target, "http_status": 403, "error": ""}
            time.sleep(0.08)
            if cancel_event and cancel_event.is_set():
                return {"ok": False, "cancelled": True, "target": target, "http_status": None, "error": "cancelled"}
            return {"ok": False, "target": target, "http_status": None, "error": "timeout"}
        finally:
            with lock:
                active -= 1
    monkeypatch.setattr(proxy_pool, "probe_target", fake_probe)
    result = proxy_pool.select_next(tmp_path)
    assert result["ok"] is True
    assert result["proxy"] == sources[0]
    assert result["test"]["http_status"] == 403
    assert 1 <= max_active <= 4
    assert len(calls) <= 4
    assert result["status"]["current_proxy"] == sources[0]
    assert result["batch"]["not_started_count"] >= 16
    assert result["status"]["untested_count"] >= 36


def test_select_next_tests_up_to_twenty_unique_proxies_with_four_worker_limit(tmp_path, monkeypatch):
    sources = _seed_sources(tmp_path, 25)
    calls = []
    lock = threading.Lock()
    active = 0
    max_active = 0
    def fake_probe(proxy, target, cancel_event=None):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            calls.append((proxy, target))
        time.sleep(0.03)
        with lock:
            active -= 1
        return {"ok": False, "target": target, "http_status": None, "error": "timeout"}
    monkeypatch.setattr(proxy_pool, "probe_target", fake_probe)
    result = proxy_pool.select_next(tmp_path)
    assert result["ok"] is False
    assert len(calls) == 20
    assert len({p for p, _ in calls}) == 20
    assert len({t for _, t in calls}) == 20
    assert max_active == 4
    assert result["batch"]["started_count"] == 20
    assert result["status"]["untested_count"] == 5


def test_next_batch_uses_only_never_tested_candidates(tmp_path, monkeypatch):
    sources = _seed_sources(tmp_path, 40)
    calls = []
    def fake_probe(proxy, target, cancel_event=None):
        calls.append(proxy)
        return {"ok": False, "target": target, "http_status": None, "error": "timeout"}
    monkeypatch.setattr(proxy_pool, "probe_target", fake_probe)
    first = proxy_pool.select_next(tmp_path)
    second = proxy_pool.select_next(tmp_path)
    assert first["batch"]["started_count"] == 20
    assert second["batch"]["started_count"] == 20
    assert set(calls[:20]) == set(sources[:20])
    assert set(calls[20:]) == set(sources[20:])
    assert len(set(calls)) == 40


def test_previously_tested_health_entries_are_not_retested(tmp_path, monkeypatch):
    sources = _seed_sources(tmp_path, 3)
    state = proxy_pool._load(tmp_path)
    state["health"] = {sources[0]: {"ok": False, "checked": time.time(), "until": 0}}
    proxy_pool._save(tmp_path, state)
    calls = []
    monkeypatch.setattr(proxy_pool, "probe_target", lambda proxy, target, cancel_event=None: calls.append(proxy) or {"ok": True, "target": target, "http_status": 200, "error": ""})
    result = proxy_pool.select_next(tmp_path)
    assert result["ok"] is True
    assert calls
    assert set(calls).issubset(set(sources[1:]))
    assert result["proxy"] in sources[1:]


def test_refresh_preserves_tested_proxy_history_for_same_endpoints(tmp_path, monkeypatch):
    sources = _seed_sources(tmp_path, 2)
    state = proxy_pool._load(tmp_path)
    state["tested_proxies"] = [sources[0]]
    proxy_pool._save(tmp_path, state)
    monkeypatch.setattr(proxy_pool, "_fetch_source", lambda _url: sources)
    result = proxy_pool.refresh(tmp_path, force=True)
    assert result["tested_count"] == 1
    assert result["untested_count"] == 1


def test_failed_and_succeeded_persist_state(tmp_path):
    proxy_pool.failed(tmp_path, "1.1.1.1:1080", "probe_failed")
    state = proxy_pool._load(tmp_path)
    assert state["health"]["1.1.1.1:1080"]["ok"] is False
    proxy_pool.succeeded(tmp_path, "8.8.8.8:1080")
    state = proxy_pool._load(tmp_path)
    assert state["last_successful"] == "8.8.8.8:1080"
    assert state["health"]["8.8.8.8:1080"]["ok"] is True


def test_no_untested_candidates_returns_without_network_calls(tmp_path, monkeypatch):
    sources = _seed_sources(tmp_path, 2)
    proxy_pool._save(tmp_path, {
        "sources": sources,
        "fetched_at": time.time(),
        "tested_proxies": sources,
    })
    monkeypatch.setattr(proxy_pool, "probe_target", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not probe")))
    result = proxy_pool.select_next(tmp_path)
    assert result["ok"] is False
    assert "already been tested" in result["message"]



def test_cancel_event_terminates_running_curl_process(monkeypatch):
    event = threading.Event()
    captured = {}
    class FakeProcess:
        returncode = None
        terminated = False
        def __init__(self, command, **kwargs):
            captured["command"] = command
            captured["process"] = self
        def poll(self):
            return -15 if self.terminated else None
        def communicate(self, timeout=None):
            if self.terminated:
                self.returncode = -15
                return ("", "terminated")
            event.set()
            raise subprocess.TimeoutExpired("curl", timeout)
        def terminate(self):
            self.terminated = True
        def kill(self):
            self.terminated = True
    monkeypatch.setattr(proxy_pool.subprocess, "Popen", FakeProcess)
    result = proxy_pool.probe_target("1.1.1.1:1080", "example.com", cancel_event=event)
    assert result["cancelled"] is True
    assert captured["process"].terminated is True


def test_batch_never_reuses_a_target_when_target_list_is_shortened(tmp_path, monkeypatch):
    sources = _seed_sources(tmp_path, 10)
    path = tmp_path / "proxy_pool" / "test_targets.txt"
    path.parent.mkdir(exist_ok=True)
    path.write_text("one.example\ntwo.example\nthree.example\n")
    calls = []
    def fake_probe(proxy, target, cancel_event=None):
        calls.append((proxy, target))
        return {"ok": False, "target": target, "http_status": None, "error": "timeout"}
    monkeypatch.setattr(proxy_pool, "probe_target", fake_probe)
    result = proxy_pool.select_next(tmp_path)
    assert result["batch"]["candidate_count"] == 3
    assert len({target for _, target in calls}) == 3
    assert result["status"]["untested_count"] == 7

def test_selected_proxy_prefers_manual_selection(tmp_path):
    sources = _seed_sources(tmp_path, 2)
    proxy_pool._save(tmp_path, {
        "sources": sources, "fetched_at": time.time(),
        "manual_selected": sources[1], "last_successful": sources[0],
    })
    assert proxy_pool.selected_proxy(tmp_path) == sources[1]
