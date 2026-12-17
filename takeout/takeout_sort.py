#!/usr/bin/env python3
"""Extract Google Takeout zips and sort the media into the media-manager backup layout.

Layout written under --dest (default /Volumes/seagate1/sorted):
  raw/yearYYYY/monthMM/dayDD/HHMMSS_<name>          raw camera files
  edited/yearYYYY/monthMM/dayDD/HHMMSS_<name>       camera JPEGs and DXO/Lightroom style exports
  other/phone/yearYYYY/monthMM/dayDD/HHMMSS_<name>  phone photos, screenshots, motion-photo parts
  videos/YYYY/MM/DD-HHMMSS_<name>                   videos
  undated/<kind>/<year-hint>/<name>                 nothing usable for a timestamp
  other/takeout_misc/<zip-path>                     anything unrecognised
  _takeout_metadata/<zip>.jsonl.gz                  every Google JSON sidecar, verbatim

Workflow (all state lives in a SQLite db so every step is resumable):
  scan    index zips, read sidecars, dedupe by CRC32+size, check what is already in the library
  run     extract canonical files, read EXIF, place them (use --zip / --limit-zips to try a subset)
  report  summary, albums manifest, undated list, lost-zip hints, zips that are safe to delete
  merge   copy another already-sorted tree (e.g. "Seagate new/sorted") into --dest
"""
import argparse
import collections
import csv
import datetime as dt
import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import zipfile
import zlib
from zoneinfo import ZoneInfo

DEFAULT_SRC = "/Volumes/Seagate new/downloads"
DEFAULT_DEST = "/Volumes/seagate1/sorted"
DEFAULT_STATE = os.path.expanduser("~/.takeout_sort")
EXISTING_ROOTS = ["/Volumes/seagate1/sorted", "/Volumes/Seagate new/sorted"]

RAW_EXT = {".cr3", ".cr2", ".dng", ".rw2", ".raw", ".arw", ".nef", ".orf", ".raf"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".wmv", ".3gp", ".mts", ".mpg"}
MOTION_EXT = {".mp", ".mp~2", ".mp~3"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".heic", ".gif", ".webp", ".tif", ".tiff", ".bmp"}
CAMERA_MAKES = ("canon", "panasonic", "fuji", "nikon", "sony", "olympus", "om digital", "leica",
                "pentax", "ricoh", "sigma", "dji", "gopro")
EDITED_MARKERS = re.compile(r"(_DXO|-Enhanced|-NR\b|-edited|-CR3|-HDR|-Edit\b|-DeNoise|-Sharpen)", re.I)
SIDECAR_SKIP = {"metadata.json", "print-subscriptions.json", "shared_album_comments.json",
                "user-generated-memory-titles.json"}
SUPP = ".supplemental-metadata"
SUPP_PREFIXES = [SUPP[:i] for i in range(len(SUPP), 1, -1)]
NAME_DATE = re.compile(
    r"(?:^|[^0-9])((?:19|20)\d{2})[-_]?(0[1-9]|1[0-2])[-_]?(0[1-9]|[12]\d|3[01])"
    r"(?:[-_ T]?([01]\d|2[0-3])([0-5]\d)([0-5]\d))?")
EXIF_DATE = re.compile(r"(\d{4}):(\d\d):(\d\d) (\d\d):(\d\d):(\d\d)")
LIB_PREFIX = re.compile(r"^(?:\d{2}-)?\d{6}_")
MIN_YEAR = 1995
DONE = ("done", "present")


# ---------------------------------------------------------------- helpers
def ext_of(name):
    base = os.path.basename(name).lower()
    m = re.search(r"\.mp~\d+$", base)
    return m.group(0) if m else os.path.splitext(base)[1]


def kind_of(name):
    e = ext_of(name)
    if e == ".json":
        return "json"
    if e in RAW_EXT:
        return "raw"
    if e in VIDEO_EXT:
        return "video"
    if e in MOTION_EXT:
        return "motion"
    if e in IMAGE_EXT:
        return "image"
    return "other"


