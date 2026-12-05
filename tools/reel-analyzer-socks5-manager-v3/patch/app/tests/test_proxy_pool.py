from pathlib import Path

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
