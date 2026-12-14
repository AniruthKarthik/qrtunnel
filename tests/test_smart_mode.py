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


def test_recipient_session_rejects_bearer_tokens_in_urls():
    from qrtunnel.sync import sender_sync

    sender_sync.recipient_auth.reset("1234")
    _, token = sender_sync.recipient_auth.login("192.168.1.55", "1234")
    handler = FileTransferHandler.__new__(FileTransferHandler)
    handler.client_address = ("192.168.1.55", 54321)
    handler.path = f"/?auth={token}"
    handler.headers = {}
    assert handler.check_auth() is False

    handler.headers["Cookie"] = f"qrtunnel_recipient={token}"
    assert handler.check_auth() is True
    sender_sync.recipient_auth.reset("1234")
    assert handler.check_auth() is False


def test_recipient_auth_expires_and_disables_unset_pin(monkeypatch):
    from qrtunnel.auth import RecipientAuth

    auth = RecipientAuth()
    assert auth.login("192.168.1.1", "")[0] == 503
    auth.reset("1234")
    monkeypatch.setattr("qrtunnel.auth.time.monotonic", lambda: 10.0)
    assert auth.login("192.168.1.1", "１２３４")[0] == 403
    status, credential = auth.login("192.168.1.1", "1234")
    assert status == 303
    assert auth.authorizes(credential)
    monkeypatch.setattr("qrtunnel.auth.time.monotonic", lambda: 10 + auth.token_lifetime)
    assert not auth.authorizes(credential)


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


def test_login_identity_uses_socket_peer():
    handler = FileTransferHandler.__new__(FileTransferHandler)
    handler.client_address = ("192.168.1.55", 54321)
    handler.headers = {"X-Forwarded-For": "203.0.113.195, 10.0.0.1"}
    assert handler.get_real_client_ip() == "192.168.1.55"


def test_login_rate_limiting_and_lockout():
    import io
    from unittest.mock import MagicMock

    from qrtunnel.sync import sender_sync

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

    sender_sync.recipient_auth.reset("4242")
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


def test_concurrent_recipient_login_attempts_share_lockout():
    from concurrent.futures import ThreadPoolExecutor

    from qrtunnel.auth import RecipientAuth

    auth = RecipientAuth()
    auth.reset("4242")
    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(lambda _: auth.login("192.168.1.55", "0000")[0], range(20)))
    assert statuses.count(403) == 4
    assert statuses.count(429) == 16
    assert auth.login("192.168.1.55", "4242") == (429, None)
    assert auth.login("192.168.1.56", "4242")[0] == 303


def test_attachment_names_are_ascii_on_the_wire_and_preserve_unicode():
    from unittest.mock import Mock

    handler = FileTransferHandler.__new__(FileTransferHandler)
    handler.send_header = Mock()
    handler.send_attachment_header('café "notes".txt')
    value = handler.send_header.call_args_list[0].args[1]
    assert value.isascii()
    assert "filename*=UTF-8''caf%C3%A9%20%22notes%22.txt" in value


def test_download_rechecks_credentials_when_taking_the_share_snapshot():
    from unittest.mock import Mock

    handler = FileTransferHandler.__new__(FileTransferHandler)
    handler.path = "/download/new-share.bin"
    handler.upload_mode = False
    handler.check_auth = Mock(side_effect=[True, False])
    handler.send_error = Mock()
    handler.serve_single_file = Mock()

    handler.do_GET()

    handler.send_error.assert_called_once_with(403)
    handler.serve_single_file.assert_not_called()
