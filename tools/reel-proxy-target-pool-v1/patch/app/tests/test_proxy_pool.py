from pathlib import Path
import subprocess

from reel_mcp import proxy_pool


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


def test_candidates_are_lazy_and_prefer_last_successful(tmp_path, monkeypatch):
    state = {
        "sources": ["1.1.1.1:1080", "8.8.8.8:1080", "9.9.9.9:1080"],
        "fetched_at": 9999999999,
        "last_successful": "8.8.8.8:1080",
        "health": {"1.1.1.1:1080": {"until": 9999999999}},
    }
    proxy_pool._save(tmp_path, state)
    monkeypatch.setattr(proxy_pool, "probe", lambda _proxy: (_ for _ in ()).throw(AssertionError("iter must not probe")))
    assert list(proxy_pool.iter_candidates(tmp_path)) == ["8.8.8.8:1080", "9.9.9.9:1080"]


def test_failed_and_succeeded_persist_state(tmp_path):
    proxy_pool.failed(tmp_path, "1.1.1.1:1080", "probe_failed")
    state = proxy_pool._load(tmp_path)
    assert state["health"]["1.1.1.1:1080"]["ok"] is False
    proxy_pool.succeeded(tmp_path, "8.8.8.8:1080")
    state = proxy_pool._load(tmp_path)
    assert state["last_successful"] == "8.8.8.8:1080"
    assert state["health"]["8.8.8.8:1080"]["ok"] is True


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


def test_curl_target_uses_socks5h_and_accepts_http_response(tmp_path, monkeypatch):
    captured = {}

    class Result:
        returncode = 0
        stdout = "403"
        stderr = ""

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["env"] = kwargs["env"]
        return Result()

    monkeypatch.setattr(proxy_pool.subprocess, "run", fake_run)
    result = proxy_pool.probe_target("1.1.1.1:1080", "xvideos.com")
    assert result["ok"] is True
    assert result["http_status"] == 403
    assert "--socks5-hostname" in captured["command"]
    assert "xvideos.com" in captured["command"][-1]
    assert "HTTP_PROXY" not in captured["env"]


def test_direct_baseline_limits_proxy_targets_to_unreachable_hosts(tmp_path, monkeypatch):
    path = tmp_path / "proxy_pool" / "test_targets.txt"
    path.parent.mkdir()
    path.write_text("one.example\ntwo.example\nthree.example\n")

    def fake_direct(target):
        return {
            "target": target,
            "reachable": target == "one.example",
            "http_status": 200 if target == "one.example" else None,
            "error": "" if target == "one.example" else "timeout",
        }

    monkeypatch.setattr(proxy_pool, "_probe_direct", fake_direct)
    result = proxy_pool.check_direct_baseline(tmp_path)
    assert result["baseline"]["unreachable_count"] == 2
    state = proxy_pool._load(tmp_path)
    assert proxy_pool._active_targets(state, proxy_pool.load_targets(tmp_path))[0] == [
        "two.example", "three.example"
    ]


def test_candidate_tests_one_rotating_target_and_persists_result(tmp_path, monkeypatch):
    path = tmp_path / "proxy_pool" / "test_targets.txt"
    path.parent.mkdir()
    path.write_text("one.example\ntwo.example\n")
    proxy_pool._save(tmp_path, {
        "direct_baseline": {
            "results": [
                {"target": "one.example", "reachable": True},
                {"target": "two.example", "reachable": False},
            ]
        }
    })
    calls = []

    def fake_probe(proxy, target):
        calls.append((proxy, target))
        return {"ok": True, "target": target, "http_status": 403, "error": ""}

    monkeypatch.setattr(proxy_pool, "probe_target", fake_probe)
    first = proxy_pool.test_candidate(tmp_path, "1.1.1.1:1080", force=True)
    assert first["ok"] is True
    assert calls == [("1.1.1.1:1080", "two.example")]
    state = proxy_pool._load(tmp_path)
    assert state["last_target_test"]["target"] == "two.example"
    assert state["last_successful"] == "1.1.1.1:1080"


