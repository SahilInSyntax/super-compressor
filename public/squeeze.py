#!/usr/bin/env python3
"""
squeeze.py - compress a big file as hard as possible, then split it into
email-sized parts. Also restores (joins + decompresses + verifies) them.

Honest note: lossless compression cannot shrink every file to a fixed size.
Text, logs, CSVs, databases and VM disks often shrink a lot; videos, photos,
music, zips and installers are already compressed and barely shrink at all.
When the result is still too big, this tool splits it into parts small enough
to attach to separate emails.

Usage:
  python squeeze.py compress  bigfile.iso            # -> bigfile.iso.sqz.001, .002 ... + .sqz.json
  python squeeze.py compress  bigfile.iso --part-mb 18 --level 9
  python squeeze.py restore   bigfile.iso.sqz.json   # or any one part file
  python squeeze.py estimate  bigfile.iso            # quick guess from a sample

Codecs: zstd (fast, multi-core; `pip install zstandard`) is used when
available, otherwise xz/LZMA from the standard library. Restore auto-detects
zstd, xz and gzip (so parts made by the web version also restore here).
"""
from __future__ import annotations

import argparse
import glob
import gzip
import hashlib
import json
import lzma
import os
import re
import sys
import time

try:
    import zstandard  # type: ignore
except ImportError:  # pragma: no cover
    zstandard = None

READ_CHUNK = 4 * 1024 * 1024
MAGIC = {
    b"\x28\xb5\x2f\xfd": "zstd",
    b"\xfd7zXZ\x00": "xz",
    b"\x1f\x8b": "gzip",
}


# ---------------------------------------------------------------- helpers
def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


def progress(done: int, total: int, started: float, label: str) -> None:
    if total <= 0:
        return
    pct = done * 100 / total
    elapsed = max(time.time() - started, 1e-6)
    speed = done / elapsed
    eta = (total - done) / speed if speed else 0
    sys.stderr.write(
        f"\r{label}: {pct:5.1f}%  {human(done)}/{human(total)}  "
        f"{human(speed)}/s  ETA {int(eta // 60)}m{int(eta % 60):02d}s   "
    )
    sys.stderr.flush()


class PartWriter:
    """File-like object that rolls over to a new part every `part_size` bytes."""

    def __init__(self, base: str, part_size: int):
        self.base = base
        self.part_size = part_size
        self.index = 0
        self.fh = None
        self.in_part = 0
        self.total = 0
        self.paths: list[str] = []

    def _next(self) -> None:
        if self.fh:
            self.fh.close()
        self.index += 1
        path = f"{self.base}.sqz.{self.index:03d}"
        self.fh = open(path, "wb")
        self.paths.append(path)
        self.in_part = 0

    def write(self, data: bytes) -> int:
        view = memoryview(data)
        while view:
            if self.fh is None or self.in_part >= self.part_size:
                self._next()
            room = self.part_size - self.in_part
            chunk = view[:room]
            self.fh.write(chunk)
            self.in_part += len(chunk)
            self.total += len(chunk)
            view = view[len(chunk):]
        return len(data)

    def flush(self) -> None:
        if self.fh:
            self.fh.flush()

    def close(self) -> None:
        if self.fh:
            self.fh.close()
            self.fh = None


def make_compressor(codec: str, level: int):
    if codec == "zstd":
        cctx = zstandard.ZstdCompressor(level=level, threads=-1)
        return cctx.compressobj()
    if codec == "xz":
        preset = min(max(level, 0), 9) | lzma.PRESET_EXTREME
        return lzma.LZMACompressor(format=lzma.FORMAT_XZ, preset=preset)
    raise ValueError(f"unknown codec {codec}")


def pick_codec(requested: str) -> str:
    if requested == "auto":
        return "zstd" if zstandard else "xz"
    if requested == "zstd" and not zstandard:
        sys.exit("zstd requested but the 'zstandard' package is missing: pip install zstandard")
    return requested


def default_level(codec: str) -> int:
    return 19 if codec == "zstd" else 9