def sidecar_media_name(json_base):
    """Media filename a sidecar refers to, handling Takeout's truncation and (n) duplicate quirks."""
    s = json_base[:-5]
    dup = ""
    m = re.search(r"(\(\d+\))$", s)
    if m:
        dup, s = m.group(1), s[:m.start()]
    for p in SUPP_PREFIXES:
        if s.endswith(p):
            s = s[:-len(p)]
            break
    if dup:
        stem, ext = os.path.splitext(s)
        s = stem + dup + ext
    return s.lower()


def valid_dt(d):
    return d is not None and MIN_YEAR <= d.year <= dt.datetime.now().year + 1


def parse_exif_date(v):
    m = EXIF_DATE.match(v or "")
    if not m:
        return None
    try:
        d = dt.datetime(*map(int, m.groups()))
    except ValueError:
        return None
    return d if valid_dt(d) else None


def name_date(name):
    m = NAME_DATE.search(os.path.basename(name))
    if not m:
        return None
    y, mo, d, h, mi, s = m.groups()
    try:
        r = dt.datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0), int(s or 0))
    except ValueError:
        return None
    return r if valid_dt(r) else None


def crc32_file(path):
    c = 0
    with open(path, "rb") as f:
        while chunk := f.read(8 << 20):
            c = zlib.crc32(chunk, c)
    return c & 0xFFFFFFFF


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def connect(state):
    os.makedirs(state, exist_ok=True)
    db = sqlite3.connect(os.path.join(state, "state.db"))
    db.executescript("""
    CREATE TABLE IF NOT EXISTS zips(name TEXT PRIMARY KEY, size INT, scanned INT DEFAULT 0, processed INT DEFAULT 0);
    CREATE TABLE IF NOT EXISTS entries(
        id INTEGER PRIMARY KEY, zip TEXT, name TEXT, size INT, crc INT, ext TEXT, folder TEXT, kind TEXT,
        year_hint INT, offset INT, status TEXT DEFAULT 'pending', dup_of INT, taken INT, dest TEXT,
        ts TEXT, ts_src TEXT, err TEXT);
    CREATE INDEX IF NOT EXISTS entries_key ON entries(crc, size);
    CREATE INDEX IF NOT EXISTS entries_zip ON entries(zip, status);
    CREATE TABLE IF NOT EXISTS sidecars(folder TEXT, media TEXT, title TEXT, taken INT, zip TEXT, used INT DEFAULT 0);
    CREATE INDEX IF NOT EXISTS sidecars_k ON sidecars(folder, media);
    CREATE TABLE IF NOT EXISTS merged(src TEXT PRIMARY KEY, dest TEXT, status TEXT);
    """)
    return db


def zip_files(src, only=None):
    out = []
    for n in sorted(os.listdir(src)):
        if n.startswith("._") or not n.lower().endswith(".zip"):
            continue
        if only and not any(o in n for o in only):
            continue
        out.append(n)
    return out


# ---------------------------------------------------------------- library index
def library_index(roots):
    """(original lower-case name, size) -> path for everything already sorted."""
    idx = {}
    for root in roots:
        if not os.path.isdir(root):
            continue
        for dp, _, fns in os.walk(root):
            if "_takeout_metadata" in dp:
                continue
            for f in fns:
                if f.startswith("._") or f == ".DS_Store":
                    continue
                p = os.path.join(dp, f)
                try:
                    sz = os.stat(p).st_size
                except OSError:
                    continue
                idx.setdefault((LIB_PREFIX.sub("", f).lower(), sz), p)
    return idx


