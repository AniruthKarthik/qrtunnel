#!/usr/bin/env python3
"""Old (in-memory BytesIO) vs new (streaming) ZIP benchmark for qrtunnel.

Usage:  python3 zip_benchmark.py /path/to/qrtunnel-repo [size_mb=1000] [runs=3]
Needs ~size_mb of free disk and ~(size_mb + 200) MB of free RAM for the old path.
Memory = peak RSS minus RSS after imports (so it isolates the ZIP work, not Python start-up).
TTFB   = time until the first byte could be sent:
         old -> after the whole archive is built in memory
         new -> first write to the output stream (after scanning files + sizing the archive)
"""

import io
import json
import os
import resource
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path


def rss_mb():  # Linux: KB, macOS: bytes
    v = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return v / 1024 if sys.platform != "darwin" else v / (1024 * 1024)


def make_dir(d, total_mb, nfiles=20):
    d = Path(d)
    d.mkdir(parents=True, exist_ok=True)
    chunk = os.urandom(1024 * 1024)
    per = total_mb // nfiles
    for i in range(nfiles):
        with open(d / f"f{i:03d}.bin", "wb") as f:
            for _ in range(per):
                f.write(chunk)


def child(mode, d, repo):
    sys.path.insert(0, str(Path(repo) / "src"))
    from qrtunnel.zip_stream import (  # import BEFORE baseline
        calculate_zip_size,
        collect_zip_entries,
        stream_zip_archive,
    )

    base = rss_mb()
    t = time.perf_counter()
    if mode == "old":
        buf = io.BytesIO()
        p = Path(d)
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
            for c in p.rglob("*"):
                if c.is_file():
                    z.write(c, p.name / c.relative_to(p))
        ok = len(buf.getvalue()) > 0
        ttfb = (time.perf_counter() - t) * 1000
    else:
        first = [None]
        n = [0]

        class Sink:
            def write(self, b):
                if first[0] is None:
                    first[0] = (time.perf_counter() - t) * 1000
                n[0] += len(b)

        entries = collect_zip_entries([d])
        expected = calculate_zip_size(entries)
        stream_zip_archive(entries, Sink())
        ttfb = first[0]
        ok = n[0] == expected
    print(json.dumps(dict(ttfb=ttfb, mem=rss_mb() - base, ok=ok)))


if __name__ == "__main__":
    if sys.argv[1] in ("old", "new"):
        child(*sys.argv[1:4])
        sys.exit()
    repo = sys.argv[1]
    mb = int(sys.argv[2]) if len(sys.argv) > 2 else 1000
    runs = int(sys.argv[3]) if len(sys.argv) > 3 else 3
    tmp = tempfile.mkdtemp()
    d = os.path.join(tmp, "data")
    make_dir(d, mb)
    res = {}
    for mode in ("old", "new"):
        rs = [
            json.loads(subprocess.check_output([sys.executable, __file__, mode, d, repo]))
            for _ in range(runs)
        ]
        res[mode] = (
            statistics.median(r["mem"] for r in rs),
            statistics.median(r["ttfb"] for r in rs),
            all(r["ok"] for r in rs),
        )
        print(
            f"{mb} MB folder | {mode}: memory {res[mode][0]:8.1f} MB | TTFB {res[mode][1]:9.2f} ms | size check ok={res[mode][2]}"
        )
    if res["new"][0] and res["new"][1]:
        print(
            f"=> memory {res['old'][0] / res['new'][0]:.0f}x lower, TTFB {res['old'][1] / res['new'][1]:.0f}x faster"
        )
    shutil.rmtree(tmp)