# ---------------------------------------------------------------- commands
def cmd_estimate(args) -> None:
    path = args.file
    size = os.path.getsize(path)
    codec = pick_codec(args.codec)
    level = args.level if args.level is not None else default_level(codec)
    sample_total = 0
    out_total = 0
    # take 8 slices of 2 MB spread across the file
    with open(path, "rb") as f:
        slices = 8
        for i in range(slices):
            f.seek(int(size * i / slices))
            data = f.read(2 * 1024 * 1024)
            if not data:
                continue
            comp = make_compressor(codec, level)
            out = comp.compress(data) + comp.flush()
            sample_total += len(data)
            out_total += len(out)
    if not sample_total:
        sys.exit("file is empty")
    ratio = out_total / sample_total
    guess = size * ratio
    part = args.part_mb * 1024 * 1024
    print(f"File:            {path} ({human(size)})")
    print(f"Codec:           {codec} level {level}")
    print(f"Estimated size:  ~{human(guess)}  ({ratio * 100:.1f}% of original)")
    print(f"Email parts:     ~{max(1, -(-int(guess) // part))} x {args.part_mb} MB")
    if ratio > 0.9:
        print("This file looks already compressed (video/photo/zip?). It will barely shrink.")


def cmd_compress(args) -> None:
    src = args.file
    size = os.path.getsize(src)
    codec = pick_codec(args.codec)
    level = args.level if args.level is not None else default_level(codec)
    part_size = int(args.part_mb * 1024 * 1024)
    base = args.out or src

    for old in glob.glob(glob.escape(base) + ".sqz.*"):
        os.remove(old)

    sha = hashlib.sha256()
    writer = PartWriter(base, part_size)
    comp = make_compressor(codec, level)
    started = time.time()
    done = 0
    with open(src, "rb") as f:
        while True:
            data = f.read(READ_CHUNK)
            if not data:
                break
            sha.update(data)
            writer.write(comp.compress(data))
            done += len(data)
            progress(done, size, started, "Compressing")
    writer.write(comp.flush())
    writer.close()
    sys.stderr.write("\n")

    manifest = {
        "tool": "super-squeeze",
        "version": 1,
        "original_name": os.path.basename(src),
        "original_size": size,
        "sha256": sha.hexdigest(),
        "codec": codec,
        "compressed_size": writer.total,
        "part_size": part_size,
        "parts": [os.path.basename(p) for p in writer.paths],
    }
    with open(f"{base}.sqz.json", "w") as m:
        json.dump(manifest, m, indent=2)

    ratio = writer.total / size * 100 if size else 0
    print(f"Original:   {human(size)}")
    print(f"Compressed: {human(writer.total)} ({ratio:.1f}%) with {codec} level {level}")
    print(f"Parts:      {len(writer.paths)} x up to {args.part_mb} MB")
    for p in writer.paths[:5]:
        print("  ", p)
    if len(writer.paths) > 5:
        print(f"   ... and {len(writer.paths) - 5} more")
    print(f"Manifest:   {base}.sqz.json  (send it with the first part)")
    if len(writer.paths) > 10:
        print(f"\nHeads up: that's {len(writer.paths)} emails. A file-transfer link "
              "is probably easier for something this size.")


def find_parts(arg: str) -> tuple[list[str], dict | None]:
    """Accept a manifest, any part, or the base name; return ordered part paths."""
    manifest = None
    if arg.endswith(".sqz.json"):
        base = arg[: -len(".sqz.json")]
    else:
        base = re.sub(r"\.sqz\.\d{3}$", "", arg)
    mpath = base + ".sqz.json"
    if os.path.exists(mpath):
        with open(mpath) as m:
            manifest = json.load(m)
    folder = os.path.dirname(base) or "."
    if manifest:
        parts = [os.path.join(folder, p) for p in manifest["parts"]]
    else:
        parts = sorted(glob.glob(glob.escape(base) + ".sqz.[0-9][0-9][0-9]"))
    missing = [p for p in parts if not os.path.exists(p)]
    if missing:
        sys.exit("Missing parts:\n  " + "\n  ".join(missing))
    if not parts:
        sys.exit(f"No parts found for {base}")
    return parts, manifest