# ---------------------------------------------------------------- scan
def cmd_scan(a):
    db = connect(a.state)
    meta_dir = os.path.join(a.dest, "_takeout_metadata")
    os.makedirs(meta_dir, exist_ok=True)
    for zn in zip_files(a.src, a.zip):
        size = os.path.getsize(os.path.join(a.src, zn))
        row = db.execute("SELECT size, scanned FROM zips WHERE name=?", (zn,)).fetchone()
        if row and row[1] and row[0] == size:
            continue
        log("scanning", zn)
        db.execute("DELETE FROM entries WHERE zip=?", (zn,))
        db.execute("DELETE FROM sidecars WHERE zip=?", (zn,))
        try:
            z = zipfile.ZipFile(os.path.join(a.src, zn))
        except zipfile.BadZipFile as e:
            log("  BAD ZIP", zn, e)
            continue
        infos = [i for i in z.infolist() if not i.is_dir()]
        for i in infos:
            parts = i.filename.split("/")
            yh = None
            for p in parts:
                m = re.match(r"Photos from (\d{4})$", p)
                if m:
                    yh = int(m.group(1))
            db.execute("INSERT INTO entries(zip,name,size,crc,ext,folder,kind,year_hint,offset) VALUES(?,?,?,?,?,?,?,?,?)",
                       (zn, i.filename, i.file_size, i.CRC, ext_of(i.filename), "/".join(parts[:-1]),
                        kind_of(i.filename), yh, i.header_offset))
        # sidecars: keep verbatim (GPS, descriptions, albums) and index the fields needed for dating
        js = sorted((i for i in infos if kind_of(i.filename) == "json"), key=lambda i: i.header_offset)
        with gzip.open(os.path.join(meta_dir, zn + ".jsonl.gz"), "wt", encoding="utf-8") as gz:
            for i in js:
                raw = z.read(i.filename).decode("utf-8", "replace")
                gz.write(json.dumps({"path": i.filename, "json": raw}) + "\n")
                base = os.path.basename(i.filename)
                if base in SIDECAR_SKIP:
                    continue
                try:
                    d = json.loads(raw)
                    taken = int(d.get("photoTakenTime", {}).get("timestamp", 0)) or None
                    title = d.get("title", "")
                except (ValueError, TypeError, AttributeError):
                    taken, title = None, ""
                db.execute("INSERT INTO sidecars(folder,media,title,taken,zip) VALUES(?,?,?,?,?)",
                           ("/".join(i.filename.split("/")[:-1]), sidecar_media_name(base), title.lower(), taken, zn))
        db.execute("INSERT OR REPLACE INTO zips(name,size,scanned,processed) VALUES(?,?,1,0)", (zn, size))
        db.commit()
    pair_sidecars(db)
    dedupe(db)
    check_existing(db, a)
    cmd_status(a)


def pair_sidecars(db):
    log("pairing sidecars with media")
    side = {}
    long_by_folder = collections.defaultdict(list)
    for folder, media, title, taken, rid in db.execute("SELECT folder,media,title,taken,rowid FROM sidecars"):
        side[(folder, media)] = (taken, rid)
        side.setdefault((folder, "title:" + title), (taken, rid))
        if len(media) >= 40:
            long_by_folder[folder].append((media, taken, rid))
    used, updates = set(), []
    for eid, folder, name in db.execute("SELECT id,folder,name FROM entries WHERE kind NOT IN ('json','other')"):
        base = os.path.basename(name).lower()
        hit = None
        for c in (base, re.sub(r"-edited(\.[^.]+)$", r"\1", base), "title:" + base):
            hit = side.get((folder, c))
            if hit:
                break
        if not hit:
            for media, taken, rid in long_by_folder.get(folder, ()):
                if base.startswith(media):
                    hit = (taken, rid)
                    break
        if hit:
            used.add(hit[1])
            updates.append((hit[0], eid))
    db.executemany("UPDATE entries SET taken=? WHERE id=?", updates)
    db.execute("UPDATE sidecars SET used=0")
    db.executemany("UPDATE sidecars SET used=1 WHERE rowid=?", [(r,) for r in used])
    db.commit()


def dedupe(db):
    """Keep one canonical copy per CRC32+size; prefer one already placed, then 'Photos from YYYY' over albums."""
    log("deduplicating by CRC32+size")
    db.execute("UPDATE entries SET status='pending', dup_of=NULL WHERE status='dup'")
    groups = collections.defaultdict(list)
    for eid, crc, size, yh, zn, st in db.execute(
            "SELECT id,crc,size,year_hint,zip,status FROM entries WHERE kind!='json' "
            "AND status IN ('pending','done','present')"):
        groups[(crc, size)].append((0 if st in DONE else 1, 0 if yh else 1, zn, eid, st))
    upd = []
    for g in groups.values():
        if len(g) < 2:
            continue
        g.sort()
        upd.extend((g[0][3], e[3]) for e in g[1:] if e[4] == "pending")
    db.executemany("UPDATE entries SET status='dup', dup_of=? WHERE id=?", upd)
    db.execute("UPDATE entries SET status='skip' WHERE kind='json' AND status='pending'")
    db.commit()


