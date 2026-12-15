import socket
import threading

import pytest

from reel_mcp.errors import ReelError
from reel_mcp import instagram_proxy, proxy_pool


def test_public_route_is_default_and_requires_selected_verified_proxy(tmp_path, monkeypatch):
    monkeypatch.setattr(proxy_pool, "selected_proxy", lambda _path: None)
    assert instagram_proxy.load_route_settings(tmp_path) == {
        "mode": "public",
        "system_port": 10808,
    }
    with pytest.raises(ReelError) as err:
        instagram_proxy.resolve_route(tmp_path)
    assert err.value.code == "proxy_required"


def test_public_route_uses_existing_next_proxy_selection(tmp_path, monkeypatch):
    monkeypatch.setattr(proxy_pool, "selected_proxy", lambda _path: "8.8.8.8:1080")
    assert instagram_proxy.resolve_route(tmp_path) == "socks5h://8.8.8.8:1080"


def test_system_route_requires_a_real_local_socks5_listener(tmp_path, monkeypatch):
    monkeypatch.setattr(instagram_proxy, "system_v2ray_available", lambda _port: False)
    settings = instagram_proxy.save_route_settings(tmp_path, "system", 10808)
    assert settings["mode"] == "system"
    assert settings["system_port"] == 10808
    assert settings["system_available"] is False
    with pytest.raises(ReelError) as err:
        instagram_proxy.resolve_route(tmp_path)
    assert err.value.code == "system_proxy_unavailable"


def test_system_route_uses_loopback_socks5_and_checks_handshake(tmp_path, monkeypatch):
    observed = []
    ready = threading.Event()

    def serve(listener):
        for _ in range(2):
            conn, _ = listener.accept()
            with conn:
                greeting = conn.recv(3)
                observed.append(greeting)
                conn.sendall(b"\\x05\\x00")
        ready.set()

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        worker = threading.Thread(target=serve, args=(listener,), daemon=True)
        worker.start()
        monkeypatch.setattr(proxy_pool, "selected_proxy", lambda _path: None)
        instagram_proxy.save_route_settings(tmp_path, "system", port)
        assert instagram_proxy.resolve_route(tmp_path) == f"socks5h://127.0.0.1:{port}"
        assert ready.wait(2)
        worker.join(timeout=2)

    assert observed == [b"\\x05\\x01\\x00", b"\\x05\\x01\\x00"]


@pytest.mark.parametrize("mode,port", [
    ("direct", 10808),
    ("system", 0),
    ("system", True),
    ("public", 65536),
])
def test_route_settings_reject_invalid_mode_or_port(tmp_path, mode, port):
    with pytest.raises(ReelError):
        instagram_proxy.save_route_settings(tmp_path, mode, port)
