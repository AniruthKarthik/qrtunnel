"""
Reproducible performance benchmarking script for QRTunnel.
Measures:
- File download throughput (MB/s)
- Time To First Byte (TTFB)
- Upload throughput (MB/s)
- Directory / Multi-file ZIP download throughput & TTFB
- Concurrent transfer throughput
- Peak memory (RSS) consumption
"""

import argparse
import http.client
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from contextlib import closing
from pathlib import Path

# Add src to sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from qrtunnel.server import FileTransferHandler, ThreadingHTTPServer
from qrtunnel.sync import SenderSync

BENCHMARK_PIN = "1234"


def get_peak_rss_mb():
    try:
        import resource

        rusage = resource.getrusage(resource.RUSAGE_SELF)
        divisor = 1024**2 if sys.platform == "darwin" else 1024
        return rusage.ru_maxrss / divisor
    except Exception:
        return 0.0


def create_test_file(path: Path, size_mb: int):
    # Fast pseudo-random content or repeated blocks
    chunk = os.urandom(1024 * 1024)  # 1 MB chunk
    with open(path, "wb") as f:
        for _ in range(size_mb):
            f.write(chunk)


def create_test_directory(dir_path: Path, num_files: int, size_per_file_mb: int):
    dir_path.mkdir(parents=True, exist_ok=True)
    for i in range(num_files):
        create_test_file(dir_path / f"file_{i:03d}.bin", size_per_file_mb)


class ServerContext:
    def __init__(self, workdir, file_paths=None, upload_mode=False):
        self.workdir = Path(workdir)
        self.file_paths = [str(path) for path in (file_paths or [])]
        self.upload_mode = upload_mode

    def __enter__(self):
        destination = self.workdir / "received"
        destination.mkdir(parents=True, exist_ok=True)
        self.session = SenderSync(config_dir=self.workdir / "state", receive_dir=destination)
        server = ThreadingHTTPServer(("127.0.0.1", 0), FileTransferHandler, session=self.session)
        self.port = server.server_address[1]
        self.session.initialize(self.port, BENCHMARK_PIN)
        self.session.set_active_transfer(
            not self.upload_mode,
            self.file_paths,
            "LAN",
            self.port,
            "",
            BENCHMARK_PIN,
        )
        self.thread = threading.Thread(target=server.serve_forever, daemon=True)
        self.thread.start()
        self.session.register_server(server, recipient=True)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.session.shutdown_all_servers()
        self.thread.join(timeout=2)


def benchmark_session_cookie(port):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        conn.request(
            "POST",
            "/login",
            body=urllib.parse.urlencode({"password": BENCHMARK_PIN}),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        response = conn.getresponse()
        cookie = response.getheader("Set-Cookie")
        response.read()
        if response.status != 303 or not cookie:
            raise RuntimeError(f"Benchmark login failed with HTTP {response.status}")
        return cookie.split(";", 1)[0]
    finally:
        conn.close()


def benchmark_fetch(port, url_path, expected_size=None):
    url = f"http://127.0.0.1:{port}{url_path}"
    request = urllib.request.Request(url, headers={"Cookie": benchmark_session_cookie(port)})
    started = time.perf_counter()
    with urllib.request.urlopen(request, timeout=15) as response:
        first_byte = response.read(1)
        ttfb = time.perf_counter() - started
        advertised = int(response.headers["Content-Length"])
        received = len(first_byte)
        for data in iter(lambda: response.read(1024 * 1024), b""):
            received += len(data)
    elapsed = time.perf_counter() - started
    if received != advertised or (expected_size is not None and received != expected_size):
        raise OSError(f"Expected {expected_size or advertised} bytes, received {received}")
    return {
        "ttfb": ttfb,
        "total_time": elapsed,
        "throughput_mb_s": (received / 1024**2) / elapsed,
        "size_mb": received / 1024**2,
    }


def benchmark_download_single(port, filename, expected_size):
    return benchmark_fetch(port, f"/download/{urllib.parse.quote(filename)}", expected_size)


def benchmark_download_zip(port, url_path):
    return benchmark_fetch(port, url_path)


def benchmark_upload(port: int, filepath: Path):
    file_size = filepath.stat().st_size
    filename = filepath.name
    boundary = "----WebKitFormBoundaryBenchmark7MA4YWxkTrZu0gW"

    header = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode()
    footer = f"\r\n--{boundary}--\r\n".encode()
    content_length = len(header) + file_size + len(footer)

    cookie = benchmark_session_cookie(port)
    t0 = time.perf_counter()

    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=15)) as conn:
        conn.putrequest("POST", "/upload")
        conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
        conn.putheader("Content-Length", str(content_length))
        conn.putheader("Cookie", cookie)
        conn.endheaders()

        conn.send(header)
        chunk_size = 1024 * 1024
        with open(filepath, "rb") as f:
            while True:
                chunk = f.read(chunk_size)
                if not chunk:
                    break
                conn.send(chunk)
        conn.send(footer)

        resp = conn.getresponse()
        resp_body = resp.read()
        total_time = time.perf_counter() - t0

    assert resp.status == 200, f"Upload failed with {resp.status}: {resp_body}"
    throughput = (file_size / (1024 * 1024)) / total_time
    return {
        "total_time": total_time,
        "throughput_mb_s": throughput,
        "size_mb": file_size / (1024 * 1024),
    }


