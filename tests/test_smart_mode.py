import urllib.request

import qrtunnel.utils
from qrtunnel.server import FileTransferHandler
from qrtunnel.utils import get_public_ip


def test_get_public_ip(monkeypatch):
    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            return b"203.0.113.195\n"

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=2.0: FakeResponse())

    # Reset cached ip
    qrtunnel.utils._CACHED_PUBLIC_IP = None

    ip = get_public_ip()
    assert ip == "203.0.113.195"


def test_check_auth_with_valid_auth_query_token():
    handler = FileTransferHandler.__new__(FileTransferHandler)
    handler.client_address = ("192.168.1.55", 54321)
    handler.path = "/?auth=secret-transfer-token-123"
    handler.headers = {}
    FileTransferHandler.authorized_sessions = {"secret-transfer-token-123"}

    assert handler.check_auth() is True


def test_check_auth_with_invalid_auth_query_token():
    handler = FileTransferHandler.__new__(FileTransferHandler)
    handler.client_address = ("192.168.1.55", 54321)
    handler.path = "/?auth=invalid-token"
    handler.headers = {}
    FileTransferHandler.authorized_sessions = {"secret-transfer-token-123"}

    assert handler.check_auth() is False


def test_is_same_network_ipv4(monkeypatch):
    qrtunnel.utils._CACHED_PUBLIC_IP = "203.0.113.195"
    from qrtunnel.utils import is_same_network

    # Client matching public WAN IP
    assert is_same_network("203.0.113.195", "192.168.1.5") is True
    # Client with different public IP
    assert is_same_network("198.51.100.22", "192.168.1.5") is False
    # Direct LAN client
    assert is_same_network("192.168.1.88", "192.168.1.5") is True


def test_is_same_network_ipv6(monkeypatch):
    import ipaddress

    monkeypatch.setattr(
        qrtunnel.utils,
        "get_host_ipv6_subnets",
        lambda: [ipaddress.ip_network("2401:4900:cade:b472::/64", strict=False)],
    )
    from qrtunnel.utils import is_same_network

    # Matching IPv6 /64 prefix
    assert is_same_network("2401:4900:cade:b472:1234:5678:9abc:def0", "192.168.1.5") is True
    # Different IPv6 subnet
    assert is_same_network("2606:4700:4700::1111", "192.168.1.5") is False


def test_is_tunnel_request():
    handler = FileTransferHandler.__new__(FileTransferHandler)
    handler.headers = {"CF-Connecting-IP": "203.0.113.195"}
    assert handler.is_tunnel_request() is True

    handler.headers = {}
    assert handler.is_tunnel_request() is False


def test_check_auth_rejects_unauthenticated_tunnel_request():
    handler = FileTransferHandler.__new__(FileTransferHandler)
    handler.client_address = ("127.0.0.1", 54321)
    handler.path = "/download/secret.pdf"
    handler.headers = {"CF-Connecting-IP": "203.0.113.195"}
    FileTransferHandler.authorized_sessions = set()
    assert handler.check_auth() is False


def test_is_local_request_rejects_tunnel_forwarded_traffic():
    handler = FileTransferHandler.__new__(FileTransferHandler)
    handler.client_address = ("127.0.0.1", 54321)
    handler.headers = {"X-Forwarded-For": "198.51.100.1"}
    handler.public_url = None
    assert handler.is_local_request() is False

    handler.headers = {}
    assert handler.is_local_request() is True


def test_get_upload_success_page_light_theme():
    handler = FileTransferHandler.__new__(FileTransferHandler)
    html = handler.get_upload_success_page("document.pdf")
    assert "document.pdf" in html
    assert "#f8fafc" in html  # Light theme background
    assert "Upload Complete" in html


def test_get_real_client_ip_validates_ip_format():
    handler = FileTransferHandler.__new__(FileTransferHandler)
    handler.client_address = ("127.0.0.1", 54321)

    # Valid IPv4 and IPv6 forwarded headers
    handler.headers = {"X-Forwarded-For": "203.0.113.195, 10.0.0.1"}
    assert handler.get_real_client_ip() == "203.0.113.195"

    handler.headers = {"CF-Connecting-IP": "2001:db8::1"}
    assert handler.get_real_client_ip() == "2001:db8::1"

    # Malicious XSS or non-IP input in header must be rejected and fall back to socket IP
    handler.headers = {"X-Forwarded-For": "<script>alert(1)</script>"}
    assert handler.get_real_client_ip() == "127.0.0.1"


def test_login_rate_limiting_and_lockout():
    import io
    from unittest.mock import MagicMock

    from qrtunnel.config import Config

    handler = FileTransferHandler.__new__(FileTransferHandler)
    handler.client_address = ("198.51.100.2", 54321)
    handler.headers = {"Content-Length": "13"}
    handler.authorized_sessions = set()
    handler.close_connection = False

    responses = []
    handler.send_response = lambda code: responses.append(code)
    handler.send_header = MagicMock()
    handler.end_headers = MagicMock()
    handler.wfile = io.BytesIO()

    Config.OTP = "4242"
    for _ in range(5):
        handler.rfile = io.BytesIO(b"password=0000")
        handler.handle_login()

    assert 403 in responses
    assert 429 in responses

    # 6th attempt should be locked out with 429 even with valid password
    responses.clear()
    handler.rfile = io.BytesIO(b"password=4242")
    handler.handle_login()
    assert responses == [429]


def test_recipient_listener_rejects_control_and_unrelated_upload_paths():
    from types import SimpleNamespace
    from unittest.mock import Mock

    handler = FileTransferHandler.__new__(FileTransferHandler)
    handler.server = SimpleNamespace(admin_origin=None)
    handler.client_address = ("127.0.0.1", 54321)
    handler.headers = {"Host": "127.0.0.1:6969"}
    handler.send_error = Mock()
    handler.handle_sender_stop = Mock()
    handler.handle_upload = Mock()
    handler.upload_mode = True

    handler.path = "/api/sender/stop"
    handler.do_POST()
    handler.send_error.assert_called_once_with(404)
    handler.handle_sender_stop.assert_not_called()
    handler.handle_upload.assert_not_called()


def test_host_mutation_requires_matching_origin_and_credential():
    from types import SimpleNamespace
    from unittest.mock import Mock

    handler = FileTransferHandler.__new__(FileTransferHandler)
    handler.server = SimpleNamespace(
        admin_origin="http://127.0.0.1:6969", admin_token="admin-session"
    )
    handler.client_address = ("127.0.0.1", 54321)
    handler.path = "/api/sender/stop"
    handler.headers = {"Host": "127.0.0.1:6969", "Cookie": "qrtunnel_admin=admin-session"}
    handler.send_error = Mock()
    handler.handle_sender_stop = Mock()

    handler.headers["Origin"] = "https://unrelated.example"
    handler.do_POST()
    handler.send_error.assert_called_once_with(403)
    handler.handle_sender_stop.assert_not_called()

    handler.send_error.reset_mock()
    handler.headers["Origin"] = handler.server.admin_origin
    handler.headers.pop("Cookie")
    handler.do_POST()
    handler.send_error.assert_called_once_with(403)
    handler.handle_sender_stop.assert_not_called()

    handler.headers["Cookie"] = "qrtunnel_admin=admin-session"
    handler.do_POST()
    handler.handle_sender_stop.assert_called_once()
