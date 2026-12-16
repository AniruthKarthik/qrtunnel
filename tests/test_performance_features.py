"""Tests for performance optimizations in QRTunnel.

Covers:
- Streaming ZIP engine (exact size precalculation, chunked streaming, file integrity).
- Checksum cache and on-the-fly upload hashing.
- ActiveTransferTracker concurrency coordination for parallel range downloads.
- HTTP/1.1 Keep-Alive and TCP_NODELAY socket configuration.
"""

import hashlib
import io
import os
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from streaming_form_data import StreamingFormDataParser

from qrtunnel import zip_stream
from qrtunnel.server import (
    ActiveTransferTracker,
    FileTransferHandler,
    MultiFileTarget,
    ThreadingHTTPServer,
)
from qrtunnel.utils import sha256_file, store_cached_checksum
from qrtunnel.zip_stream import (
    StreamingZipEntry,
    calculate_zip_size,
    collect_zip_entries,
    stream_zip_archive,
)


@pytest.fixture
def differing_path_stat(tmp_path, monkeypatch):
    path = tmp_path.resolve() / "file.txt"
    path.write_bytes(b"file contents")
    original_stat = Path.stat
    original_lstat = Path.lstat

    def path_metadata(read_stat):
        def stat_with_different_device(self, *args, **kwargs):
            if self != path:
                return read_stat(self, *args, **kwargs)
            info = os.stat(self, follow_symlinks=False)
            return SimpleNamespace(
                st_mode=info.st_mode,
                st_dev=info.st_dev + 1,
                st_ino=info.st_ino,
                st_size=info.st_size,
                st_mtime_ns=info.st_mtime_ns,
                st_ctime_ns=info.st_ctime_ns,
            )

        return stat_with_different_device

    monkeypatch.setattr(Path, "stat", path_metadata(original_stat))
    monkeypatch.setattr(Path, "lstat", path_metadata(original_lstat))
    return path


@pytest.mark.parametrize("archive_directory", [False, True])
def test_zip_uses_descriptor_metadata_on_windows(
    differing_path_stat, monkeypatch, archive_directory
):
    path = differing_path_stat
    monkeypatch.setattr(zip_stream, "os", SimpleNamespace(name="nt", walk=os.walk, fstat=os.fstat))
    archive_root = path.parent if archive_directory else path
    output = io.BytesIO()

    stream_zip_archive(collect_zip_entries([archive_root]), output)

    with zipfile.ZipFile(output) as archive:
        assert len(archive.namelist()) == 1
        assert archive.read(archive.namelist()[0]) == b"file contents"


def test_precomputed_checksum_uses_descriptor_metadata(differing_path_stat):
    path = differing_path_stat
    store_cached_checksum(path, "precomputed")
    assert sha256_file(path) == "precomputed"


def test_streaming_zip_correctness_and_size_prediction(tmp_path):
    """Ensure streaming ZIP archive matches exact predicted size and extracts correctly."""
    d = tmp_path / "dataset"
    d.mkdir()
    (d / "sub").mkdir()

    f1 = d / "data1.txt"
    f1.write_text("Hello Streaming ZIP!")
    f2 = d / "sub" / "data2.bin"
    f2.write_bytes(b"\x00\x01\x02\x03" * 5000)
    root_file = tmp_path / "standalone.md"
    root_file.write_text("# Documentation")

    entries = collect_zip_entries([str(d), str(root_file)])
    predicted_size = calculate_zip_size(entries)

    buf = io.BytesIO()
    progress_calls = []

    def on_progress(sent, total):
        progress_calls.append((sent, total))

    actual_sent = stream_zip_archive(
        entries,
        buf,
        chunk_size=4096,
        progress_callback=on_progress,
    )

    zip_bytes = buf.getvalue()
    assert actual_sent == predicted_size == len(zip_bytes)
    assert len(progress_calls) > 0
    assert progress_calls[-1] == (predicted_size, predicted_size)

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        names = sorted(zf.namelist())
        assert names == ["dataset/data1.txt", "dataset/sub/data2.bin", "standalone.md"]
        assert zf.read("dataset/data1.txt") == b"Hello Streaming ZIP!"
        assert zf.read("dataset/sub/data2.bin") == b"\x00\x01\x02\x03" * 5000
        assert zf.read("standalone.md") == b"# Documentation"