class PartReader:
    """Read several part files as one continuous stream."""

    def __init__(self, paths: list[str]):
        self.paths = list(paths)
        self.fh = None
        self.read_bytes = 0

    def read(self, n: int = -1) -> bytes:
        while True:
            if self.fh is None:
                if not self.paths:
                    return b""
                self.fh = open(self.paths.pop(0), "rb")
            data = self.fh.read(n if n and n > 0 else READ_CHUNK)
            if data:
                self.read_bytes += len(data)
                return data
            self.fh.close()
            self.fh = None


def cmd_restore(args) -> None:
    parts, manifest = find_parts(args.file)
    with open(parts[0], "rb") as f:
        head = f.read(6)
    codec = next((c for magic, c in MAGIC.items() if head.startswith(magic)), None)
    if not codec:
        sys.exit("Unrecognised data in first part (not zstd, xz or gzip).")
    if codec == "zstd" and not zstandard:
        sys.exit("These parts use zstd: pip install zstandard")

    folder = os.path.dirname(parts[0]) or "."
    if args.out:
        out_path = args.out
    elif manifest:
        out_path = os.path.join(folder, manifest["original_name"])
    else:
        out_path = re.sub(r"\.sqz\.\d{3}$", "", parts[0])
    if os.path.exists(out_path) and not args.force:
        root, ext = os.path.splitext(out_path)
        out_path = f"{root}.restored{ext}"

    total_in = sum(os.path.getsize(p) for p in parts)
    reader = PartReader(parts)
    sha = hashlib.sha256()
    written = 0
    started = time.time()

    if codec == "zstd":
        stream = zstandard.ZstdDecompressor().stream_reader(reader, read_size=READ_CHUNK)
    elif codec == "xz":
        stream = lzma.LZMAFile(reader, "rb")
    else:
        stream = gzip.GzipFile(fileobj=reader, mode="rb")

    with stream, open(out_path, "wb") as out:
        while True:
            data = stream.read(READ_CHUNK)
            if not data:
                break
            out.write(data)
            sha.update(data)
            written += len(data)
            progress(reader.read_bytes, total_in, started, "Restoring")
    sys.stderr.write("\n")

    print(f"Restored {human(written)} -> {out_path}")
    if manifest and manifest.get("sha256"):
        if sha.hexdigest() == manifest["sha256"]:
            print("Checksum OK: identical to the original.")
        else:
            sys.exit("CHECKSUM MISMATCH: a part is corrupted or out of order.")
    else:
        print("No manifest checksum to compare (decompression itself succeeded).")


def main() -> None:
    p = argparse.ArgumentParser(description="Compress + split big files into email-sized parts.")
    sub = p.add_subparsers(dest="cmd", required=True)

    for name in ("compress", "estimate"):
        s = sub.add_parser(name)
        s.add_argument("file")
        s.add_argument("--part-mb", type=float, default=18,
                       help="max size of each part in MB (default 18; email encoding adds ~33%%, "
                            "so 18 MB fits a 25 MB attachment limit)")
        s.add_argument("--codec", choices=["auto", "zstd", "xz"], default="auto")
        s.add_argument("--level", type=int, default=None,
                       help="compression level (zstd 1-22, xz 0-9). Higher = smaller but slower.")
        if name == "compress":
            s.add_argument("--out", help="base name for output parts (default: next to the input)")

    r = sub.add_parser("restore")
    r.add_argument("file", help="the .sqz.json manifest or any .sqz.NNN part")
    r.add_argument("--out", help="output file path")
    r.add_argument("--force", action="store_true", help="overwrite an existing output file")

    args = p.parse_args()
    {"compress": cmd_compress, "restore": cmd_restore, "estimate": cmd_estimate}[args.cmd](args)


if __name__ == "__main__":
    main()
