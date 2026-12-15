#!/usr/bin/env python3
"""
squeeze.py - compress a big file OR a whole folder (with all its subfolders)
as hard as possible, then split the result into email-sized parts.
Also restores (joins + decompresses + verifies + rebuilds the folder).

Honest note: lossless compression cannot shrink everything to a fixed size.
Text, logs, CSVs, Word/Excel XML and databases often shrink a lot; videos,
photos, scanned PDFs, music and zips are already compressed and barely shrink.
When the result is still too big, it is split into parts small enough to
attach to separate emails.

Usage:
  python squeeze.py compress  "C:\\path\\to\\My Folder"   # whole folder, recursive
  python squeeze.py compress  bigfile.iso                   # single file
  python squeeze.py compress  "My Folder" --part-mb 0       # one output file, no splitting
  python squeeze.py compress  "My Folder" --part-mb 18 --level 19
  python squeeze.py estimate  "My Folder"                   # quick size guess
  python squeeze.py restore   "My Folder.sqz.json"          # or any .sqz.NNN part
  python squeeze.py restore   "My Folder.sqz.json" --out D:\\restored

Codecs: zstd (fast, multi-core; `pip install zstandard`) when available,
otherwise xz/LZMA from the standard library. Restore auto-detects zstd, xz
and gzip, so parts made by the web version restore here too.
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
import tarfile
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
    pct = min(done * 100 / total, 100)
    elapsed = max(time.time() - started, 1e-6)
    speed = done / elapsed
    eta = max(total - done, 0) / speed if speed else 0
    sys.stderr.write(
        f"\r{label}: {pct:5.1f}%  {human(done)}/{human(total)}  "
        f"{human(speed)}/s  ETA {int(eta // 60)}m{int(eta % 60):02d}s   "
    )
    sys.stderr.flush()


def folder_stats(root: str) -> tuple[int, int]:
    files = total = 0
    for dirpath, _dirs, names in os.walk(root):
        for n in names:
            p = os.path.join(dirpath, n)
            try:
                if os.path.isfile(p) and not os.path.islink(p):
                    total += os.path.getsize(p)
                    files += 1
            except OSError:
                pass
    return files, total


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

    def close(self) -> None:
        if self.fh:
            self.fh.close()
            self.fh = None


class CompressSink:
    """Write-only stream: hashes, compresses and hands bytes to a PartWriter."""

    def __init__(self, comp, writer: PartWriter, total_hint: int, label: str):
        self.comp = comp
        self.writer = writer
        self.sha = hashlib.sha256()
        self.count = 0
        self.total_hint = total_hint
        self.label = label
        self.started = time.time()
        self._last = 0.0

    def write(self, data) -> int:
        data = bytes(data)
        self.sha.update(data)
        out = self.comp.compress(data)
        if out:
            self.writer.write(out)
        self.count += len(data)
        now = time.time()
        if now - self._last > 0.25:
            progress(self.count, self.total_hint, self.started, self.label)
            self._last = now
        return len(data)

    def flush(self) -> None:
        pass

    def finish(self) -> None:
        self.writer.write(self.comp.flush())
        self.writer.close()
        progress(self.count, max(self.count, 1), self.started, self.label)
        sys.stderr.write("\n")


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


class HashingReader:
    """Wraps a decompressed stream: hashes everything read, supports a peek buffer."""

    def __init__(self, raw, on_read=None):
        self.raw = raw
        self.sha = hashlib.sha256()
        self.buf = b""
        self.count = 0
        self.on_read = on_read

    def peek(self, n: int) -> bytes:
        while len(self.buf) < n:
            more = self.raw.read(max(n - len(self.buf), READ_CHUNK))
            if not more:
                break
            self.buf += more
        return self.buf[:n]

    def read(self, n: int = -1) -> bytes:
        if self.buf:
            if n is None or n < 0 or n >= len(self.buf):
                data, self.buf = self.buf, b""
            else:
                data, self.buf = self.buf[:n], self.buf[n:]
        else:
            data = self.raw.read(n if n and n > 0 else READ_CHUNK)
        if data:
            self.sha.update(data)
            self.count += len(data)
            if self.on_read:
                self.on_read()
        return data

    def drain(self) -> None:
        while self.read(READ_CHUNK):
            pass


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


def clean_input(path: str) -> str:
    path = path.strip().strip('"').strip("'")
    return path.rstrip("\\/") or path


# ---------------------------------------------------------------- commands
def cmd_estimate(args) -> None:
    src = clean_input(args.path)
    codec = pick_codec(args.codec)
    level = args.level if args.level is not None else default_level(codec)

    if os.path.isdir(src):
        files = []
        for dirpath, _d, names in os.walk(src):
            for n in names:
                p = os.path.join(dirpath, n)
                if os.path.isfile(p) and not os.path.islink(p):
                    files.append((p, os.path.getsize(p)))
        size = sum(s for _p, s in files)
        n_files = len(files)
        # sample up to 1 MB from up to 40 files spread across the folder
        step = max(1, len(files) // 40)
        picks = files[::step][:40]
    elif os.path.isfile(src):
        size = os.path.getsize(src)
        n_files = 1
        picks = [(src, size)]
    else:
        sys.exit(f"Not found: {src}")

    sample = out = 0
    for p, s in picks:
        try:
            with open(p, "rb") as f:
                slices = 8 if n_files == 1 else 1
                for i in range(slices):
                    f.seek(int(s * i / slices))
                    data = f.read(2 * 1024 * 1024 if n_files == 1 else 1024 * 1024)
                    if not data:
                        continue
                    comp = make_compressor(codec, level)
                    out += len(comp.compress(data) + comp.flush())
                    sample += len(data)
        except OSError:
            pass
    if not sample:
        sys.exit("Nothing to read (empty folder or file?)")
    ratio = out / sample
    guess = size * ratio
    part = args.part_mb * 1024 * 1024
    print(f"Input:           {src}")
    print(f"Contents:        {n_files} file(s), {human(size)}")
    print(f"Codec:           {codec} level {level}")
    print(f"Estimated size:  ~{human(guess)}  ({ratio * 100:.1f}% of original)")
    print(f"Email parts:     ~{max(1, -(-int(guess) // int(part)))} x {args.part_mb:g} MB")
    if ratio > 0.9:
        print("This looks mostly already-compressed (scans, photos, PDFs, video?). It will barely shrink.")


def cmd_compress(args) -> None:
    src = os.path.abspath(clean_input(args.path))
    if not os.path.exists(src):
        sys.exit(f"Not found: {src}")
    is_dir = os.path.isdir(src)
    codec = pick_codec(args.codec)
    level = args.level if args.level is not None else default_level(codec)
    part_size = int(args.part_mb * 1024 * 1024) if args.part_mb > 0 else 2 ** 62  # 0 = one file
    name = os.path.basename(src)

    if args.out:
        base = args.out
    else:
        base = src  # parts go next to the folder/file: "My Folder.sqz.001"
    for old in glob.glob(glob.escape(base) + ".sqz.*"):
        os.remove(old)

    writer = PartWriter(base, part_size)
    comp = make_compressor(codec, level)
    skipped: list[str] = []

    if is_dir:
        n_files, total = folder_stats(src)
        print(f"Packing folder '{name}': {n_files} files, {human(total)}")
        sink = CompressSink(comp, writer, total, "Compressing")
        with tarfile.open(fileobj=sink, mode="w|", format=tarfile.PAX_FORMAT) as tar:
            for dirpath, dirnames, filenames in os.walk(src):
                dirnames.sort()
                rel = os.path.relpath(dirpath, os.path.dirname(src))
                tar.add(dirpath, arcname=rel, recursive=False)
                for fn in sorted(filenames):
                    full = os.path.join(dirpath, fn)
                    if os.path.islink(full) or not os.path.isfile(full):
                        continue
                    try:
                        with open(full, "rb"):
                            pass
                        tar.add(full, arcname=os.path.join(rel, fn), recursive=False)
                    except OSError as e:
                        skipped.append(f"{full} ({e.strerror})")
        sink.finish()
    else:
        n_files, total = 1, os.path.getsize(src)
        sink = CompressSink(comp, writer, total, "Compressing")
        with open(src, "rb") as f:
            while True:
                data = f.read(READ_CHUNK)
                if not data:
                    break
                sink.write(data)
        sink.finish()

    manifest = {
        "tool": "super-squeeze",
        "version": 2,
        "kind": "folder" if is_dir else "file",
        "original_name": name,
        "original_size": total,
        "file_count": n_files - len(skipped),
        "sha256": sink.sha.hexdigest(),  # of the file, or of the tar stream for folders
        "codec": codec,
        "compressed_size": writer.total,
        "part_size": part_size,
        "parts": [os.path.basename(p) for p in writer.paths],
    }
    with open(f"{base}.sqz.json", "w", encoding="utf-8") as m:
        json.dump(manifest, m, indent=2, ensure_ascii=False)

    ratio = writer.total / total * 100 if total else 0
    print(f"Original:   {human(total)} ({n_files} file{'s' if n_files != 1 else ''})")
    print(f"Compressed: {human(writer.total)} ({ratio:.1f}%) with {codec} level {level}")
    print(f"Parts:      {len(writer.paths)}" + (f" x up to {args.part_mb:g} MB" if args.part_mb > 0 else " (single file)"))
    for p in writer.paths[:5]:
        print("  ", p)
    if len(writer.paths) > 5:
        print(f"   ... and {len(writer.paths) - 5} more")
    print(f"Manifest:   {base}.sqz.json  (send it with the first part)")
    if skipped:
        print(f"\nSkipped {len(skipped)} unreadable file(s):")
        for s in skipped[:10]:
            print("  ", s)
    if len(writer.paths) > 10:
        print(f"\nHeads up: that's {len(writer.paths)} emails. A file-transfer link "
              "is probably easier for something this size.")


def find_parts(arg: str) -> tuple[list[str], dict | None]:
    """Accept a manifest, any part, or the base name; return ordered part paths."""
    arg = clean_input(arg)
    manifest = None
    if arg.endswith(".sqz.json"):
        base = arg[: -len(".sqz.json")]
    else:
        base = re.sub(r"\.sqz\.\d{3}$", "", arg)
    mpath = base + ".sqz.json"
    if os.path.exists(mpath):
        with open(mpath, encoding="utf-8") as m:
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


def safe_extract(tar: tarfile.TarFile, dest: str) -> int:
    """Extract a streamed tar without letting any entry escape `dest`."""
    dest_abs = os.path.abspath(dest)
    count = 0
    use_filter = hasattr(tarfile, "data_filter")
    for member in tar:
        target = os.path.abspath(os.path.join(dest_abs, member.name))
        if os.path.commonpath([dest_abs, target]) != dest_abs:
            print(f"\nSkipping unsafe path: {member.name}")
            continue
        if not (member.isfile() or member.isdir()):
            continue  # ignore links/devices
        if use_filter:
            tar.extract(member, dest_abs, filter="data")
        else:
            tar.extract(member, dest_abs)
        if member.isfile():
            count += 1
    return count


def cmd_restore(args) -> None:
    parts, manifest = find_parts(args.path)
    with open(parts[0], "rb") as f:
        head = f.read(6)
    codec = next((c for magic, c in MAGIC.items() if head.startswith(magic)), None)
    if not codec:
        sys.exit("Unrecognised data in first part (not zstd, xz or gzip).")
    if codec == "zstd" and not zstandard:
        sys.exit("These parts use zstd: pip install zstandard")

    parts_dir = os.path.dirname(parts[0]) or "."
    total_in = sum(os.path.getsize(p) for p in parts)
    reader = PartReader(parts)
    started = time.time()
    last = [0.0]

    def tick():
        now = time.time()
        if now - last[0] > 0.25:
            progress(reader.read_bytes, total_in, started, "Restoring")
            last[0] = now

    if codec == "zstd":
        raw = zstandard.ZstdDecompressor().stream_reader(reader, read_size=READ_CHUNK)
    elif codec == "xz":
        raw = lzma.LZMAFile(reader, "rb")
    else:
        raw = gzip.GzipFile(fileobj=reader, mode="rb")
    stream = HashingReader(raw, tick)

    if manifest and manifest.get("kind"):
        is_folder = manifest["kind"] == "folder"
    else:
        block = stream.peek(512)
        is_folder = len(block) >= 262 and block[257:262] == b"ustar"

    if is_folder:
        dest = args.out or parts_dir
        root = manifest.get("original_name") if manifest else None
        if root and os.path.exists(os.path.join(dest, root)) and not args.force and not args.out:
            dest = os.path.join(dest, "restored")
            print(f"'{root}' already exists here, so restoring into: {dest}")
        os.makedirs(dest, exist_ok=True)
        with tarfile.open(fileobj=stream, mode="r|") as tar:
            n = safe_extract(tar, dest)
        stream.drain()
        progress(total_in, total_in, started, "Restoring")
        sys.stderr.write("\n")
        where = os.path.join(dest, root) if root else dest
        print(f"Restored folder with {n} file(s) -> {where}")
    else:
        if args.out:
            out_path = args.out
        elif manifest:
            out_path = os.path.join(parts_dir, manifest["original_name"])
        else:
            out_path = re.sub(r"\.sqz\.\d{3}$", "", parts[0])
        if os.path.exists(out_path) and not args.force:
            root_, ext = os.path.splitext(out_path)
            out_path = f"{root_}.restored{ext}"
        with open(out_path, "wb") as out:
            while True:
                data = stream.read(READ_CHUNK)
                if not data:
                    break
                out.write(data)
        progress(total_in, total_in, started, "Restoring")
        sys.stderr.write("\n")
        print(f"Restored {human(stream.count)} -> {out_path}")

    if manifest and manifest.get("sha256"):
        if stream.sha.hexdigest() == manifest["sha256"]:
            print("Checksum OK: identical to the original.")
        else:
            sys.exit("CHECKSUM MISMATCH: a part is corrupted or out of order.")
    else:
        print("No checksum in manifest to compare (decompression itself succeeded).")


def main() -> None:
    p = argparse.ArgumentParser(
        description="Compress a file or a whole folder and split it into email-sized parts.")
    sub = p.add_subparsers(dest="cmd", required=True)

    for name in ("compress", "estimate"):
        s = sub.add_parser(name)
        s.add_argument("path", help="a file, or a folder (everything inside is included)")
        s.add_argument("--part-mb", type=float, default=18,
                       help="max size of each part in MB (default 18; email encoding adds ~33%%, "
                            "so 18 MB fits a 25 MB attachment limit). Use 0 for one single file.")
        s.add_argument("--codec", choices=["auto", "zstd", "xz"], default="auto")
        s.add_argument("--level", type=int, default=None,
                       help="compression level (zstd 1-22, xz 0-9). Higher = smaller but slower.")
        if name == "compress":
            s.add_argument("--out", help="base path/name for the parts (default: next to the input)")

    r = sub.add_parser("restore")
    r.add_argument("path", help="the .sqz.json manifest or any .sqz.NNN part")
    r.add_argument("--out", help="output file, or folder to restore into")
    r.add_argument("--force", action="store_true", help="overwrite existing output")

    args = p.parse_args()
    {"compress": cmd_compress, "restore": cmd_restore, "estimate": cmd_estimate}[args.cmd](args)


if __name__ == "__main__":
    main()