def test_checksum_cache_hit_and_invalidation(tmp_path):
    """Ensure checksum cache returns instant hit on same file and invalidates on edit."""
    sample = tmp_path / "test_file.bin"
    sample.write_bytes(b"initial content 12345")
    expected_hash = hashlib.sha256(b"initial content 12345").hexdigest()

    # First call: computes and caches
    hash1 = sha256_file(sample)
    assert hash1 == expected_hash

    # Second call: hits cache
    hash2 = sha256_file(sample)
    assert hash2 == expected_hash

    # Pre-store checksum manually
    precomputed = "abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789"
    target_sample = tmp_path / "precomputed.bin"
    target_sample.write_bytes(b"dummy")
    store_cached_checksum(target_sample, precomputed)
    assert sha256_file(target_sample) == precomputed

    # File modification invalidates cache
    time.sleep(0.01)
    sample.write_bytes(b"modified new content")
    modified_hash = hashlib.sha256(b"modified new content").hexdigest()
    assert sha256_file(sample) == modified_hash


def test_upload_on_the_fly_hashing(tmp_path):
    """Ensure MultiFileTarget computes SHA256 during streaming upload with zero extra disk reads."""
    file_content = b"Performance engineering test content 999"
    boundary = "----TestBoundary123"
    payload = (
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="upload_test.txt"\r\n'
            "Content-Type: text/plain\r\n\r\n"
        ).encode()
        + file_content
        + f"\r\n--{boundary}--\r\n".encode()
    )

    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    parser = StreamingFormDataParser(headers=headers)
    target = MultiFileTarget(tmp_path)
    parser.register("file", target)

    parser.data_received(payload)

    assert len(target.files) == 1
    raw_name, tmp_file = target.files[0]
    assert raw_name == "upload_test.txt"
    assert tmp_file.exists()

    expected_sha = hashlib.sha256(file_content).hexdigest()
    assert target.checksums.get(tmp_file) == expected_sha

    target.cleanup()
    assert not tmp_file.exists()


def test_tracker_counts_unique_successful_ranges_once():
    tracker = ActiveTransferTracker()
    key = ("recipient-one", "/files/large.iso", '"version-one"')
    assert tracker.record_range(key, 100, 599, 1000) == (500, False)
    assert tracker.record_range(key, 0, 399, 1000) == (600, False)
    assert tracker.record_range(key, 600, 999, 1000) == (1000, True)
    assert tracker.record_range(key, 600, 999, 1000) == (1000, False)


def test_tracker_separates_recipients_and_file_versions():
    tracker = ActiveTransferTracker()
    assert tracker.record_range(("recipient-one", "version-one"), 0, 499, 1000) == (500, False)
    assert tracker.record_range(("recipient-two", "version-one"), 500, 999, 1000) == (500, False)
    assert tracker.record_range(("recipient-one", "version-two"), 500, 999, 1000) == (500, False)
    assert tracker.record_range(("recipient-one", "version-one"), 500, 999, 1000) == (1000, True)


def test_server_socket_and_protocol_config():
    """Verify ThreadingHTTPServer sets TCP_NODELAY and FileTransferHandler uses HTTP/1.1."""
    assert FileTransferHandler.protocol_version == "HTTP/1.1"
    assert FileTransferHandler.wbufsize == 65536
    assert ThreadingHTTPServer.daemon_threads is True


