"""Build a ZIP layout once and stream stored (method 0) entries with ~2 MB payload memory.

Payload streaming keeps memory flat at ~2 MB (one 1 MB read chunk plus
interpreter overhead), while entry metadata scales with entry count. Because
entries are stored uncompressed, the exact archive size and ``Content-Length``
can be computed up front before any file data is read.
"""

import os
import stat
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Tuple

from .downloads import file_identity, open_regular_file

MAX_ZIP32 = 0xFFFFFFFF
MAX_ENTRIES = 0xFFFF
DOS_EPOCH = 33
ZIP_FLAGS = 0x0808


@dataclass(frozen=True)
class StreamingZipEntry:
    file_path: Path
    rel_name: str
    size: int
    identity: Optional[Tuple[int, ...]] = None

    @property
    def name_bytes(self):
        return self.rel_name.encode("utf-8")

    @property
    def is_zip64(self):
        return self.size >= MAX_ZIP32

    @property
    def is_directory(self):
        return self.rel_name.endswith("/")


@dataclass(frozen=True)
class ZipManifest:
    entries: Tuple[StreamingZipEntry, ...]
    zip64: bool
    central_offset: int
    central_size: int
    total_size: int


def unique_component(name, used, *, directory):
    # ZIP extractors on Windows may treat some POSIX filename characters as separators.
    cleaned = "".join(c if c.isprintable() and c not in '/\\:*?"<>|' else "_" for c in name)
    cleaned = cleaned.rstrip(" .") or "item"
    stem = cleaned if directory else Path(cleaned).stem
    suffix = "" if directory else Path(cleaned).suffix
    candidate = cleaned
    counter = 1
    while candidate.casefold() in used:
        candidate = f"{stem} ({counter}){suffix}"
        counter += 1
    used.add(candidate.casefold())
    return candidate


def walk_error(error):
    raise error


def _file_entry(path, name, info):
    if os.name == "nt":
        # Windows can report different metadata for a path and an open handle.
        # Use the same descriptor metadata here and when the entry is streamed.
        with open_regular_file(path) as (_, descriptor_info):
            info = descriptor_info
    return StreamingZipEntry(path, name, info.st_size, file_identity(info))


def collect_zip_entries(file_paths):
    """Enumerate selected roots once, skipping symlinks encountered below them."""
    entries = []
    seen = set()
    root_names = set()
    for fp in file_paths:
        path = Path(fp).resolve(strict=True)
        if path in seen:
            continue
        seen.add(path)
        info = path.stat()
        is_directory = stat.S_ISDIR(info.st_mode)
        name = unique_component(path.name or "files", root_names, directory=is_directory)
        if stat.S_ISREG(info.st_mode):
            entries.append(_file_entry(path, name, info))
            continue
        if not is_directory:
            raise OSError(f"Cannot archive a non-regular source: {path}")

        directories = {path: name}
        for dirpath, child_dirs, child_files in os.walk(path, onerror=walk_error):
            directory = Path(dirpath)
            if directory.resolve(strict=True) != directory:
                raise OSError(f"Archive directory changed while being enumerated: {directory}")
            archive_dir = directories[directory]
            used = set()
            safe_dirs = []
            for child_name in sorted(child_dirs):
                child = directory / child_name
                if child.resolve() == child and not child.is_symlink():
                    component = unique_component(child_name, used, directory=True)
                    directories[child] = f"{archive_dir}/{component}"
                    safe_dirs.append(child_name)
            child_dirs[:] = safe_dirs
            contains_file = False
            for child_name in sorted(child_files):
                child = directory / child_name
                child_stat = child.lstat()
                if not stat.S_ISREG(child_stat.st_mode) or child.resolve(strict=True) != child:
                    continue
                component = unique_component(child_name, used, directory=False)
                entries.append(_file_entry(child, f"{archive_dir}/{component}", child_stat))
                contains_file = True
            if not safe_dirs and not contains_file:
                entries.append(StreamingZipEntry(directory, f"{archive_dir}/", 0))
    return entries


def prepare_zip_manifest(entries):
    entries = tuple(entries)
    central_offset = 0
    central_size = 0
    for entry in entries:
        name_length = len(entry.name_bytes)
        if name_length > MAX_ENTRIES or entry.size < 0:
            raise ValueError(f"Invalid ZIP entry: {entry.rel_name}")
        central_offset += 30 + name_length + entry.size + (44 if entry.is_zip64 else 16)
        central_size += 46 + name_length
    zip64 = (
        len(entries) >= MAX_ENTRIES
        or central_offset + central_size + 22 >= MAX_ZIP32
        or any(entry.is_zip64 for entry in entries)
    )
    if zip64:
        central_size += 28 * len(entries)
    total_size = central_offset + central_size + (98 if zip64 else 22)
    return ZipManifest(entries, zip64, central_offset, central_size, total_size)


