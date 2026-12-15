# Super Squeeze

Pick a folder (or a single file). Everything inside it, every subfolder
included, is compressed as hard as possible and split into email-sized parts
(18 MB by default). The recipient rebuilds the exact same folder from the parts.

## Can it make any 4 GB file 20 MB?

No, and no tool can. Lossless compression works by finding repetition. If any
4 GB file could become 20 MB, there would be far more possible 4 GB files than
20 MB ones, so many different inputs would have to share the same output and
could never be told apart on restore. In practice:

| File type | Typical result |
|---|---|
| Logs, CSV, JSON, SQL dumps, text | 5–20× smaller (4 GB → 200–800 MB, sometimes less) |
| VM disks / mostly empty images | can shrink a lot |
| Video, photos, music, .zip, .apk, installers | 0–5% smaller |

So for a 4 GB video you will still get about 220 parts of 18 MB. For anything
over about 200 MB a file-transfer link (Drive, OneDrive, WeTransfer, etc.) is
usually more practical than email. Run `estimate` first to see what you'd get.

## Two ways to use it

### 1. Web version (hosted on Vercel)
`public/index.html`: everything runs in the visitor's browser with gzip, so
nothing is uploaded and there's no server cost. Choose a root folder and all
files in all subfolders are packed (empty folders are skipped by browsers).
In Chrome/Edge, parts are written straight into a folder and Restore rebuilds
the folder tree directly. Firefox/Safari restore a folder as a `.tar` file
(open with 7-Zip, or `tar -xf name.tar`).

Vercel's own servers can't do the compression: their functions only accept
uploads of a few MB, far too small for a 4 GB file. That's why the hosted part
is a static page.

### 2. Python command line (stronger compression)
```bash
pip install zstandard            # optional, but faster and smaller
python cli/squeeze.py estimate  "C:\path\to\My Folder"
python cli/squeeze.py compress  "C:\path\to\My Folder"  # -> "My Folder.sqz.001" ... + "My Folder.sqz.json"
python cli/squeeze.py restore   "My Folder.sqz.json"     # rebuilds the folder, verifies SHA-256
python cli/squeeze.py estimate  movie.mkv
python cli/squeeze.py compress  movie.mkv            # -> movie.mkv.sqz.001 ... + movie.mkv.sqz.json
python cli/squeeze.py compress  logs.tar --part-mb 18 --level 19
python cli/squeeze.py restore   movie.mkv.sqz.json   # verifies SHA-256
```
Uses zstd if installed, otherwise xz (built into Python). Restore auto-detects
zstd, xz and gzip, so it also restores parts made by the web version.
Memory use stays small even for multi-GB files: everything is streamed.

## Deploy to Vercel
1. Push this folder to a GitHub repo.
2. In Vercel: **Add New → Project**, import the repo, set **Application
   Preset** to **Other** (not Python), leave the override switches off, **Deploy**.

Or from the terminal: `npm i -g vercel && vercel --prod` inside this folder.

`public/squeeze.py` is a copy of `cli/squeeze.py` so visitors can download it.
If you change the script, copy it into `public/` again.

## Sending the parts
Attach the `.sqz.json` file plus one or a few parts per email (check your
provider's limit; Gmail and Outlook allow about 20–25 MB per email). The
recipient saves every part into one folder and uses the Restore box on the
site, or `python squeeze.py restore name.sqz.json`.