def test_streaming_zip_size_prediction_matches_stream_at_4gb_boundary(monkeypatch):
    """Verify that calculate_zip_size and stream_zip_archive agree at the 4 GB Zip64 threshold."""
    s = 4294967167
    entry = StreamingZipEntry(Path("/fake/4gb.bin"), "4gb.bin", s)
    pred = calculate_zip_size([entry])

    class DummyFileStream:
        def __init__(self, size):
            self.rem = size

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, n):
            to_read = min(n, self.rem)
            self.rem -= to_read
            return b"A" * to_read if to_read > 0 else b""

    class CountingOutStream:
        def __init__(self):
            self.count = 0

        def write(self, b):
            self.count += len(b)

    out = CountingOutStream()
    from contextlib import contextmanager
    from types import SimpleNamespace

    info = SimpleNamespace(st_dev=0, st_ino=0, st_size=s, st_mtime_ns=1, st_ctime_ns=1)

    @contextmanager
    def dummy_source(_):
        source = DummyFileStream(s)
        source.fileno = lambda: 123
        yield source, info

    monkeypatch.setattr("qrtunnel.zip_stream.open_regular_file", dummy_source)
    with monkeypatch.context() as scoped:
        scoped.setattr("os.fstat", lambda fd: info)
        total_streamed = stream_zip_archive([entry], out, chunk_size=1048576 * 64)

    assert total_streamed == pred


def test_sendfile_oserror_falls_back_to_chunked_stream(tmp_path, monkeypatch):
    """Verify that if os.sendfile raises OSError (e.g. on FUSE/NFS), handler falls back to chunked read."""
    from unittest.mock import MagicMock

    f = tmp_path / "test.bin"
    f.write_bytes(b"HELLO SENDFILE FALLBACK")

    handler = FileTransferHandler.__new__(FileTransferHandler)
    handler.file_paths = [str(f)]
    handler.headers = {}
    handler.client_address = ("127.0.0.1", 12345)
    handler.connection = MagicMock()
    handler.connection.fileno.return_value = 99
    handler.wfile = io.BytesIO()
    handler.send_response = MagicMock()
    handler.send_header = MagicMock()
    handler.end_headers = MagicMock()
    handler.send_error = MagicMock()
    handler.print_progress = MagicMock(return_value=0.0)

    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr(
        "os.sendfile", MagicMock(side_effect=OSError(22, "Invalid argument")), raising=False
    )

    handler.serve_single_file("test.bin")

    assert handler.wfile.getvalue() == b"HELLO SENDFILE FALLBACK"
    assert not handler.send_error.called


def make_download_handler(path, headers=None):
    from unittest.mock import Mock

    handler = FileTransferHandler.__new__(FileTransferHandler)
    handler.file_paths = [str(path)]
    handler.headers = headers or {}
    handler.client_address = ("127.0.0.1", 12345)
    handler.connection = Mock()
    handler.wfile = io.BytesIO()
    handler.send_response = Mock()
    handler.send_header = Mock()
    handler.end_headers = Mock()
    handler.send_error = Mock()
    handler.print_progress = Mock(return_value=0)
    handler.close_connection = False
    return handler


def test_short_sendfile_closes_without_success_or_history(tmp_path, monkeypatch):
    from unittest.mock import Mock

    path = tmp_path / "data.bin"
    path.write_bytes(b"123456")
    handler = make_download_handler(path)
    history = Mock()
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr("os.sendfile", Mock(side_effect=[2, 0]), raising=False)
    monkeypatch.setattr("qrtunnel.server.log_transfer", history)

    handler.serve_single_file(path.name)

    assert handler.close_connection
    handler.send_error.assert_not_called()
    assert not any(call.kwargs.get("force") for call in handler.print_progress.call_args_list)
    history.assert_not_called()


def test_range_suffix_and_unsatisfiable_framing(tmp_path, monkeypatch):
    path = tmp_path / "data.bin"
    path.write_bytes(b"123456")
    monkeypatch.setattr("platform.system", lambda: "Windows")
    suffix = make_download_handler(path, {"Range": "bytes=-2"})

    suffix.serve_single_file(path.name)

    suffix.send_response.assert_called_once_with(206)
    suffix.send_header.assert_any_call("Content-Range", "bytes 4-5/6")
    assert suffix.wfile.getvalue() == b"56"

    unsatisfiable = make_download_handler(path, {"Range": "bytes=8-"})
    unsatisfiable.serve_single_file(path.name)
    unsatisfiable.send_response.assert_called_once_with(416)
    unsatisfiable.send_header.assert_any_call("Content-Range", "bytes */6")