def benchmark_concurrent_downloads(
    port: int, filename: str, expected_size: int, concurrency: int = 4
):
    results = [None] * concurrency

    def worker(idx):
        try:
            results[idx] = benchmark_download_single(port, filename, expected_size)
        except Exception as e:
            results[idx] = e

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(concurrency)]
    t0 = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall_time = time.perf_counter() - t0

    for r in results:
        if isinstance(r, Exception):
            raise r

    total_mb = sum(r["size_mb"] for r in results)
    aggregate_throughput = total_mb / wall_time
    avg_ttfb = sum(r["ttfb"] for r in results) / concurrency
    return {
        "concurrency": concurrency,
        "wall_time": wall_time,
        "aggregate_throughput_mb_s": aggregate_throughput,
        "avg_ttfb": avg_ttfb,
    }


def run_full_suite():
    tmp_dir = Path(tempfile.mkdtemp(prefix="qrtunnel_bench_"))
    try:
        print("=" * 70)
        print("QRTUNNEL PERFORMANCE BENCHMARK SUITE")
        print("=" * 70)
        print(f"Platform: {sys.platform}, Python: {sys.version.split()[0]}")
        print(f"Baseline Peak RSS: {get_peak_rss_mb():.1f} MB")
        print("-" * 70)

        # 1. Single File Download Tests (10 MB, 100 MB, 500 MB)
        file_10mb = tmp_dir / "test_10mb.bin"
        file_100mb = tmp_dir / "test_100mb.bin"
        file_500mb = tmp_dir / "test_500mb.bin"

        print("Generating test data...")
        create_test_file(file_10mb, 10)
        create_test_file(file_100mb, 100)
        create_test_file(file_500mb, 500)
        print("Test data ready.\n")

        print("--- Single File Download ---")
        with ServerContext(tmp_dir, file_paths=[file_10mb, file_100mb, file_500mb]) as ctx:
            r10 = benchmark_download_single(ctx.port, "test_10mb.bin", 10 * 1024 * 1024)
            print(
                f"  10 MB Download:  {r10['throughput_mb_s']:8.2f} MB/s | TTFB: {r10['ttfb'] * 1000:6.2f} ms | Time: {r10['total_time']:6.3f}s"
            )

            r100 = benchmark_download_single(ctx.port, "test_100mb.bin", 100 * 1024 * 1024)
            print(
                f" 100 MB Download:  {r100['throughput_mb_s']:8.2f} MB/s | TTFB: {r100['ttfb'] * 1000:6.2f} ms | Time: {r100['total_time']:6.3f}s"
            )

            r500 = benchmark_download_single(ctx.port, "test_500mb.bin", 500 * 1024 * 1024)
            print(
                f" 500 MB Download:  {r500['throughput_mb_s']:8.2f} MB/s | TTFB: {r500['ttfb'] * 1000:6.2f} ms | Time: {r500['total_time']:6.3f}s"
            )
            print(f" Peak RSS after download tests: {get_peak_rss_mb():.1f} MB")

        # 2. Directory & Multi-file ZIP Archive Download
        print("\n--- Directory / Multi-file ZIP Archive Download ---")
        zip_dir = tmp_dir / "test_dir"
        create_test_directory(zip_dir, num_files=20, size_per_file_mb=5)  # 100 MB total in 20 files

        with ServerContext(tmp_dir, file_paths=[zip_dir]) as ctx:
            rz = benchmark_download_zip(ctx.port, f"/download/{urllib.parse.quote(zip_dir.name)}")
            print(
                f" 100 MB Dir ZIP:   {rz['throughput_mb_s']:8.2f} MB/s | TTFB: {rz['ttfb'] * 1000:6.2f} ms | Time: {rz['total_time']:6.3f}s | Size: {rz['size_mb']:.1f} MB"
            )
            print(f" Peak RSS after ZIP test: {get_peak_rss_mb():.1f} MB")

        # 3. File Upload Tests
        print("\n--- File Upload (Multipart Form Data) ---")
        with ServerContext(tmp_dir, upload_mode=True) as ctx:
            u10 = benchmark_upload(ctx.port, file_10mb)
            print(
                f"  10 MB Upload:    {u10['throughput_mb_s']:8.2f} MB/s | Time: {u10['total_time']:6.3f}s"
            )

            u100 = benchmark_upload(ctx.port, file_100mb)
            print(
                f" 100 MB Upload:    {u100['throughput_mb_s']:8.2f} MB/s | Time: {u100['total_time']:6.3f}s"
            )
            print(f" Peak RSS after Upload tests: {get_peak_rss_mb():.1f} MB")

        # 4. Concurrent Transfers (4 parallel downloads)
        print("\n--- Concurrent Transfers (4 Parallel Downloads of 100 MB) ---")
        with ServerContext(tmp_dir, file_paths=[file_100mb]) as ctx:
            rc = benchmark_concurrent_downloads(
                ctx.port, "test_100mb.bin", 100 * 1024 * 1024, concurrency=4
            )
            print(
                f" 4x100 MB Parallel: Agg: {rc['aggregate_throughput_mb_s']:8.2f} MB/s | Wall Time: {rc['wall_time']:6.3f}s | Avg TTFB: {rc['avg_ttfb'] * 1000:6.2f} ms"
            )
            print(f" Peak RSS after Concurrent test: {get_peak_rss_mb():.1f} MB")

        print("=" * 70)
        print("BENCHMARK COMPLETE")
        print("=" * 70)

    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def benchmark_zip_file_count(root, counts):
    for count in counts:
        source = root / f"zip_{count}"
        source.mkdir()
        # Keep payload near 4 MiB so the comparison isolates per-file overhead.
        data = b"x" * max(1, (4 * 1024**2) // count)
        for i in range(count):
            (source / f"file_{i:05d}.bin").write_bytes(data)
        with ServerContext(root, file_paths=[source]) as ctx:
            result = benchmark_download_zip(ctx.port, f"/download/{source.name}")
        print(
            f"ZIP {count:5d} files: {result['ttfb'] * 1000:.2f} ms first body byte, "
            f"{result['total_time'] * 1000:.2f} ms total, peak RSS {get_peak_rss_mb():.1f} MiB"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quick", action="store_true", help="Compare ZIP file-count overhead only")
    args = parser.parse_args()
    if args.quick:
        with tempfile.TemporaryDirectory(prefix="qrtunnel-benchmark-") as directory:
            benchmark_zip_file_count(Path(directory), (1, 100, 1000))
    else:
        run_full_suite()
        with tempfile.TemporaryDirectory(prefix="qrtunnel-benchmark-") as directory:
            benchmark_zip_file_count(Path(directory), (1, 100, 1000, 10000))
