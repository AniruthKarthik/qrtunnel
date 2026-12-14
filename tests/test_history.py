from qrtunnel.config import Config
from qrtunnel.history import load_history, log_transfer


def test_log_transfer_writes_history(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "CONFIG_DIR", tmp_path)

    log_transfer("file.txt", 8, "192.168.1.10", "send")

    entries = load_history()
    assert len(entries) == 1
    assert entries[0]["filename"] == "file.txt"
    assert entries[0]["size"] == 8
    assert entries[0]["client_ip"] == "192.168.1.10"
    assert entries[0]["direction"] == "send"


def test_concurrent_log_transfer(tmp_path, monkeypatch):
    """Verify concurrent log_transfer calls from multiple threads do not drop entries."""
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setattr(Config, "CONFIG_DIR", tmp_path)

    def worker(i):
        log_transfer(f"file_{i}.txt", i * 100, "192.168.1.10", "send")

    with ThreadPoolExecutor(max_workers=10) as executor:
        list(executor.map(worker, range(30)))

    entries = load_history()
    assert len(entries) == 30


def test_legacy_history_migrates_once_and_pages_with_retention(tmp_path):
    import json

    from qrtunnel.history import HistoryStore

    legacy = tmp_path / "history.json"
    legacy.write_text(json.dumps([{"filename": str(i), "size": i} for i in range(6)]))
    history = HistoryStore(tmp_path, retention=4)
    page, cursor = history.page(limit=2)
    assert [row["filename"] for row in page] == ["4", "5"]
    page, cursor = history.page(limit=2, before=cursor)
    assert [row["filename"] for row in page] == ["2", "3"]
    assert cursor is None
    history.clear()
    assert history.page() == ([], None)
    assert legacy.is_file()


def test_history_writers_in_separate_processes(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    from qrtunnel.history import HistoryStore

    source = str(Path(__file__).resolve().parents[1] / "src")
    env = {**os.environ, "PYTHONPATH": source}
    code = (
        "import sys; from qrtunnel.history import HistoryStore; "
        "store=HistoryStore(sys.argv[1]); "
        "[store.record(sys.argv[2] + str(i), i, '127.0.0.1', 'send') for i in range(15)]"
    )
    with subprocess.Popen([sys.executable, "-c", code, str(tmp_path), "one"], env=env) as first:
        subprocess.run(
            [sys.executable, "-c", code, str(tmp_path), "two"], env=env, check=True, timeout=10
        )
        assert first.wait(timeout=10) == 0
    rows, _ = HistoryStore(tmp_path).page()
    assert len(rows) == 30


def test_interrupted_history_migration_is_retryable(tmp_path, monkeypatch):
    import json

    import pytest

    from qrtunnel.history import HistoryStore

    (tmp_path / "history.json").write_text(json.dumps([{"filename": "old.bin", "size": 10}]))
    store = HistoryStore(tmp_path)

    def broken_rows(rows):
        yield ("", "send", rows[0]["filename"], 10, "", None)
        raise OSError("interrupted")

    with monkeypatch.context() as temporary:
        temporary.setattr(store, "legacy_rows", broken_rows)
        with pytest.raises(OSError, match="interrupted"):
            store.page()
    assert [row["filename"] for row in store.page()[0]] == ["old.bin"]