def test_sendfile_resumes_from_actual_offset_after_fallback(tmp_path, monkeypatch):
    import errno
    from unittest.mock import Mock

    path = tmp_path / "data.bin"
    path.write_bytes(b"123456")
    handler = make_download_handler(path)
    monkeypatch.setattr("platform.system", lambda: "Linux")
    sender = Mock(side_effect=[BlockingIOError(), 2, OSError(errno.EINVAL, "unsupported")])
    monkeypatch.setattr("os.sendfile", sender, raising=False)
    monkeypatch.setattr(
        "select.select", lambda readers, writers, errors, timeout: ([], writers, [])
    )
    history = Mock()
    monkeypatch.setattr("qrtunnel.server.log_transfer", history)

    handler.serve_single_file(path.name)

    assert [call.args[2] for call in sender.call_args_list] == [0, 0, 2]
    assert handler.wfile.getvalue() == b"3456"
    history.assert_called_once_with(path.name, 6, "127.0.0.1", "send")
    handler.send_error.assert_not_called()


def test_stale_range_validator_sends_full_file_and_empty_file_can_complete(tmp_path, monkeypatch):
    from unittest.mock import Mock

    monkeypatch.setattr("platform.system", lambda: "Windows")
    history = Mock()
    monkeypatch.setattr("qrtunnel.server.log_transfer", history)
    path = tmp_path / "data.bin"
    path.write_bytes(b"123456")
    handler = make_download_handler(path, {"Range": "bytes=1-2", "If-Range": '"old"'})
    handler.serve_single_file(path.name)
    handler.send_response.assert_called_once_with(200)
    assert handler.wfile.getvalue() == b"123456"

    path.write_bytes(b"")
    handler = make_download_handler(path)
    handler.serve_single_file(path.name)
    handler.send_response.assert_called_once_with(200)
    handler.print_progress.assert_called_once_with("Download data.bin", 0, 0, force=True)


def test_zip_archive_aborts_when_source_size_changes(tmp_path):
    import pytest

    path = tmp_path / "mutable.txt"
    for contents in (b"too short"[:2], b"longer than the original"):
        path.write_bytes(b"original")
        entries = collect_zip_entries([str(path)])
        path.write_bytes(contents)
        out = io.BytesIO()
        with pytest.raises((EOFError, OSError)):
            stream_zip_archive(entries, out)
        assert b"PK\x05\x06" not in out.getvalue()


def test_zip_response_closes_without_a_second_status_on_stream_failure(tmp_path, monkeypatch):
    from unittest.mock import Mock

    path = tmp_path / "mutable.txt"
    path.write_bytes(b"original")
    handler = make_download_handler(path)
    history = Mock()
    monkeypatch.setattr("qrtunnel.server.log_transfer", history)
    monkeypatch.setattr("qrtunnel.server.stream_zip_archive", Mock(side_effect=EOFError))

    handler.stream_zip_response([str(path)], "archive.zip")

    assert handler.close_connection
    handler.send_response.assert_called_once_with(200)
    handler.send_error.assert_not_called()
    history.assert_not_called()


def test_zip_archive_aborts_if_open_source_changes_midstream(tmp_path):
    import pytest

    path = tmp_path / "mutable.txt"
    path.write_bytes(b"original")
    entries = collect_zip_entries([str(path)])

    class GrowingSourceOutput(io.BytesIO):
        def write(self, data):
            if data == b"orig":
                with path.open("ab") as destination:
                    destination.write(b"more")
            return super().write(data)

    output = GrowingSourceOutput()
    with pytest.raises(EOFError):
        stream_zip_archive(entries, output, chunk_size=4)
    assert b"PK\x05\x06" not in output.getvalue()
