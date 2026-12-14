import pytest

from qrtunnel.app import validate_send_paths


def test_validate_send_paths_resolves_existing_files(tmp_path):
    source = tmp_path / "file.txt"
    source.write_text("data")

    assert validate_send_paths([source]) == [str(source.resolve())]


def test_validate_send_paths_rejects_missing_files(tmp_path):
    with pytest.raises(SystemExit):
        validate_send_paths([tmp_path / "missing.txt"])


def test_parse_args_preserves_numeric_named_existing_files(tmp_path, monkeypatch):
    """Ensure existing files with numeric dash names are not stripped as port shorthand."""
    from qrtunnel.app import parse_args

    numeric_file = tmp_path / "-8080"
    numeric_file.write_text("data")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["qrtunnel", "send", "-8080"])
    args, port = parse_args()
    assert "-8080" in args.files
    assert port == 6969


def test_ctrl_c_at_confirmation_does_not_start_a_transfer(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from qrtunnel import app

    path = tmp_path / "file.txt"
    path.write_text("data")
    monkeypatch.setattr("sys.argv", ["qrtunnel", "send", str(path)])
    launch = Mock()
    monkeypatch.setattr(app, "launch_server", launch)
    monkeypatch.setattr("builtins.input", Mock(side_effect=KeyboardInterrupt))
    app.main()
    launch.assert_not_called()


def test_send_rejects_named_pipe(tmp_path):
    import os

    if not hasattr(os, "mkfifo"):
        pytest.skip("named pipes unavailable")
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    with pytest.raises(SystemExit):
        validate_send_paths([pipe])


def test_picker_handles_files_disappearing_after_listing(tmp_path, monkeypatch):
    from qrtunnel import tui

    monkeypatch.setattr(tui, "_list_dir", lambda _: ([], ["gone.txt"]))
    lines, items = tui.draw_files(1, str(tmp_path), [], 0)
    assert any("gone.txt" in line and "unavailable" in line for line in lines)
    assert items[-1][2] == "file"


def test_headless_wait_does_not_poll_keyboard(monkeypatch):
    import threading
    from unittest.mock import Mock

    from qrtunnel import app

    stop = threading.Event()
    sync = Mock(is_closed=stop.is_set)
    sync.shutdown_event.wait.side_effect = lambda timeout: stop.set()
    keyboard = Mock()
    monkeypatch.setattr(app, "stdin_is_terminal", lambda: False)
    monkeypatch.setattr(app, "sender_sync", sync)
    monkeypatch.setattr(app, "read_key", keyboard)
    app.wait_for_session(10)
    sync.shutdown_event.wait.assert_called_once()
    keyboard.assert_not_called()