def check_existing(db, a):
    log("checking against existing library")
    idx = library_index(a.existing if a.existing is not None else EXISTING_ROOTS)
    log("  library files indexed:", len(idx))
    n = 0
    for eid, name, size, crc in db.execute(
            "SELECT id,name,size,crc FROM entries WHERE status='pending' AND kind!='json'").fetchall():
        p = idx.get((os.path.basename(name).lower(), size))
        if p and crc32_file(p) == crc:
            db.execute("UPDATE entries SET status='present', dest=? WHERE id=?", (p, eid))
            n += 1
    db.commit()
    log("  already present (verified by CRC32):", n)


# ---------------------------------------------------------------- run
def exif_batch(paths):
    if not paths:
        return {}
    cmd = ["exiftool", "-q", "-j", "-fast2", "-api", "QuickTimeUTC=1", "-charset", "filename=UTF8",
           "-DateTimeOriginal", "-CreateDate", "-MediaCreateDate", "-Make", "-@", "-"]
    p = subprocess.run(cmd, input="\n".join(paths), text=True, capture_output=True)
    out = {}
    try:
        for d in json.loads(p.stdout or "[]"):
            out[d["SourceFile"]] = d
    except ValueError:
        pass
    return out


def resolve_time(kind, name, exif, taken, tz):
    sidecar = None
    if taken:
        sidecar = dt.datetime.fromtimestamp(taken, tz).replace(tzinfo=None)
    ex = {k: parse_exif_date(str(exif.get(k, ""))) for k in ("DateTimeOriginal", "CreateDate", "MediaCreateDate")}
    if kind == "video":
        order = [("sidecar", sidecar), ("MediaCreateDate", ex["MediaCreateDate"]), ("CreateDate", ex["CreateDate"])]
    else:
        order = [("DateTimeOriginal", ex["DateTimeOriginal"]), ("CreateDate", ex["CreateDate"]), ("sidecar", sidecar)]
    order.append(("filename", name_date(name)))
    for src, d in order:
        if valid_dt(d):
            return d, src
    return None, None


def is_camera(make):
    m = (make or "").lower()
    return any(c in m for c in CAMERA_MAKES)


def dest_path(root, kind, name, ts, year_hint, make):
    base = os.path.basename(name)
    if ts is None:
        return os.path.join(root, "undated", kind, str(year_hint or "unknown"), base)
    day = os.path.join(f"year{ts.year}", f"month{ts.month:02d}", f"day{ts.day:02d}")
    prefixed = f"{ts:%H%M%S}_{base}"
    if kind == "raw":
        return os.path.join(root, "raw", day, prefixed)
    if kind == "video":
        return os.path.join(root, "videos", f"{ts.year}", f"{ts.month:02d}", f"{ts:%d-%H%M%S}_{base}")
    if kind == "image" and (EDITED_MARKERS.search(base) or is_camera(make)):
        return os.path.join(root, "edited", day, prefixed)
    return os.path.join(root, "other", "phone", day, prefixed)


def place(src, dest, size, crc):
    """Move src to dest. Identical content already there => 'present'; different content => numeric suffix."""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    stem, ext = os.path.splitext(dest)
    cand, n = dest, 1
    while os.path.exists(cand):
        if os.path.getsize(cand) == size and crc32_file(cand) == crc:
            os.remove(src)
            return "present", cand
        n += 1
        cand = f"{stem}_{n}{ext}"
    shutil.move(src, cand)
    return "done", cand