def calculate_zip_size(entries):
    return prepare_zip_manifest(entries).total_size


def local_header(entry, name, version):
    extra = struct.pack("<HHQQ", 1, 16, 0, 0) if entry.is_zip64 else b""
    size = MAX_ZIP32 if entry.is_zip64 else 0
    return (
        struct.pack(
            "<4sHHHHHIIIHH",
            b"PK\x03\x04",
            version,
            ZIP_FLAGS,
            0,
            0,
            DOS_EPOCH,
            0,
            size,
            size,
            len(name),
            len(extra),
        )
        + name
        + extra
    )


def central_header(entry, crc, offset, zip64):
    name = entry.name_bytes
    extra = struct.pack("<HHQQQ", 1, 24, entry.size, entry.size, offset) if zip64 else b""
    version = 45 if zip64 else 20
    size = MAX_ZIP32 if zip64 else entry.size
    return (
        struct.pack(
            "<4sHHHHHHIIIHHHHHII",
            b"PK\x01\x02",
            version,
            version,
            ZIP_FLAGS,
            0,
            0,
            DOS_EPOCH,
            crc,
            size,
            size,
            len(name),
            len(extra),
            0,
            0,
            0,
            0x10 if entry.is_directory else 0,
            MAX_ZIP32 if zip64 else offset,
        )
        + name
        + extra
    )


def stream_zip_archive(
    entries,
    out_stream,
    chunk_size: int = 1048576,
    progress_callback: Optional[Callable[[int, int], None]] = None,
) -> int:
    """Stream the prepared archive or prepare a layout for a sequence of entries."""
    if chunk_size <= 0:
        raise ValueError("ZIP chunk size must be positive")
    manifest = entries if isinstance(entries, ZipManifest) else prepare_zip_manifest(entries)
    records = []
    sent = 0

    def write(data):
        nonlocal sent
        written = out_stream.write(data)
        if written is not None and written != len(data):
            raise OSError("Incomplete ZIP write")
        sent += len(data)
        if progress_callback:
            progress_callback(sent, manifest.total_size)

    for entry in manifest.entries:
        offset = sent
        version = 45 if manifest.zip64 else 20
        header = local_header(entry, entry.name_bytes, version)
        crc = 0
        if entry.is_directory:
            write(header)
        else:
            with open_regular_file(entry.file_path) as (source, info):
                identity = file_identity(info)
                if info.st_size != entry.size or (
                    entry.identity is not None
                    and (
                        identity != entry.identity
                        or entry.file_path.resolve(strict=True) != entry.file_path
                    )
                ):
                    raise EOFError(f"Archive source changed: {entry.rel_name}")
                write(header)
                remaining = entry.size
                while remaining:
                    chunk = source.read(min(chunk_size, remaining))
                    if not chunk:
                        raise EOFError(f"Archive source ended early: {entry.rel_name}")
                    crc = zlib.crc32(chunk, crc)
                    write(chunk)
                    remaining -= len(chunk)
                if file_identity(os.fstat(source.fileno())) != identity:
                    raise EOFError(f"Archive source changed: {entry.rel_name}")

        descriptor = "<4sIQQ" if entry.is_zip64 else "<4sIII"
        write(struct.pack(descriptor, b"PK\x07\x08", crc, entry.size, entry.size))
        records.append((crc, offset))

    for entry, (crc, offset) in zip(manifest.entries, records):
        write(central_header(entry, crc, offset, manifest.zip64))

    count = len(manifest.entries)
    central_size = manifest.central_size
    central_offset = manifest.central_offset
    if manifest.zip64:
        zip64_offset = sent
        write(
            struct.pack(
                "<4sQHHIIQQQQ",
                b"PK\x06\x06",
                44,
                45,
                45,
                0,
                0,
                count,
                count,
                central_size,
                central_offset,
            )
        )
        write(struct.pack("<4sIQI", b"PK\x06\x07", 0, zip64_offset, 1))
        count = MAX_ENTRIES
        central_size = central_offset = MAX_ZIP32
    write(
        struct.pack(
            "<4sHHHHIIH", b"PK\x05\x06", 0, 0, count, count, central_size, central_offset, 0
        )
    )
    return sent
