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


def test_progress_queue_coalesces_and_preserves_close():
    session = SenderSync()
    events, state = session.subscribe_snapshot()
    with session.activity("send") as first, session.activity("receive") as second:
        for step in range(200):
            session.update_progress("first", step, 300, transfer_id=first, direction="send")
        session.update_progress("second", 10, 20, transfer_id=second, direction="receive")
        assert events.qsize() == 2
        snap = session.get_state()
        assert snap["event_version"] > state["event_version"]
        assert snap["transfers"][first]["transferred"] == 199
        assert snap["transfers"][second]["direction"] == "receive"
    session.close_from_terminal()
    assert "event: close" in events.get_nowait()
    assert events.empty()


def test_watchdog_waits_for_an_inflight_transfer(monkeypatch):
    import time

    session = SenderSync()
    monkeypatch.setattr(session, "HEARTBEAT_TIMEOUT", 0.05)
    session.initialize(9000, "1234")
    try:
        with session.activity("receive"):
            session.record_heartbeat()
            time.sleep(0.55)
            assert not session.is_closed()
        assert session.shutdown_event.wait(2)
    finally:
        session.shutdown_all_servers()


def test_bounded_channels_leave_control_capacity(tmp_path):
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        FileTransferHandler,
        False,
        session=SenderSync(config_dir=tmp_path),
    )
    try:
        from contextlib import ExitStack

        with ExitStack() as stack:
            for _ in range(server.MAX_TRANSFERS):
                assert stack.enter_context(server.channel("file"))
            assert not stack.enter_context(server.channel("file"))
            assert stack.enter_context(server.channel("events"))
            assert server._slots.acquire(blocking=False)
            server._slots.release()
    finally:
        server.server_close()