def cmd_run(a):
    db = connect(a.state)
    tz = ZoneInfo(a.tz)
    staging = os.path.join(os.path.dirname(os.path.abspath(a.dest)), ".takeout_staging")
    zips = [r[0] for r in db.execute("SELECT name FROM zips WHERE scanned=1 ORDER BY name")]
    if a.zip:
        zips = [z for z in zips if any(s in z for s in a.zip)]
    if a.limit_zips:
        zips = [z for z in zips if db.execute(
            "SELECT 1 FROM entries WHERE zip=? AND status IN ('pending','error') AND kind!='json' LIMIT 1", (z,)).fetchone()]
        zips = zips[:a.limit_zips]
    for zn in zips:
        rows = db.execute("SELECT id,name,size,crc,kind,year_hint,taken FROM entries WHERE zip=? "
                          "AND status IN ('pending','error') AND kind!='json' ORDER BY offset", (zn,)).fetchall()
        if not rows:
            db.execute("UPDATE zips SET processed=1 WHERE name=?", (zn,))
            db.commit()
            continue
        need = sum(r[2] for r in rows)
        os.makedirs(a.dest, exist_ok=True)
        free = shutil.disk_usage(a.dest).free
        if free < need + a.reserve_gb * 1e9:
            log(f"STOP: not enough space for {zn} (need {need/1e9:.1f} GB, free {free/1e9:.1f} GB)")
            return 1
        log(f"{zn}: extracting {len(rows)} files ({need/1e9:.1f} GB)")
        zdir = os.path.join(staging, zn)
        shutil.rmtree(zdir, ignore_errors=True)
        os.makedirs(zdir)
        staged = {}
        z = zipfile.ZipFile(os.path.join(a.src, zn))
        for eid, name, size, crc, kind, yh, taken in rows:
            tmp = os.path.join(zdir, f"{eid}_{os.path.basename(name)}")
            try:
                with z.open(name) as fi, open(tmp, "wb") as fo:  # zipfile verifies CRC32 at EOF
                    shutil.copyfileobj(fi, fo, 8 << 20)
                if os.path.getsize(tmp) != size:
                    raise IOError("size mismatch")
                staged[eid] = tmp
            except Exception as e:
                db.execute("UPDATE entries SET status='error', err=? WHERE id=?", (str(e), eid))
                if os.path.exists(tmp):
                    os.remove(tmp)
        db.commit()
        exif = exif_batch(list(staged.values()))
        counts = collections.Counter()
        for eid, name, size, crc, kind, yh, taken in rows:
            tmp = staged.get(eid)
            if not tmp:
                counts["error"] += 1
                continue
            try:
                ex = exif.get(tmp, {})
                if kind == "other":
                    dest, ts, src = os.path.join(a.dest, "other", "takeout_misc", name), None, "n/a"
                else:
                    ts, src = resolve_time(kind, name, ex, taken, tz)
                    dest = dest_path(a.dest, kind, name, ts, yh, ex.get("Make"))
                status, final = place(tmp, dest, size, crc)
                if ts and status == "done":
                    t = ts.timestamp()
                    os.utime(final, (t, t))
                db.execute("UPDATE entries SET status=?, dest=?, ts=?, ts_src=?, err=NULL WHERE id=?",
                           (status, final, ts.isoformat() if ts else None, src, eid))
                counts[status] += 1
            except Exception as e:
                db.execute("UPDATE entries SET status='error', err=? WHERE id=?", (str(e), eid))
                counts["error"] += 1
            if sum(counts.values()) % 200 == 0:
                db.commit()
        db.commit()
        shutil.rmtree(zdir, ignore_errors=True)
        pending = db.execute("SELECT COUNT(*) FROM entries WHERE zip=? AND status IN ('pending','error') AND kind!='json'",
                             (zn,)).fetchone()[0]
        db.execute("UPDATE zips SET processed=? WHERE name=?", (0 if pending else 1, zn))
        db.commit()
        log(f"  {zn} done: {dict(counts)}")
    return 0


