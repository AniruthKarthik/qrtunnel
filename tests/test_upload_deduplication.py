import errno
import io
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest

from qrtunnel.server import FileTransferHandler


def upload_handler(files):
    boundary = "test-upload-boundary"
    body = (
        b"".join(
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n\r\n'.encode()
            + data
            + b"\r\n"
            for name, data in files
        )
        + f"--{boundary}--\r\n".encode()
    )
    handler = FileTransferHandler.__new__(FileTransferHandler)
    handler.headers = {
        "Content-Length": str(len(body)),
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    }
    handler.rfile = io.BytesIO(body)
    handler.wfile = io.BytesIO()
    handler.send_response = Mock()
    handler.send_header = Mock()
    handler.end_headers = Mock()
    handler.send_error = Mock()
    handler.print_progress = Mock()
    handler.client_address = ("127.0.0.1", 55555)
    return handler


@pytest.fixture(autouse=True)
def upload_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    history = Mock()
    monkeypatch.setattr("qrtunnel.server.log_transfer", history)
    return history


def test_simultaneous_uploads_preserve_original_and_each_other():
    Path("report.txt").write_bytes(b"original content")
    handlers = [upload_handler([("report.txt", body)]) for body in (b"first", b"second")]
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(FileTransferHandler.handle_upload, handlers))

    assert Path("report.txt").read_bytes() == b"original content"
    assert {path.read_bytes() for path in Path.cwd().glob("report (*).txt")} == {
        b"first",
        b"second",
    }
    for handler in handlers:
        handler.send_response.assert_called_once_with(200)


def test_truncated_multipart_does_not_publish_finished_parts(upload_directory):
    handler = upload_handler([("first.txt", b"first"), ("second.txt", b"second")])
    handler.rfile = io.BytesIO(handler.rfile.getvalue()[:-12])
    handler.handle_upload()
    assert handler.send_error.call_args.args[0] == 400
    assert list(Path.cwd().iterdir()) == []
    upload_directory.assert_not_called()


def test_publication_failure_rolls_back_only_this_batch(monkeypatch, upload_directory):
    import os

    field = "rename" if os.name == "nt" else "link"
    original_publish = getattr(os, field)

    def fail_second(source, destination):
        if Path(destination).name == "second.txt":
            raise OSError(errno.ENOSPC, "disk full")
        original_publish(source, destination)

    monkeypatch.setattr(os, field, fail_second)
    handler = upload_handler([("first.txt", b"first"), ("second.txt", b"second")])
    handler.handle_upload()
    assert handler.send_error.call_args.args[0] == 507
    assert list(Path.cwd().iterdir()) == []
    upload_directory.assert_not_called()


def test_upload_rejects_reserved_name_and_accepts_empty_regular_file():
    rejected = upload_handler([("NUL.txt", b"")])
    rejected.handle_upload()
    assert rejected.send_error.call_args.args[0] == 400
    assert list(Path.cwd().iterdir()) == []

    accepted = upload_handler([("empty.txt", b"")])
    accepted.handle_upload()
    accepted.send_response.assert_called_once_with(200)
    assert Path("empty.txt").read_bytes() == b""


@pytest.mark.parametrize(
    ("header", "value", "expected"),
    [
        ("Content-Length", "-1", 400),
        ("Content-Length", "999999999999999999999999999999", 413),
        ("Transfer-Encoding", "chunked", 400),
        ("Content-Type", "text/plain", 415),
    ],
)
def test_upload_rejects_invalid_framing_before_publication(header, value, expected):
    handler = upload_handler([("report.txt", b"text")])
    handler.headers[header] = value
    handler.handle_upload()
    assert handler.send_error.call_args.args[0] == expected
    assert handler.close_connection
    assert list(Path.cwd().iterdir()) == []


def test_upload_file_budget_keeps_the_entire_batch_private(monkeypatch):
    from qrtunnel.config import Config

    monkeypatch.setattr(Config, "MAX_UPLOAD_FILES", 1)
    handler = upload_handler([("first.txt", b"first"), ("second.txt", b"second")])
    handler.handle_upload()
    assert handler.send_error.call_args.args[0] == 413
    assert list(Path.cwd().iterdir()) == []
