from qrtunnel import tunnels


class FakeTunnel:
    def __init__(self, local_port, name, succeeds=True):
        self.local_port = local_port
        self.name = name
        self.public_url = f"https://{name}.example"
        self.succeeds = succeeds

    def start(self):
        return self.succeeds

    def stop(self):
        pass


def test_tunnel_manager_lan_only_requires_lan_ip(monkeypatch):
    monkeypatch.setattr(tunnels, "get_lan_ip", lambda: None)

    def unexpected_provider(port):
        raise AssertionError("LAN mode must never start a public provider")

    for name in ("CloudflareTunnel", "SSHTunnel", "NgrokTunnel"):
        monkeypatch.setattr(tunnels, name, unexpected_provider)

    manager = tunnels.TunnelManager(8000, lan_only=True, tunnel_backend="cloudflare")
    assert not manager.start()
    assert manager.public_url is None


def test_tunnel_manager_cloudflare_backend(monkeypatch):
    monkeypatch.setattr(tunnels, "get_lan_ip", lambda: "192.168.1.100")
    monkeypatch.setattr(
        tunnels, "CloudflareTunnel", lambda port: FakeTunnel(port, "cloudflare", succeeds=True)
    )

    manager = tunnels.TunnelManager(8000, tunnel_backend="cloudflare")
    assert manager.start()
    assert manager.public_url == "https://cloudflare.example"


def test_ssh_tunnel_regex_pattern():
    import re

    pattern = re.compile(r"https://[a-zA-Z0-9.-]+(?:\.lhr\.life|\.localhost\.run)")
    assert pattern.search("https://abc-123.lhr.life") is not None
    assert pattern.search("https://xyz-456.localhost.run") is not None


def test_tunnel_manager_cloudflare_fallback_to_ssh(monkeypatch):
    monkeypatch.setattr(tunnels, "get_lan_ip", lambda: "192.168.1.100")
    monkeypatch.setattr(
        tunnels, "CloudflareTunnel", lambda port: FakeTunnel(port, "cloudflared", succeeds=False)
    )
    fake_ssh = FakeTunnel(8000, "SSH Tunnel", succeeds=True)
    fake_ssh.public_url = "https://fallback.lhr.life"
    monkeypatch.setattr(tunnels, "SSHTunnel", lambda port: fake_ssh)

    manager = tunnels.TunnelManager(8000, tunnel_backend="cloudflare")
    assert manager.start() is True
    assert manager.public_url == "https://fallback.lhr.life"
    assert manager.active_tunnel.name == "SSH Tunnel"


def test_tunnel_manager_ssh_fallback_to_cloudflare(monkeypatch):
    monkeypatch.setattr(tunnels, "get_lan_ip", lambda: "192.168.1.100")
    monkeypatch.setattr(
        tunnels, "SSHTunnel", lambda port: FakeTunnel(port, "SSH Tunnel", succeeds=False)
    )
    fake_cf = FakeTunnel(8000, "cloudflared", succeeds=True)
    fake_cf.public_url = "https://fallback.trycloudflare.com"
    monkeypatch.setattr(tunnels, "CloudflareTunnel", lambda port: fake_cf)

    manager = tunnels.TunnelManager(8000, tunnel_backend="ssh")
    assert manager.start() is True
    assert manager.public_url == "https://fallback.trycloudflare.com"
    assert manager.active_tunnel.name == "cloudflared"


def test_cloudflare_tunnel_edge_registration_and_failure_detection():
    cf = tunnels.CloudflareTunnel(6969)
    observed = tunnels.TunnelOutput()
    cf.observe("https://quick-test-edge.trycloudflare.com", observed)
    assert observed.url == "https://quick-test-edge.trycloudflare.com"
    assert not observed.registered
    cf.observe("Unable to establish connection: connection refused", observed)
    assert observed.error
    cf.observe("INF Registered tunnel connection connIndex=0", observed)
    assert observed.registered


def test_ensure_cloudflared_does_not_download_unverified_binary(monkeypatch):
    import urllib.request

    monkeypatch.setattr(tunnels, "get_cloudflared_path", lambda: None)
    called = []
    monkeypatch.setattr(urllib.request, "urlretrieve", lambda *args, **kwargs: called.append(True))

    res = tunnels.ensure_cloudflared()
    assert res is None
    assert len(called) == 0


def test_ssh_tunnel_pinggy_command_formats_local_port(monkeypatch):
    ssh = tunnels.SSHTunnel(local_port=8088)
    captured_cmds = []

    def fake_try_provider(name, cmd, timeout=12):
        captured_cmds.append((name, cmd))
        return False

    monkeypatch.setattr(ssh, "_try_provider", fake_try_provider)
    monkeypatch.setattr(tunnels, "get_ssh_key_args", lambda: [])
    monkeypatch.setattr(tunnels.shutil, "which", lambda name: "/usr/bin/ssh")
    ssh.start()

    assert len(captured_cmds) == 2
    pinggy_cmd = captured_cmds[1][1]
    assert "StrictHostKeyChecking=yes" in pinggy_cmd
    assert "BatchMode=yes" in pinggy_cmd
    assert "-R0:localhost:8088" in pinggy_cmd
    assert "-R0:localhost:{self.local_port}" not in pinggy_cmd


def test_provider_exits_immediately_without_waiting_for_url():
    import sys
    import time

    ssh = tunnels.SSHTunnel(6969)
    started = time.monotonic()
    assert not ssh._try_provider("fixture", [sys.executable, "-c", "pass"], timeout=2)
    assert time.monotonic() - started < 1.5


def test_missing_ngrok_credential_is_a_noninteractive_failure(monkeypatch):
    from unittest.mock import Mock

    monkeypatch.delenv("NGROK_AUTHTOKEN", raising=False)
    auth = Mock(get_authtoken=Mock(return_value=None))
    tunnel = tunnels.NgrokTunnel(6969, auth)
    assert not tunnel.start()
    auth.setup_ngrok_account.assert_not_called()
    assert "qrtunnel setup ngrok" in tunnel.failure_reason


def test_cancelling_start_reaps_child_and_reader():
    import sys
    import threading

    ssh = tunnels.SSHTunnel(6969)
    command = [sys.executable, "-c", "import time; time.sleep(30)"]
    with ssh._lock:
        # Hold the adapter lock until the start thread is in flight.
        thread = threading.Thread(target=ssh._try_provider, args=("fixture", command))
        thread.start()
    deadline = threading.Event()
    for _ in range(200):
        with ssh._lock:
            attempt = ssh._attempt
        if attempt is not None:
            break
        deadline.wait(0.01)
    assert attempt is not None
    try:
        ssh.stop()
        thread.join(3)
        assert not thread.is_alive()
        assert attempt.process.poll() is not None
        assert not attempt.reader.is_alive()
        assert attempt.process.stdout.closed
        assert ssh.public_url is None
    finally:
        ssh.stop()
        thread.join(3)


def test_attempt_kills_and_waits_if_child_ignores_terminate():
    import subprocess
    import threading
    from unittest.mock import Mock

    attempt = tunnels.ProcessAttempt.__new__(tunnels.ProcessAttempt)
    attempt.condition = threading.Condition()
    attempt._close_lock = threading.Lock()
    attempt.closed = False
    attempt.reader = Mock()
    attempt.process = Mock(poll=Mock(return_value=None))
    attempt.process.wait.side_effect = [subprocess.TimeoutExpired("test", 2), 0]

    attempt.close()

    attempt.process.terminate.assert_called_once()
    attempt.process.kill.assert_called_once()
    assert attempt.process.wait.call_count == 2
    attempt.reader.join.assert_called_once()
