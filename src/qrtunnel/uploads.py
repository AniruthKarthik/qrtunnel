"""Stream multipart files privately and publish the completed batch."""

import hashlib
import os
import re
import tempfile
import uuid
from email.message import Message
from pathlib import Path

from streaming_form_data import StreamingFormDataParser
from streaming_form_data.parser import ParseFailedException
from streaming_form_data.targets import BaseTarget

from .streams import RequestBodyError


class MultiFileTarget(BaseTarget):
    """StreamingFormData target that handles multiple uploaded files with on-the-fly hashing."""

    def __init__(self, upload_dir, max_files=None):
        super().__init__()
        self.upload_dir = Path(upload_dir)
        self.files = []
        self.max_files = max_files
        self.checksums = {}
        self._current_fd = None
        self._current_tmp = None
        self._current_filename = None
        self._current_hasher = None

    def on_start(self):
        self._current_filename = self.multipart_filename
        if self._current_filename and self._current_filename.strip():
            if self.max_files is not None and len(self.files) >= self.max_files:
                raise RequestBodyError(413, "Too many uploaded files")
            self._current_tmp = self.upload_dir / f"upload_{uuid.uuid4().hex}.tmp"
            self._current_fd = open(self._current_tmp, "xb", buffering=1048576)
            self._current_hasher = hashlib.sha256()
        else:
            self._current_tmp = None
            self._current_fd = None
            self._current_hasher = None

    def on_data_received(self, chunk: bytes):
        if self._current_fd:
            self._current_fd.write(chunk)
            if self._current_hasher:
                self._current_hasher.update(chunk)

    def on_finish(self):
        if self._current_fd:
            self._current_fd.close()
            self._current_fd = None
            checksum = self._current_hasher.hexdigest() if self._current_hasher else None
            self._current_hasher = None
            if self._current_filename and self._current_filename.strip():
                self.files.append((self._current_filename, self._current_tmp))
                if checksum:
                    self.checksums[self._current_tmp] = checksum
            elif self._current_tmp and self._current_tmp.exists():
                try:
                    self._current_tmp.unlink()
                except Exception:
                    pass

    def cleanup(self):
        if self._current_fd:
            try:
                self._current_fd.close()
            except Exception:
                pass
            self._current_fd = None
        for _, tmp_path in self.files:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except Exception:
                    pass
        self.checksums.clear()
        if self._current_tmp and self._current_tmp.exists():
            try:
                self._current_tmp.unlink()
            except Exception:
                pass


def multipart_boundary(headers):
    message = Message()
    message["Content-Type"] = headers.get("Content-Type", "")
    if message.get_content_type() != "multipart/form-data":
        raise RequestBodyError(415, "Expected multipart/form-data")
    boundary = message.get_boundary() or ""
    if not re.fullmatch(r"[\x20-\x7e]{1,70}", boundary):
        raise RequestBodyError(400, "Invalid multipart boundary")
    return boundary.encode("ascii")


def normalize_filename(raw):
    name = raw.replace("\\", "/").rsplit("/", 1)[-1]
    device = name.split(".", 1)[0].rstrip().upper()
    if (
        not name.strip()
        or name.endswith((".", " "))
        or len(name.encode("utf-8")) > 240
        or re.search(r'[\x00-\x1f\x7f:*?"<>|]', name)
        or device in {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
        or re.fullmatch(r"(?:COM|LPT)[1-9¹²³]", device)
    ):
        raise RequestBodyError(400, "Invalid file name")
    return name


def publish_files(target, destination):
    items = [
        (normalize_filename(name), tmp, tmp.stat(), target.checksums[tmp])
        for name, tmp in target.files
    ]
    committed = []
    try:
        for name, tmp, stat, digest in items:
            candidate = destination / name
            stem, suffix = candidate.stem, candidate.suffix
            counter = 1
            while True:
                try:
                    if os.name == "nt":
                        os.rename(tmp, candidate)
                    else:
                        os.link(tmp, candidate)
                    break
                except FileExistsError:
                    candidate = destination / f"{stem} ({counter}){suffix}"
                    counter += 1
            committed.append((candidate, stat.st_size, digest, stat.st_dev, stat.st_ino))
    except OSError:
        for path, _, _, device, inode in reversed(committed):
            try:
                stat = path.lstat()
                if (stat.st_dev, stat.st_ino) == (device, inode):
                    path.unlink()
            except FileNotFoundError:
                pass
            except OSError as error:
                print(f"Could not roll back uploaded file {path}: {error}")
        raise
    return [(path, size, digest) for path, size, digest, _, _ in committed]


def receive_and_publish(stream, headers, length, boundary, destination, max_files, progress=None):
    ending = b"\r\n--" + boundary + b"--"
    tail_length = len(ending) + 2
    tail = b""
    received = 0
    with tempfile.TemporaryDirectory(prefix=".qrtunnel-upload-", dir=destination) as temp_path:
        target = MultiFileTarget(temp_path, max_files=max_files)
        try:
            parser = StreamingFormDataParser(headers=headers, strict=True)
            parser.register("file", target)
            while received < length:
                data = stream.read(min(262144, length - received))
                if not data:
                    raise RequestBodyError(400, "Incomplete upload body")
                received += len(data)
                tail = (tail + data)[-tail_length:]
                parser.data_received(data)
                if progress:
                    progress(received)
            if not tail.endswith((ending, ending + b"\r\n")) or target._current_fd is not None:
                raise RequestBodyError(400, "Incomplete multipart form")
            if not target.files:
                raise RequestBodyError(400, "No files found in form data")
            return publish_files(target, destination)
        except ParseFailedException as error:
            raise RequestBodyError(400, "Invalid multipart form") from error
        finally:
            target.cleanup()