def test_select_next_tests_only_one_candidate_and_one_target(tmp_path, monkeypatch):
    proxy_pool._save(tmp_path, {
        "sources": ["1.1.1.1:1080", "8.8.8.8:1080"],
        "fetched_at": 9999999999,
        "direct_baseline": {
            "results": [
                {"target": "one.example", "reachable": False},
                {"target": "two.example", "reachable": True},
            ]
        },
    })
    path = tmp_path / "proxy_pool" / "test_targets.txt"
    path.parent.mkdir(exist_ok=True)
    path.write_text("one.example\ntwo.example\n")
    calls = []

    def fake_probe(proxy, target):
        calls.append((proxy, target))
        return {"ok": True, "target": target, "http_status": 200, "error": ""}

    monkeypatch.setattr(proxy_pool, "probe_target", fake_probe)
    result = proxy_pool.select_next(tmp_path)
    assert result["ok"] is True
    assert calls == [("1.1.1.1:1080", "one.example")]
    assert result["status"]["current_proxy"] == "1.1.1.1:1080"


def test_status_separates_received_verified_failed_and_untested(tmp_path):
    proxy_pool._save(tmp_path, {
        "sources": ["1.1.1.1:1080", "8.8.8.8:1080", "9.9.9.9:1080"],
        "fetched_at": 9999999999,
        "health": {
            "1.1.1.1:1080": {"ok": True, "checked": __import__("time").time(), "until": 0},
            "8.8.8.8:1080": {"ok": False, "checked": 1, "until": 9999999999},
        },
    })
    status = proxy_pool.status(tmp_path)
    assert status["candidate_count"] == 3
    assert status["verified_count"] == 1
    assert status["failed_count"] == 1
    assert status["untested_count"] == 1


def test_failed_proxy_and_next_candidate_use_next_destination(tmp_path, monkeypatch):
    path = tmp_path / "proxy_pool" / "test_targets.txt"
    path.parent.mkdir()
    path.write_text("one.example\ntwo.example\n")
    proxy_pool._save(tmp_path, {
        "direct_baseline": {
            "results": [
                {"target": "one.example", "reachable": False},
                {"target": "two.example", "reachable": False},
            ]
        }
    })
    calls = []

    def fake_probe(proxy, target):
        calls.append((proxy, target))
        if proxy == "1.1.1.1:1080":
            return {"ok": False, "target": target, "http_status": None, "error": "timeout"}
        return {"ok": True, "target": target, "http_status": 200, "error": ""}

    monkeypatch.setattr(proxy_pool, "probe_target", fake_probe)
    first = proxy_pool.test_candidate(tmp_path, "1.1.1.1:1080", force=True)
    second = proxy_pool.test_candidate(tmp_path, "8.8.8.8:1080", force=True)

    assert first["ok"] is False
    assert second["ok"] is True
    assert calls == [
        ("1.1.1.1:1080", "one.example"),
        ("8.8.8.8:1080", "two.example"),
    ]


def test_manual_next_proxy_requires_direct_baseline_without_testing_any_proxy(tmp_path, monkeypatch):
    proxy_pool._save(tmp_path, {
        "sources": ["1.1.1.1:1080"],
        "fetched_at": 9999999999,
    })
    calls = []
    monkeypatch.setattr(proxy_pool, "probe_target", lambda *args: calls.append(args))
    result = proxy_pool.select_next(tmp_path)
    assert result["ok"] is False
    assert "Check direct network" in result["message"]
    assert calls == []


def test_manual_next_proxy_stops_when_baseline_has_no_unreachable_targets(tmp_path, monkeypatch):
    proxy_pool._save(tmp_path, {
        "sources": ["1.1.1.1:1080"],
        "fetched_at": 9999999999,
        "direct_baseline": {
            "results": [{"target": "one.example", "reachable": True}]
        },
    })
    path = tmp_path / "proxy_pool" / "test_targets.txt"
    path.parent.mkdir(exist_ok=True)
    path.write_text("one.example\n")
    calls = []
    monkeypatch.setattr(proxy_pool, "probe_target", lambda *args: calls.append(args))
    result = proxy_pool.select_next(tmp_path)
    assert result["ok"] is False
    assert "no unreachable" in result["message"].lower()
    assert calls == []