# ---------------------------------------------------------------- report / status
def cmd_status(a):
    db = connect(a.state)
    print("zips scanned:", db.execute("SELECT COUNT(*) FROM zips WHERE scanned=1").fetchone()[0],
          " processed:", db.execute("SELECT COUNT(*) FROM zips WHERE processed=1").fetchone()[0])
    print(f"{'kind':8}{'status':10}{'files':>8}{'GB':>9}")
    for k, s, c, sz in db.execute("SELECT kind,status,COUNT(*),SUM(size) FROM entries GROUP BY 1,2 ORDER BY 1,2"):
        print(f"{k:8}{s:10}{c:8}{(sz or 0)/1e9:9.1f}")


def write_csv(path, header, rows):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def cmd_report(a):
    db = connect(a.state)
    rep = os.path.join(a.state, "reports")
    os.makedirs(rep, exist_ok=True)
    cmd_status(a)

    safe = []
    for (zn,) in db.execute("SELECT name FROM zips WHERE scanned=1 ORDER BY name").fetchall():
        bad = db.execute("""
            SELECT COUNT(*) FROM entries e LEFT JOIN entries c ON c.id=e.dup_of
            WHERE e.zip=? AND e.kind!='json' AND NOT (
                e.status IN ('done','present') OR (e.status='dup' AND c.status IN ('done','present')))""", (zn,)).fetchone()[0]
        if not bad:
            safe.append(zn)
    with open(os.path.join(rep, "safe_to_delete_zips.txt"), "w") as f:
        f.write("\n".join(safe) + "\n")
    print("zips fully verified (safe to delete):", len(safe))

    write_csv(os.path.join(rep, "albums.csv"), ["dest", "album"], db.execute("""
        SELECT COALESCE(c.dest, e.dest), e.folder FROM entries e JOIN entries c ON c.id=COALESCE(e.dup_of, e.id)
        WHERE e.kind!='json' AND e.year_hint IS NULL AND COALESCE(c.dest, e.dest) IS NOT NULL GROUP BY 1,2"""))
    write_csv(os.path.join(rep, "undated.csv"), ["dest", "source"],
              db.execute("SELECT dest, zip||':'||name FROM entries WHERE dest LIKE '%/undated/%'"))
    write_csv(os.path.join(rep, "errors.csv"), ["zip", "name", "error"],
              db.execute("SELECT zip,name,err FROM entries WHERE status='error'"))
    write_csv(os.path.join(rep, "ts_sources.csv"), ["kind", "source", "files"],
              db.execute("SELECT kind, ts_src, COUNT(*) FROM entries WHERE ts_src IS NOT NULL GROUP BY 1,2"))

    # Hints for the lost zip: sidecars whose media is nowhere, and edited exports whose raw is absent.
    write_csv(os.path.join(rep, "lost_zip_hints_orphan_sidecars.csv"), ["folder", "expected_media", "taken_utc", "zip"],
              [(f, m, dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat() if t else "", z)
               for f, m, t, z in db.execute("SELECT folder,media,taken,zip FROM sidecars WHERE used=0 ORDER BY taken")])
    raws = {os.path.splitext(os.path.basename(n))[0].lower() for (n,) in db.execute("SELECT name FROM entries WHERE kind='raw'")}
    code = re.compile(r"((?:0F1A|1K8A|7F5A)\d{4})", re.I)
    rows = []
    # Only 2024+ exports: for those years every export has its raw uploaded, so a missing raw is suspicious.
    for n, zn in db.execute("SELECT name,zip FROM entries WHERE kind='image' AND year_hint>=2024"):
        m = code.search(os.path.basename(n))
        if m and EDITED_MARKERS.search(n) and m.group(1).lower() not in raws:
            rows.append((n, m.group(1).upper(), zn))
    write_csv(os.path.join(rep, "lost_zip_hints_edited_without_raw.csv"), ["edited_file", "missing_raw_stem", "zip"], rows)
    print("reports written to", rep)


