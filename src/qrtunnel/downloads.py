"""File response reads and completed byte-range tracking."""

import errno
import os
import re
import select
import stat
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager

SEND_FILE_FALLBACK = {
    value
    for name in ("EINVAL", "ENOSYS", "ENOTSUP", "EOPNOTSUPP", "EXDEV", "ENOTSOCK")
    if (value := getattr(errno, name, None)) is not None
}


def file_identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def open_regular_file(path):
    def opener(filename, flags):
        return os.open(filename, flags | getattr(os, "O_NONBLOCK", 0))

    with open(path, "rb", opener=opener) as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, "Expected a regular file", path)
        yield source, info


def parse_byte_range(header, size):
    if not header:
        return None
    match = re.fullmatch(r"bytes=([0-9]*)-([0-9]*)", header.strip(), flags=re.IGNORECASE)
    if not match or not any(match.groups()):
        return None

    def limit(value):
        digits = value.lstrip("0") or "0"
        return min(int(digits), size) if len(digits) <= len(str(size)) else size

    first, last = match.groups()
    if size == 0:
        return False
    if not first:
        suffix = limit(last)
        return (size - suffix, size - 1) if suffix else False
    start = limit(first)
    end = min(size - 1, limit(last)) if last else size - 1
    return (start, end) if start <= end else False


def write_file_span(source, start, length, writer, on_progress, output_fd=None, timeout=None):
    sent = 0
    chunk_size = 1024 * 1024
    if output_fd is not None:
        while sent < length:
            try:
                count = os.sendfile(
                    output_fd, source.fileno(), start + sent, min(chunk_size, length - sent)
                )
            except BlockingIOError:
                if not select.select([], [output_fd], [], timeout)[1]:
                    raise TimeoutError("Download socket did not become writable.") from None
                continue
            except OSError as error:
                if error.errno not in SEND_FILE_FALLBACK:
                    raise
                break
            if not count:
                raise EOFError("File ended before the advertised length.")
            sent += count
            on_progress(sent)

    if sent < length:
        source.seek(start + sent)
        while sent < length:
            data = source.read(min(chunk_size, length - sent))
            if not data:
                raise EOFError("File ended before the advertised length.")
            if writer.write(data) != len(data):
                raise OSError("Incomplete download write.")
            sent += len(data)
            on_progress(sent)
    writer.flush()


class ActiveTransferTracker:
    """Track unique, successfully written ranges for each recipient and version."""

    def __init__(self, capacity=256, lifetime=900):
        self._lock = threading.Lock()
        self._transfers = OrderedDict()
        self.capacity = capacity
        self.lifetime = lifetime

    def record_range(self, key, start, end, size):
        with self._lock:
            now = time.monotonic()
            while self._transfers:
                oldest = next(iter(self._transfers))
                if self._transfers[oldest][0] + self.lifetime > now:
                    break
                self._transfers.popitem(last=False)
            _, previous = self._transfers.pop(key, (now, []))
            ranges = []
            for left, right in sorted([*previous, (start, end)]):
                if ranges and ranges[-1][1] + 1 >= left:
                    ranges[-1] = (ranges[-1][0], max(right, ranges[-1][1]))
                else:
                    ranges.append((left, right))

            # Bound the storage needed even for very fragmented downloads.
            if len(ranges) > 256:
                ranges = [(start, end)]
            self._transfers[key] = now, ranges
            if len(self._transfers) > self.capacity:
                self._transfers.popitem(last=False)

            covered = sum(right - left + 1 for left, right in ranges)
            return covered, covered == size and previous != [(0, size - 1)]
