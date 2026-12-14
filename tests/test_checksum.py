import hashlib

from qrtunnel.utils import sha256_file


def test_sha256_file(tmp_path):
    path = tmp_path / "sample.txt"
    path.write_bytes(b"qrtunnel")

    assert sha256_file(path) == hashlib.sha256(b"qrtunnel").hexdigest()


def test_concurrent_checksum_reads_share_the_hash(tmp_path, monkeypatch):
    import time
    from concurrent.futures import ThreadPoolExecutor

    path = tmp_path / "shared.bin"
    path.write_bytes(b"same bytes")
    original = hashlib.sha256
    expected = original(b"same bytes").hexdigest()
    calls = []

    def slow_sha256():
        calls.append(True)
        time.sleep(0.05)
        return original()

    monkeypatch.setattr("qrtunnel.utils.hashlib.sha256", slow_sha256)
    with ThreadPoolExecutor(max_workers=8) as workers:
        assert list(workers.map(sha256_file, [path] * 8)) == [expected] * 8
    assert len(calls) == 1