# ---------------------------------------------------------------- merge
def cmd_merge(a):
    """Merge a tree into --dest by content: a file whose bytes already exist anywhere under --dest or
    --match-roots (any name or folder) is 'present'; otherwise it is copied to --dest keeping its relative
    path (numeric suffix on a name clash). Copies are verified by MD5. --delete-source removes each source
    file only once identical content is confirmed at the destination."""
    db = connect(a.state)
    roots = [a.dest] + list(a.match_roots or [])
    by_size = collections.defaultdict(list)
    for root in roots:
        for dp, _, fns in os.walk(root):
            for f in fns:
                if f.startswith("._") or f == ".DS_Store" or f.endswith(".part"):
                    continue
                q = os.path.join(dp, f)
                by_size[os.path.getsize(q)].append(q)
    log("indexed", sum(map(len, by_size.values())), "files in", roots)
    md5s = {}

    def md5(path):
        if path not in md5s:
            h = hashlib.md5()
            with open(path, "rb") as f:
                while chunk := f.read(8 << 20):
                    h.update(chunk)
            md5s[path] = h.hexdigest()
        return md5s[path]

    files = []
    for dp, _, fns in os.walk(a.merge_src):
        files += [os.path.join(dp, f) for f in fns if not f.startswith("._") and f != ".DS_Store"]
    files.sort()
    log("merge candidates:", len(files))
    c = collections.Counter()
    for i, p in enumerate(files, 1):
        row = db.execute("SELECT status FROM merged WHERE src=?", (p,)).fetchone()
        if row and row[0] in ("done", "present") and a.delete_source:
            os.remove(p)
            c["already"] += 1
            continue
        size = os.path.getsize(p)
        src_md5 = md5(p)
        final = None
        for q in by_size.get(size, []):
            if q != p and os.path.exists(q) and md5(q) == src_md5:
                final, status = q, "present"
                break
        if final is None:
            status = "done"
            dest = os.path.join(a.dest, os.path.relpath(p, a.merge_src))
            stem, ext = os.path.splitext(dest)
            final, n = dest, 1
            while os.path.exists(final):
                n += 1
                final = f"{stem}_{n}{ext}"
            if shutil.disk_usage(a.dest).free < size + a.reserve_gb * 1e9:
                log("STOP: out of space")
                db.commit()
                return 1
            os.makedirs(os.path.dirname(final), exist_ok=True)
            tmp = final + ".part"
            shutil.copyfile(p, tmp)
            shutil.copystat(p, tmp)
            if os.path.getsize(tmp) != size or md5(tmp) != src_md5:
                os.remove(tmp)
                c["error"] += 1
                db.execute("INSERT OR REPLACE INTO merged VALUES(?,?,?)", (p, final, "error"))
                log("  ERROR copying", p)
                continue
            os.replace(tmp, final)
            md5s[final] = md5s.pop(tmp)
            by_size[size].append(final)
        if a.delete_source:
            os.remove(p)
        db.execute("INSERT OR REPLACE INTO merged VALUES(?,?,?)", (p, final, status))
        c[status] += 1
        if i % 200 == 0:
            db.commit()
            log(f"  {i}/{len(files)} {dict(c)}")
    db.commit()
    log("merge finished:", dict(c))
    return 0


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["scan", "run", "status", "report", "merge"])
    p.add_argument("--src", default=DEFAULT_SRC)
    p.add_argument("--dest", default=DEFAULT_DEST)
    p.add_argument("--state", default=DEFAULT_STATE)
    p.add_argument("--existing", nargs="*", help="roots to dedupe against (default: both sorted trees)")
    p.add_argument("--zip", nargs="*", help="only zips whose name contains one of these strings")
    p.add_argument("--limit-zips", type=int)
    p.add_argument("--tz", default="Europe/London")
    p.add_argument("--reserve-gb", type=float, default=20)
    p.add_argument("--merge-src", default="/Volumes/Seagate new/sorted")
    p.add_argument("--match-roots", nargs="*", help="merge: extra folders to compare content against (besides --dest)")
    p.add_argument("--delete-source", action="store_true", help="merge: remove each source file once identical content is confirmed at the destination")
    a = p.parse_args()
    sys.exit({"scan": cmd_scan, "run": cmd_run, "status": cmd_status, "report": cmd_report,
              "merge": cmd_merge}[a.command](a) or 0)


if __name__ == "__main__":
    main()
