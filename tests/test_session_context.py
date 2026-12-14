from pathlib import Path

from qrtunnel.server import FileTransferHandler, ThreadingHTTPServer
from qrtunnel.sync import SenderSync, TransferConfig


def test_server_contexts_keep_auth_and_transfer_destinations_separate(tmp_path):
    send = tmp_path / "send.bin"
    send.write_bytes(b"first context")
    receive = tmp_path / "receive"
    receive.mkdir()
    one = SenderSync(config_dir=tmp_path / "one")
    two = SenderSync(config_dir=tmp_path / "two", receive_dir=receive)
    one.initialize(9000, "1234")
    two.initialize(9001, "4321")
    one.set_active_transfer(True, [str(send)], "LAN", 9000, "", "1234")
    two.set_active_transfer(False, [], "LAN", 9001, "", "4321")
    first = ThreadingHTTPServer(("127.0.0.1", 9000), FileTransferHandler, False, session=one)
    second = ThreadingHTTPServer(("127.0.0.1", 9001), FileTransferHandler, False, session=two)
    try:
        handlers = []
        for server in (first, second):
            handler = FileTransferHandler.__new__(FileTransferHandler)
            handler.server = server
            handlers.append(handler)
        a, b = handlers
        assert a.transfer.paths == (str(send),)
        assert b.transfer == TransferConfig(upload_mode=True)
        assert b.receive_dir == receive
        assert a.receive_dir == Path.cwd()
        _, token = one.recipient_auth.login("127.0.0.1", "1234")
        a.headers = b.headers = {"Cookie": f"qrtunnel_recipient={token}"}
        assert a.check_auth()
        assert not b.check_auth()
    finally:
        first.server_close()
        second.server_close()
        one.shutdown_all_servers()
        two.shutdown_all_servers()
