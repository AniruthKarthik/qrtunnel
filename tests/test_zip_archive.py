import io
import zipfile

from qrtunnel.server import FileTransferHandler


def test_build_zip_archive_includes_files_and_directory_children(tmp_path):
    single = tmp_path / "single.txt"
    single.write_text("one")
    directory = tmp_path / "docs"
    directory.mkdir()
    nested = directory / "nested.txt"
    nested.write_text("two")

    FileTransferHandler.file_paths = [str(single), str(directory)]

    data = FileTransferHandler.build_zip_archive(FileTransferHandler)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert sorted(archive.namelist()) == ["docs/nested.txt", "single.txt"]
        assert archive.read("single.txt") == b"one"
        assert archive.read("docs/nested.txt") == b"two"


def test_build_zip_archive_single_directory(tmp_path):
    directory = tmp_path / "images"
    directory.mkdir()
    pic = directory / "pic.png"
    pic.write_bytes(b"\x89PNG\r\n\x1a\n")

    FileTransferHandler.file_paths = []
    data = FileTransferHandler.build_zip_archive(FileTransferHandler, file_paths=[str(directory)])
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert "images/pic.png" in archive.namelist()


def test_archive_preserves_empty_directories_and_disambiguates_duplicate_roots(tmp_path):
    from qrtunnel.zip_stream import collect_zip_entries, stream_zip_archive

    paths = [tmp_path / parent / "project" for parent in ("first", "second")]
    for path in paths:
        (path / "empty").mkdir(parents=True)
        (path / "report.txt").write_text(path.parent.name)
    entries = collect_zip_entries([str(path) for path in [*paths, paths[0]]])
    out = io.BytesIO()
    stream_zip_archive(entries, out)

    with zipfile.ZipFile(out) as archive:
        assert set(archive.namelist()) == {
            "project/report.txt",
            "project/empty/",
            "project (1)/report.txt",
            "project (1)/empty/",
        }
        assert archive.read("project/report.txt") == b"first"
        assert archive.read("project (1)/report.txt") == b"second"


def test_archive_skips_nested_symlinks(tmp_path):
    import pytest

    from qrtunnel.zip_stream import collect_zip_entries, stream_zip_archive

    root = tmp_path / "share"
    root.mkdir()
    (root / "public.txt").write_text("shared")
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "private.txt"
    secret.write_text("private")
    try:
        (root / "leaf-link").symlink_to(secret)
        (root / "directory-link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is unavailable")

    output = io.BytesIO()
    stream_zip_archive(collect_zip_entries([str(root)]), output)
    with zipfile.ZipFile(output) as archive:
        assert archive.namelist() == ["share/public.txt"]
        assert archive.testzip() is None
