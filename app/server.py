#!/usr/bin/env python3
"""Ripper Pipeline Monitor - one small web app for ARM -> TV organiser -> Tdarr -> Jellyfin.

Standard library only. Runs inside Docker on the Ripper with host networking and host PID namespace.
"""
import base64
import fcntl, glob, hashlib, hmac, http.client, json, mimetypes, os, re, secrets, shutil, socket
import sqlite3, subprocess, threading, time, urllib.error, urllib.parse, urllib.request, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# ------------------------------------------------------------------ config
E = os.environ.get
PORT          = int(E("PORT", "8090"))
PASSWORD      = E("APP_PASSWORD", "")
TDARR_URL     = E("TDARR_URL", "http://127.0.0.1:8265").rstrip("/")
TDARR_KEY     = E("TDARR_API_KEY", "")
ARM_URL       = E("ARM_URL", "http://10.10.1.77:8080").rstrip("/")
# links you click in the app: ARM and Tdarr have no reverse proxy, so always the Ripper's own address + port
ARM_LINK      = E("ARM_LINK", ARM_URL).rstrip("/")
TDARR_LINK    = E("TDARR_LINK", re.sub(r":\d+$", "", ARM_LINK) + ":8265").rstrip("/")
ARM_DB        = E("ARM_DB", "/arm/db/arm.db")
ARM_CONTAINER = E("ARM_CONTAINER", "arm-rippers")
ARM_LOGS      = Path(E("ARM_LOGS", "/mnt/scratch/arm/logs"))
DRIVE         = E("DRIVE", "/dev/sr0")
MATCHER_CFG   = Path(E("MATCHER_CONFIG", "/matcher/config.json"))
SUB_CACHE     = Path(E("SUB_CACHE", "/mnt/scratch/episode-matcher/data"))
OWNER_UID     = int(E("OWNER_UID", "1000"))
OWNER_GID     = int(E("OWNER_GID", "1000"))
VAAPI_DEVICE  = E("VAAPI_DEVICE", "/dev/dri/renderD128")

RAW        = Path("/mnt/scratch/arm/media/raw")
DONE_MOV   = Path("/mnt/scratch/arm/media/completed/movies")
DONE_TV    = Path("/mnt/scratch/arm/media/completed/tv")
UNIDENT    = Path("/mnt/scratch/arm/media/completed/unidentified")
WORK       = Path("/mnt/scratch/tvmatch/work")
READY      = Path("/mnt/scratch/tvmatch/ready")
STAGING    = Path("/mnt/scratch/tvmatch/staging")
UNMATCHED  = Path(E("UNMATCHED_DIR", "/mnt/scratch/tvmatch/unmatched"))   # on the Ripper, not the NAS
OLD_UNMATCHED = Path("/mnt/media/_rips/_unmatched")                          # where it used to be
MOVIES     = Path("/mnt/media/Movies")
TVSHOWS    = Path("/mnt/media/TV Shows")
TVLOG      = Path("/mnt/scratch/tvmatch/tvmatch.log")
MATCHLOG   = Path("/mnt/scratch/tvmatch/matcher.log")
MATCHLAST  = Path("/mnt/scratch/tvmatch/matcher-last.log")
HLS_ROOT   = Path(E("HLS_ROOT", "/tmp/pipeline-hls"))
STATIC     = Path(__file__).parent / "static"

STAGES = [
    ("rip",        "Ripping (ARM raw)",           RAW),
    ("unident",    "ARM unidentified",            UNIDENT),
    ("movies",     "Movies waiting for Tdarr",    DONE_MOV),
    ("tvinbox",    "TV waiting for organiser",    DONE_TV),
    ("work",       "Organiser matching now",      WORK),
    ("unmatched",  "Unmatched (needs you)",       UNMATCHED),
    ("ready",      "TV waiting for Tdarr",        READY),
]
VIDEO_EXT = (".mkv", ".mp4", ".m4v", ".avi", ".ts")


# ------------------------------------------------------------------ small helpers
def now():
    return time.time()


APP_LOG = []   # last lines this app printed, for the Logs page (no shell needed to debug remotely)


def jlog(*a):
    line = " ".join([time.strftime("%Y-%m-%d %H:%M:%S"), *map(str, a)])
    print(line, flush=True)
    if '"GET /' not in line and '"POST /' not in line:
        APP_LOG.append(line)
        del APP_LOG[:-600]


def safe_under(path, *roots):
    """Resolve a user-supplied path and make sure it stays inside an allowed root."""
    p = Path(path).resolve()
    for r in roots:
        try:
            p.relative_to(r.resolve())
            return p
        except ValueError:
            pass
    raise PermissionError(f"path not allowed: {path}")


def chown_tree(p):
    try:
        for root, dirs, files in os.walk(p):
            os.chown(root, OWNER_UID, OWNER_GID)
            for f in files:
                os.chown(os.path.join(root, f), OWNER_UID, OWNER_GID)
    except Exception:
        pass


def tail(path, n=200):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 256 * 1024))
            return f.read().decode("utf-8", "replace").splitlines()[-n:]
    except FileNotFoundError:
        return []


def list_videos(root):
    out = []
    if not root.exists():
        return out
    for p in sorted(root.rglob("*")):
        if p.is_file() and p.suffix.lower() in VIDEO_EXT:
            try:
                st = p.stat()
            except FileNotFoundError:
                continue
            out.append({"path": str(p), "rel": str(p.relative_to(root)), "size": st.st_size, "mtime": st.st_mtime})
    return out


def flat_cfg(obj, prefix=""):
    out = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, (dict, list)):
                out.update(flat_cfg(v, key))
            else:
                out[key.lower()] = v
    return out


def matcher_secrets():
    """Pull TMDb / OpenSubtitles credentials out of the episode matcher's config."""
    try:
        cfg = flat_cfg(json.loads(MATCHER_CFG.read_text()))
    except Exception:
        cfg = {}

    def pick(*need, avoid=()):
        for k, v in cfg.items():
            if all(n in k for n in need) and not any(a in k for a in avoid) and isinstance(v, str) and v:
                return v
        return ""
    exact = lambda *ks: next((cfg[k] for k in ks if isinstance(cfg.get(k), str) and cfg[k]), "")
    return {
        "tmdb": exact("tmdb_api_key") or pick("tmdb"),
        # exact names first: "open_subtitles_user_agent" also contains "open" and "user"
        "os_key": exact("open_subtitles_api_key") or pick("open", "key") or pick("subtitle", "api") or pick("api_key", avoid=("tmdb",)),
        "os_user": exact("open_subtitles_username") or pick("open", "username") or pick("username"),
        "os_pass": exact("open_subtitles_password") or pick("open", "pass") or pick("password"),
        "os_agent": exact("open_subtitles_user_agent"),
    }


def http_json(url, method="GET", data=None, headers=None, timeout=20):
    body = json.dumps(data).encode() if data is not None else None
    h = {"Accept": "application/json", "User-Agent": "RipperPipeline v1"}
    if body is not None:
        h["Content-Type"] = "application/json"
    h.update(headers or {})
    req = urllib.request.Request(url, data=body, method=method, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        return json.loads(raw) if raw else None


# ------------------------------------------------------------------ processes (host PID namespace)
def exe_name(cmd):
    """Program name, looking past a python/sh interpreter."""
    e = os.path.basename(cmd[0]) if cmd else ""
    if (e.startswith("python") or e in ("sh", "bash")) and len(cmd) > 1:
        e = os.path.basename(cmd[1])
    return e


def processes():
    procs = []
    for d in glob.glob("/proc/[0-9]*"):
        try:
            cmd = Path(d, "cmdline").read_bytes().split(b"\0")
            cmd = [c.decode("utf-8", "replace") for c in cmd if c]
            if not cmd:
                continue
            procs.append({"pid": int(os.path.basename(d)), "cmd": cmd})
        except Exception:
            continue
    return procs


def proc_drive(cmd):
    """Which drive a makemkvcon / ARM ripper process is working on ('sr1'), from its command line."""
    for i, c in enumerate(cmd):
        if c.startswith("dev:"):
            return dev_name(c)
        if c == "-d" and i + 1 < len(cmd):
            return dev_name(cmd[i + 1])
    return ""


def proc_job(cmd):
    """ARM job id from makemkvcon's --progress=/home/arm/logs/progress/<job>.log (None if not there)."""
    for c in cmd:
        if c.startswith("--progress="):
            m = re.search(r"/(\d+)\.\w+$", c)
            return int(m.group(1)) if m else None
    return None


def running_now():
    rip = match = enc = None
    rips, armdrives = [], []
    armjob = False
    for p in processes():
        joined = " ".join(p["cmd"])
        exe = os.path.basename(p["cmd"][0])
        if exe.startswith("python") and len(p["cmd"]) > 1:
            exe = os.path.basename(p["cmd"][1])
        if "makemkvcon" in exe:
            if "pipeline-precheck" in joined or " info " in f" {joined} ":
                continue
            dest = next((c for c in p["cmd"] if c.startswith("/home/arm/media/raw/")), "")
            one = {"pid": p["pid"], "target": os.path.basename(dest) or "disc", "mode": "all titles" if " all " in f" {joined} " else "single title",
                   "drive": proc_drive(p["cmd"]), "job_id": proc_job(p["cmd"])}
            rips.append(one)
            rip = rip or one
        elif "arm/ripper/main.py" in joined:
            armjob = True
            armdrives.append(proc_drive(p["cmd"]))
        elif "mkv-match" in joined and "match" in p["cmd"]:
            i = p["cmd"].index("match")
            folder = p["cmd"][i + 1] if i + 1 < len(p["cmd"]) else ""
            match = {"pid": p["pid"], "folder": folder, "dry_run": "--dry-run" in p["cmd"]}
        elif exe == "HandBrakeCLI":
            src = ""
            if "-i" in p["cmd"]:
                i = p["cmd"].index("-i")
                src = p["cmd"][i + 1] if i + 1 < len(p["cmd"]) else ""
            preset = ""
            if "-Z" in p["cmd"]:
                i = p["cmd"].index("-Z")
                preset = p["cmd"][i + 1] if i + 1 < len(p["cmd"]) else ""
            enc = {"pid": p["pid"], "file": src, "preset": preset, "elapsed": proc_elapsed(p["pid"])}
    return {"rip": rip, "rips": rips, "armjob": armjob or bool(rip), "armdrives": [d for d in armdrives if d],
            "matcher": match, "encode": enc}


def proc_elapsed(pid):
    """Seconds since a host process started (from /proc)."""
    try:
        start_ticks = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
        uptime = float(Path("/proc/uptime").read_text().split()[0])
        return int(uptime - start_ticks / os.sysconf("SC_CLK_TCK"))
    except Exception:
        return None


def drives():
    """Optical drives this container can see: DRIVES="/dev/sr0,/dev/sr1" if set, else every /dev/srN mapped in."""
    devs = [d.strip() for d in E("DRIVES", "").split(",") if d.strip()]
    return devs or sorted(glob.glob("/dev/sr[0-9]*"), key=lambda d: int(re.sub(r"\D", "", d) or 0)) or [DRIVE]


def dev_name(dev):
    """'/dev/sr1', 'sr1' -> 'sr1' ('' when unknown)."""
    m = re.search(r"(sr\d+)", str(dev or ""))
    return m.group(1) if m else ""


# ------------------------------------------------------------------ why rips fail + how each drive is holding up
_FAIL_RULES = [   # (tag, what it means for you, pattern) - first match wins
    ("Already ripped", "ARM found this title ripped before and duplicates are off", r"Duplicate rips are disabled"),
    ("Can't decrypt", "the disc couldn't be unlocked – a 4K disc needs a LibreDrive-flashed drive",
     r"(?:AACS|BD\+|bus encryption|VUK|processing key|volume key)[^\n]{0,80}(?:fail|not found|unable|missing|invalid|error)"),
    ("Disc read error", "a spot on the disc couldn't be read – clean it, or try it in another drive", r"MEDIUM ERROR"),
    ("Drive stopped responding", "the drive dropped out mid-read – heat, its cable/adapter, or the drive wearing out",
     r"HARDWARE ERROR|TIMEOUT ON LOGICAL UNIT|Remote I/O error"),
    ("No disc / not ready", "ARM found the drive empty or still spinning up", r"No disc in drive|appears to be empty|Nothing to rip"),
    ("Disk full", "the Ripper ran out of space while ripping", r"No space left|not enough (?:free )?space"),
    ("MakeMKV failed", "MakeMKV gave up – the ARM log has the details", r"Call to MakeMKV failed|titles saved, \d+ failed|Error while running MakeMKV"),
]


def diagnose_log(logfile):
    """Read one ARM job log: why it failed (if it did) and how many read errors the drive hit along the way."""
    f = ARM_LOGS / str(logfile or "")
    out = {"tag": None, "hint": None, "medium": 0, "hardware": 0, "io": 0, "log": f.is_file()}
    if not logfile or not f.is_file():
        return out
    try:
        text = f.read_text(errors="replace")[-4_000_000:]
    except OSError:
        return out
    out["medium"] = len(re.findall(r"MEDIUM ERROR", text))
    out["hardware"] = len(re.findall(r"HARDWARE ERROR|TIMEOUT ON LOGICAL UNIT", text))
    out["io"] = len(re.findall(r"Remote I/O error|Input/output error", text))
    for tag, hint, pat in _FAIL_RULES:
        if re.search(pat, text, re.I):
            out["tag"], out["hint"] = tag, hint
            break
    if out["tag"] == "Disc read error" and out["hardware"] + out["io"]:
        out["hint"] += " (the drive also stopped responding while retrying)"
    if not out["tag"]:
        crit = [l for l in text.splitlines() if "CRITICAL" in l or "ERROR:" in l]
        if crit:
            out["tag"], out["hint"] = "Other", re.sub(r"^.*?(CRITICAL|ERROR):\s*", "", crit[-1])[:160]
    return out


def _jobhealth_db():
    con = hist_db()
    con.execute("""CREATE TABLE IF NOT EXISTS jobhealth(job_id INTEGER PRIMARY KEY, drive TEXT, model TEXT, status TEXT,
                   tag TEXT, hint TEXT, medium INTEGER, hardware INTEGER, io INTEGER, ts REAL)""")
    return con


def jobhealth_note(j):
    """Record a finished job's diagnosis (once). Returns it."""
    d = diagnose_log(j.get("logfile"))
    dn = j.get("drive") or dev_name(j.get("devpath"))
    model = next((x["model"] for x in drive_info() if x["name"] == dn), "")
    st = (j.get("status") or "").lower()
    if st == "success" and d["tag"] not in ("Already ripped",):
        d["tag"], d["hint"] = None, None                       # a finished rip keeps its error counts, no fail tag
    if d["tag"] == "MakeMKV failed":
        _mkv["t"] = 0                   # look at MakeMKV itself on the next pass (expired? can't see the drive?)
        _stale["t"] = 0
    con = _jobhealth_db()
    try:
        con.execute("INSERT OR REPLACE INTO jobhealth VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (j["job_id"], dn, model, st, d["tag"], d["hint"], d["medium"], d["hardware"], d["io"], now()))
        con.commit()
    finally:
        con.close()
    _dh_cache["t"] = 0
    return d


def jobhealth_all(ids):
    if not ids:
        return {}
    con = _jobhealth_db()
    try:
        q = f"SELECT job_id, tag, hint, medium, hardware, io FROM jobhealth WHERE job_id IN ({','.join('?' * len(ids))})"
        return {r[0]: {"tag": r[1], "hint": r[2], "medium": r[3], "hardware": r[4], "io": r[5]} for r in con.execute(q, ids)}
    finally:
        con.close()


_dh_cache = {"t": 0, "data": {}}


def drive_health():
    """Per drive (this drive model in this slot): its last 8 jobs - how many hit read errors, how many it lost.
    'watch' = errors on 2+ of them; 'failing' = it dropped out (drive stopped responding) on 2 of its last 5."""
    if now() - _dh_cache["t"] < 60:
        return _dh_cache["data"]
    out = {}
    try:
        con = _jobhealth_db()
        try:
            for d in drive_info():
                rows = con.execute("SELECT job_id, status, tag, medium, hardware, io FROM jobhealth WHERE drive=? AND model=? "
                                   "ORDER BY job_id DESC LIMIT 8", (d["name"], d["model"])).fetchall()
                if not rows:
                    continue
                with_err = [r for r in rows if (r[3] or 0) + (r[4] or 0) + (r[5] or 0) > 0]
                dropped = [r for r in rows[:5] if (r[4] or 0) + (r[5] or 0) > 0]
                lost = [r for r in rows if r[2] in ("Drive stopped responding", "Disc read error")]
                state = "failing" if len(dropped) >= 2 else "watch" if len(with_err) >= 2 else "good"
                out[d["name"]] = {"state": state, "jobs": len(rows), "with_errors": len(with_err), "lost": len(lost),
                                  "last_problem": next((r[2] for r in rows if r[2] and r[2] != "Already ripped"), None)}
        finally:
            con.close()
    except Exception as e:
        jlog("drive health failed", repr(e))
    _dh_cache.update(t=now(), data=out)
    for dn, h in out.items():
        notify_once(f"drive-failing-{dn}", f"💿 {dn} keeps dropping out mid-rip ({h['with_errors']} of its last {h['jobs']} rips hit "
                    f"read errors). Check its cable/adapter and cooling – if it carries on, the drive is wearing out.",
                    active=h["state"] == "failing")
    return out


def jobhealth_backfill():
    """Diagnose finished jobs from before this existed (while ARM still has their logs - it keeps a day or so)."""
    jobs = [j for j in arm_jobs(30).get("jobs", []) if not j.get("active")]
    have = jobhealth_all([j["job_id"] for j in jobs])
    for j in jobs:
        if j["job_id"] not in have and (ARM_LOGS / str(j.get("logfile") or "")).is_file():
            jobhealth_note(j)


_models = {}


def drive_info():
    out = []
    for d in drives():
        n = dev_name(d)
        if d not in _models:
            try:
                _models[d] = " ".join(Path(f"/sys/block/{n}/device/{k}").read_text().strip() for k in ("vendor", "model")).strip()
            except Exception:
                _models[d] = ""
        out.append({"dev": d, "name": n, "model": _models[d], "tray": tray_status(d), "speed": drive_speed(n)})
    return out


# How fast each drive is reading: the kernel counts every sector read from /dev/srN in /sys/block/srN/stat.
# One background thread samples that count every 2 s (reading it never waits on the drive, even a stuck one),
# and the speed is the change over the last ~10 s.
_io = {}                   # 'sr1' -> [(when, sectors), ...] (last ~20 s)
_io_thread = []


def _io_sampler():
    while True:
        t = time.time()
        for f in glob.glob("/sys/block/sr[0-9]*/stat"):
            n = f.split("/")[3]
            try:
                sec = int(Path(f).read_text().split()[2])
            except (OSError, ValueError, IndexError):
                continue
            h = _io.setdefault(n, [])
            h.append((t, sec))
            while h and t - h[0][0] > 20:
                h.pop(0)
        time.sleep(2)


def drive_speed(name):
    """MB/s the drive read over the last ~10 s (None until there are two samples)."""
    if not _io_thread:
        th = threading.Thread(target=_io_sampler, daemon=True, name="drive-speed")
        _io_thread.append(th)
        th.start()
    h = _io.get(name) or []
    if len(h) < 2:
        return None
    t1, s1 = h[-1]
    t0, s0 = next(((t, s) for t, s in h if t1 - t <= 10.5), h[0])
    if t1 - t0 < 1 or s1 < s0:
        return None
    return round((s1 - s0) * 512 / 1e6 / (t1 - t0), 1)


# A busy drive (spinning up, retrying a bad disc, mid-rip) can make simply OPENING /dev/srN wait 30-40 s. Pages
# asked every drive on every status poll, so every page hung behind a struggling drive. Now a background checker
# per drive asks it every few seconds and pages only read the last answer - one stuck drive can't hold up the
# other, and never holds up a page.
_tray = {}                 # dev -> (value, when)
_tray_threads = {}


def _tray_sampler(dev):
    while True:
        v = tray_status_now(dev)
        _tray[dev] = (v, now())
        time.sleep(3)


def tray_status(dev=None):
    """The drive's last known state (from the background checker): 0 no info yet, 1 no disc, 2 tray open,
    3 not ready, 4 disc ok, -1 can't be opened. Never waits on the drive."""
    dev = dev or DRIVE
    if dev not in _tray_threads:
        th = threading.Thread(target=_tray_sampler, args=(dev,), daemon=True, name=f"tray-{dev_name(dev)}")
        _tray_threads[dev] = th
        th.start()
    return _tray.get(dev, (0, 0))[0]


def tray_status_now(dev=None):
    """Ask the drive itself, waiting for its answer (only for the background checker and explicit tray actions)."""
    try:
        fd = os.open(dev or DRIVE, os.O_RDONLY | os.O_NONBLOCK)
        try:
            return fcntl.ioctl(fd, 0x5326)
        finally:
            os.close(fd)
    except Exception:
        return -1


# ------------------------------------------------------------------ ARM (read its SQLite DB)
def arm_db(write=False):
    uri = f"file:{ARM_DB}?mode={'rw' if write else 'ro'}"
    con = sqlite3.connect(uri, uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    return con


def table_cols(con, table):
    return [r[1] for r in con.execute(f"PRAGMA table_info({table})")]


def _boolish(v):
    if v is None:
        return None
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


ARM_TS = re.compile(r"^(\d\d-\d\d-\d{4} \d\d:\d\d:\d\d)")


def _arm_ts(line):
    m = ARM_TS.match(line)
    if not m:
        return None
    try:
        return time.mktime(time.strptime(m.group(1), "%m-%d-%Y %H:%M:%S"))
    except ValueError:
        return None


def arm_wait_deadline(logfile):
    """When the manual-override wait ends, in real epoch seconds.

    ARM's log clock can differ from ours (its container shows a different hour), so the offset is
    measured from the log file's own mtime against its last timestamped line."""
    f = ARM_LOGS / str(logfile or "")
    if not logfile or not f.is_file():
        return None
    lines = tail(f, 400)
    stamps = [t for t in (_arm_ts(l) for l in lines) if t]
    if not stamps:
        return None
    # ARM's clock differs from ours by a time-zone offset (multiples of 15 min), so round to that
    offset = round((f.stat().st_mtime - stamps[-1]) / 900) * 900
    for line in reversed(lines):
        m = re.search(r"Waiting (\d+) seconds for manual override", line)
        if m:
            t = _arm_ts(line)
            return t + offset + int(m.group(1)) if t else None
    return None


def rip_progress(job_id=None, drive=None):
    """Read MakeMKV's progress file (path taken from the running makemkvcon command line).
    With two drives ripping, pick the makemkvcon for this job (by its progress file) or this drive."""
    cands = []
    for p in processes():
        if "makemkvcon" in exe_name(p["cmd"]) and "pipeline-precheck" not in " ".join(p["cmd"]):
            pf = next((c.split("=", 1)[1] for c in p["cmd"] if c.startswith("--progress=")), None)
            if pf:
                cands.append((proc_job(p["cmd"]), proc_drive(p["cmd"]), pf))
    pick = None
    if job_id is not None:
        pick = next((c for c in cands if c[0] == int(job_id)), None)
    if not pick and drive:
        pick = next((c for c in cands if c[1] and c[1] == dev_name(drive)), None)
    if not pick and len(cands) == 1 and (job_id is None or cands[0][0] is None):
        pick = cands[0]
    pfile = pick[2].replace("/home/arm/logs", str(ARM_LOGS), 1) if pick else None
    if not pfile or not os.path.isfile(pfile):
        return None
    cur = tot = mx = None
    op = task = ""
    for line in tail(pfile, 300):
        if line.startswith("PRGV:"):
            try:
                cur, tot, mx = (int(x) for x in line[5:].split(","))
            except ValueError:
                pass
        elif line.startswith("PRGC:"):
            op = line.split(",", 2)[-1].strip().strip('"')
        elif line.startswith("PRGT:"):
            task = line.split(",", 2)[-1].strip().strip('"')
    if not mx:
        return {"overall": None, "current": None, "op": op, "task": task}
    return {"overall": round(100 * tot / mx, 1), "current": round(100 * cur / mx, 1), "op": op, "task": task}


def arm_jobs(limit=15):
    if not os.path.exists(ARM_DB):
        return {"error": f"ARM database not found at {ARM_DB}", "jobs": []}
    try:
        con = arm_db()
        jcols = table_cols(con, "job")
        want = [c for c in ("job_id", "title", "title_manual", "year", "video_type", "status", "stage", "start_time",
                            "stop_time", "job_length", "disctype", "label", "logfile", "errors", "poster_url",
                            "no_of_titles", "path", "devpath", "imdb_id", "ripper") if c in jcols]
        rows = [dict(r) for r in con.execute(f"SELECT {','.join(want)} FROM job ORDER BY job_id DESC LIMIT ?", (limit,))]
        ccols = {c.upper(): c for c in table_cols(con, "config")}
        cfg_want = [k for k in ("MAINFEATURE", "RIPMETHOD", "MINLENGTH", "MAXLENGTH", "MANUAL_WAIT", "MANUAL_WAIT_TIME") if k in ccols]
        for r in rows:
            if cfg_want:
                c = con.execute(f"SELECT {','.join(ccols[k] for k in cfg_want)} FROM config WHERE job_id=?", (r["job_id"],)).fetchone()
                cfg = dict(zip(cfg_want, c)) if c else {}
            else:
                cfg = {}
            r["mainfeature"] = _boolish(cfg.get("MAINFEATURE"))
            r["ripmethod"] = cfg.get("RIPMETHOD")
            r["minlength"] = cfg.get("MINLENGTH")
            r["maxlength"] = cfg.get("MAXLENGTH")
            r["wait_time"] = cfg.get("MANUAL_WAIT_TIME")
        con.close()
        for r in rows:
            st = (r.get("status") or "").lower()
            r["active"] = st not in ("success", "fail", "failed", "")
            if r["active"] and "wait" in st:
                r["wait_until"] = arm_wait_deadline(r.get("logfile"))
            if r["active"] and "wait" not in st:
                r["progress"] = rip_progress(r["job_id"], r.get("devpath"))
            r["drive"] = dev_name(r.get("devpath"))
        try:
            jh = jobhealth_all([r["job_id"] for r in rows if not r["active"]])
            for r in rows:
                if r["job_id"] in jh:
                    r["diag"] = jh[r["job_id"]]
        except Exception:
            pass
        return {"jobs": rows}
    except Exception as e:
        return {"error": f"ARM DB read failed: {e}", "jobs": []}


def arm_set_mainfeature(job_id, value):
    con = arm_db(write=True)
    try:
        ccols = table_cols(con, "config")
        mf = next((c for c in ccols if c.upper() == "MAINFEATURE"), None)
        if not mf:
            raise RuntimeError("config table has no MAINFEATURE column")
        cur = con.execute(f"UPDATE config SET {mf}=? WHERE job_id=?", (1 if value else 0, int(job_id)))
        con.commit()
        if cur.rowcount == 0:
            raise RuntimeError(f"no config row for job {job_id}")
        st = con.execute("SELECT status FROM job WHERE job_id=?", (int(job_id),)).fetchone()
        return {"ok": True, "status": st[0] if st else None}
    finally:
        con.close()


def arm_set_title(job_id, title, year, video_type):
    title = str(title).strip()
    if not title:
        raise ValueError("title can't be empty")
    if video_type not in ("movie", "series"):
        raise ValueError("type must be movie or series")
    con = arm_db(write=True)
    try:
        cols = table_cols(con, "job")
        cur = con.execute("SELECT status FROM job WHERE job_id=?", (int(job_id),)).fetchone()
        waiting = bool(cur) and "wait" in str(cur[0] or "").lower()
        sets = {"title": title, "title_manual": title, "year": str(year or "").strip(),
                "year_manual": str(year or "").strip(), "video_type": video_type,
                "video_type_manual": video_type, "hasnicetitle": 1}
        if waiting:
            # ARM ends its countdown the moment it sees title_manual, so during the wait we only
            # change the fields it reloads every 5 s - the countdown keeps running (use Start rip now).
            sets.pop("title_manual")
        sets = {k: v for k, v in sets.items() if k in cols}
        con.execute(f"UPDATE job SET {', '.join(k + '=?' for k in sets)} WHERE job_id=?", (*sets.values(), int(job_id)))
        con.commit()
        st = con.execute("SELECT status FROM job WHERE job_id=?", (int(job_id),)).fetchone()
        return {"ok": True, "status": st[0] if st else None}
    finally:
        con.close()


def arm_start_now(job_id):
    """End ARM's manual-wait countdown early. ARM re-reads the job every 5 s while waiting and
    stops waiting as soon as it sees a manual title, so we confirm the title it already has."""
    con = arm_db(write=True)
    try:
        cols = table_cols(con, "job")
        row = con.execute("SELECT title, title_manual, status FROM job WHERE job_id=?", (int(job_id),)).fetchone()
        if not row:
            raise ValueError("job not found")
        title, manual, status = row
        if "wait" not in str(status or "").lower():
            raise RuntimeError("This job isn't waiting any more – ARM has already started.")
        stop_precheck("you pressed Start now")
        sets = {"title_manual": manual or title or "Unknown"}
        if "hasnicetitle" in cols:
            sets["hasnicetitle"] = 1
        con.execute(f"UPDATE job SET {', '.join(k + '=?' for k in sets)} WHERE job_id=?", (*sets.values(), int(job_id)))
        con.commit()
    finally:
        con.close()
    tidy_note(f"ARM job #{job_id}: countdown skipped – ripping starts within ~5 s")
    return {"ok": True}


def eject_drive(dev=None):
    try:
        fd = os.open(dev or DRIVE, os.O_RDONLY | os.O_NONBLOCK)
        try:
            fcntl.ioctl(fd, 0x5309)  # CDROMEJECT
        finally:
            os.close(fd)
        return True
    except Exception:
        return False


def drive_tray(name, action):
    """⏏ Open or close a drive's tray from the app. Never opens a drive that's mid-rip; a slim drive can't close its
    own tray (you push it in), which is reported rather than pretended."""
    dev = next((d for d in drives() if dev_name(d) == name), None)
    if not dev:
        raise ValueError(f"no drive called {name}")
    run = running_now()
    busy = set(run.get("armdrives") or []) | {r.get("drive") for r in run.get("rips") or []}
    if action == "open":
        if name in busy:
            raise RuntimeError(f"{name} is ripping – abandon that job first (opening the tray mid-rip ruins the rip)")
        ok = False
        try:
            fd = os.open(dev, os.O_RDONLY | os.O_NONBLOCK)
            try:
                try:
                    fcntl.ioctl(fd, 0x5329, 0)       # CDROM_LOCKDOOR off: MakeMKV can leave the door locked
                except OSError:
                    pass
                fcntl.ioctl(fd, 0x5309)              # CDROMEJECT
                ok = True
            finally:
                os.close(fd)
        except OSError:
            pass
        if not ok:
            arm_exec(f"eject /dev/{name}", timeout=20)
        time.sleep(2)
        return {"ok": True, "tray": tray_status_now(dev)}
    if action == "close":
        ok = False
        try:
            fd = os.open(dev, os.O_RDONLY | os.O_NONBLOCK)
            try:
                fcntl.ioctl(fd, 0x5319)              # CDROMCLOSETRAY
                ok = True
            finally:
                os.close(fd)
        except OSError:
            pass
        if not ok:
            try:
                arm_exec(f"eject -t /dev/{name}", timeout=20)
            except Exception:
                pass
        time.sleep(4)
        ts = tray_status_now(dev)
        if ts == 2:
            return {"ok": False, "tray": ts, "msg": f"{name}'s tray didn't move – slim drives can't close themselves; push it in by hand"}
        return {"ok": True, "tray": ts}
    raise ValueError("action must be open or close")


_info_seen = {}


def stuck_info_watch():
    """A job stuck in ARM's 'info' step (MakeMKV reading the disc's title list) for 8+ minutes never recovers on its
    own: MakeMKV can't open the disc and keeps the drive. Stop it, eject the disc and say so - instead of the drive
    sitting blocked until you notice."""
    seen_now = set()
    for j in arm_jobs(6).get("jobs", []):
        if not j.get("active") or (j.get("status") or "").lower() != "info":
            continue
        jid = j["job_id"]
        seen_now.add(jid)
        first = _info_seen.setdefault(jid, now())
        if now() - first < 480:
            continue
        _info_seen.pop(jid, None)
        title = j.get("title") or j.get("label") or f"job #{jid}"
        try:
            arm_abandon(jid)
        except Exception as e:
            jlog("stuck info: couldn't stop", jid, repr(e))
            continue
        why = ("Can't open disc – MakeMKV couldn't read this disc's title list in 8 minutes (stopped and ejected). "
               "Clean it, or try it in the other drive")
        record("rip_failed", title, why)
        try:
            con = _jobhealth_db()
            con.execute("INSERT OR REPLACE INTO jobhealth VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (jid, j.get("drive"), next((x["model"] for x in drive_info() if x["name"] == j.get("drive")), ""),
                         "fail", "Can't open disc", why.split(" – ", 1)[1], 0, 0, 0, now()))
            con.commit()
            con.close()
        except Exception:
            pass
        notify("error", f"💿 {title} ({j.get('drive')}): MakeMKV couldn't open the disc – stopped the stuck job and "
                        f"ejected it. Clean it or try the other drive.")
    for k in [k for k in _info_seen if k not in seen_now]:
        _info_seen.pop(k, None)


def arm_abandon(job_id):
    """Stop the rip for a job, mark it failed in ARM's database and eject the disc.

    Processes are stopped from inside the ARM container: Docker's security profile won't let
    this container signal another container's processes directly."""
    if not os.path.exists("/var/run/docker.sock"):
        raise RuntimeError("the Docker socket isn't mounted, so the rip can't be stopped from here")
    con = arm_db(write=True)
    try:
        cols = table_cols(con, "job")
        row = con.execute("SELECT * FROM job WHERE job_id=?", (int(job_id),)).fetchone()
        if not row:
            raise RuntimeError(f"job {job_id} not found")
        row = dict(row)
        dn = dev_name(row.get("devpath"))
        jid = int(job_id)

        def mine(p):
            """Only this job's rip: its makemkvcon (by progress file or drive) and ARM's ripper for its drive."""
            j = " ".join(p["cmd"])
            if "pipeline-precheck" in j:
                return False
            if "makemkvcon" in os.path.basename(p["cmd"][0]):
                return proc_job(p["cmd"]) == jid or (dn and proc_drive(p["cmd"]) == dn) or not dn
            if "arm/ripper/main.py" in j:
                return (dn and proc_drive(p["cmd"]) == dn) or not dn
            return False

        other_drives = {d for d in running_now()["armdrives"] if d != dn}
        if not dn and other_drives:
            raise RuntimeError("ARM didn't record which drive this job is on, and another drive is ripping – "
                               "use Abandon on ARM's own page so the other rip isn't stopped too")
        before = sum(1 for p in processes() if mine(p))
        if dn:
            mk = f"'[m]akemkvcon.*(progress/{jid}\\.|dev:/dev/{dn}( |$))'"
            rp = f"'[r]ipper/main\\.py.*(/dev/)?{dn}( |$)'"
        else:
            mk, rp = "'[m]akemkvcon'", "'[r]ipper/main.py'"
        # children of this drive's ripper first: its MakeMKV 'info' step names the drive by number (disc:0), not
        # by path, so the patterns below miss it - and a stuck one keeps the drive to itself
        kids = f"for pp in $(pgrep -f {rp}); do pkill -TERM -P $pp; done; " if dn else ""
        arm_exec(f"{kids}pkill -TERM -f {mk}; pkill -TERM -f {rp}; sleep 3; pkill -KILL -f {mk}; pkill -KILL -f {rp}; true")
        time.sleep(1)
        left = sum(1 for p in processes() if mine(p))
        targets = range(max(0, before - left))
        sets = {"status": "fail", "errors": "Abandoned from the pipeline app",
                "stop_time": time.strftime("%Y-%m-%d %H:%M:%S")}
        sets = {k: v for k, v in sets.items() if k in cols}
        con.execute(f"UPDATE job SET {', '.join(k + '=?' for k in sets)} WHERE job_id=?", (*sets.values(), int(job_id)))
        # release the drive like ARM's own abandon does, or ARM refuses the next disc
        dcols = table_cols(con, "system_drives")
        released = 0
        if "job_id_current" in dcols:
            extra = ", job_id_previous=job_id_current" if "job_id_previous" in dcols else ""
            released = con.execute(f"UPDATE system_drives SET job_id_current=NULL{extra} WHERE job_id_current=?",
                                   (int(job_id),)).rowcount
        con.commit()
    finally:
        con.close()
    dev = f"/dev/{dn}" if dn else DRIVE
    ejected = eject_drive(dev) if os.path.exists(dev) else False
    if not ejected:
        try:
            ejected = arm_exec(f"eject {dev}", timeout=15) == 0
        except Exception:
            pass
    if left:
        return {"ok": False, "msg": f"Marked job #{job_id} as failed, but {left} rip process(es) are still running. "
                                    "Use Abandon on ARM's own page."}
    return {"ok": True, "msg": f"Job #{job_id} abandoned ({len(targets)} process(es) stopped)"
                               + ("; drive released" if released else "") + ("; disc ejected." if ejected else ".")
                               + " Any partial rip stays in the raw folder."}


# ------------------------------------------------------------------ Docker (restart ARM)
class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost")
        self.unix_path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(120)
        self.sock.connect(self.unix_path)


def docker(method, path, payload=None):
    c = UnixHTTPConnection("/var/run/docker.sock")
    if payload is None:
        c.request(method, path)
    else:
        c.request(method, path, body=json.dumps(payload), headers={"Content-Type": "application/json"})
    r = c.getresponse()
    body = r.read()
    c.close()
    return r.status, body


def arm_exec(shell_cmd, timeout=30, user="root"):
    """Run a command inside the ARM container (allowed to signal its own processes).
    MakeMKV must run as ARM's own 'arm' user: that's whose settings hold the MakeMKV key."""
    st, body = docker("POST", f"/containers/{ARM_CONTAINER}/exec",
                      {"Cmd": ["sh", "-c", shell_cmd], "User": user, "AttachStdout": False, "AttachStderr": False})
    if st != 201:
        raise RuntimeError(f"docker exec create failed ({st}): {body[:200].decode('utf-8', 'replace')}")
    eid = json.loads(body)["Id"]
    st, body = docker("POST", f"/exec/{eid}/start", {"Detach": True})
    if st not in (200, 204):
        raise RuntimeError(f"docker exec start failed ({st})")
    end = now() + timeout
    while now() < end:
        st, body = docker("GET", f"/exec/{eid}/json")
        info = json.loads(body)
        if not info.get("Running"):
            return info.get("ExitCode")
        time.sleep(0.5)
    return None


_mkv = {"t": 0, "locked": None, "version": None, "update": None, "checked": 0}
MKV_FIX = ("Fix: rebuild the ARM image with a newer MakeMKV – set ARG MKV= to the new version in ~/arm/makemkv-image/Dockerfile, "
           "run  docker build -t arm-makemkv:<version> .  there, put that tag in ~/arm/docker-compose.yml and run  docker compose up -d  "
           "(or a new beta key / a purchased key).")


def check_makemkv(force=False):
    """Every 30 min (and straight after a 'MakeMKV failed' rip): is MakeMKV inside ARM refusing to run ('This application
    version is too old' / expired key)? Also notes its version, and when MakeMKV says a newer one is out - a heads-up
    before the old one expires. Asking for the drive list is safe while a rip is running."""
    if not force and now() - _mkv["t"] < 1800:
        return
    _mkv["t"] = now()
    out = ARM_LOGS / ".mkvcheck.txt"
    try:
        arm_exec("timeout 80 makemkvcon -r --cache=1 info disc:9999 > /home/arm/logs/.mkvcheck.txt 2>&1", timeout=90, user="arm")
        text = out.read_text(errors="replace") if out.exists() else ""
    except Exception as e:
        jlog("makemkv check failed", repr(e))
        return
    finally:
        try:
            out.unlink()
        except OSError:
            pass
    msgs = [m.group(1) for m in re.finditer(r'^MSG:\d+,\d+,\d+,"([^"]*)"', text, re.M)]
    if not msgs:
        return                                    # MakeMKV didn't run at all - nothing to conclude
    low = " ".join(msgs).lower()
    v = re.search(r"MakeMKV v([\d.]+)", text)
    _mkv.update(version=v.group(1) if v else None, checked=now(),
                locked=bool(re.search(r"too old|has expired|evaluation period|registration key to continue", low)))
    upd = next((m for m in msgs if re.search(r"new(er)? version|update is available", m, re.I)), None)
    _mkv["update"] = upd
    notify_once("makemkv_locked", f"❌ MakeMKV {_mkv['version'] or ''} inside ARM has expired (\"version too old\") – "
                f"every disc will fail to open until it's updated.\n{MKV_FIX}", _mkv["locked"], True)
    notify_once(f"makemkv_update:{upd}", f"ℹ️ MakeMKV says a newer version is out (you have {_mkv['version']}). "
                f"Old versions stop working a while after a new one comes out, so update when you can.\n{MKV_FIX}",
                bool(upd) and not _mkv["locked"], True)


# ------------------------------------------------------------------ ARM can't see a replugged USB drive
# A container gets its /dev entries when it starts. When a USB drive is reset or unplugged, Linux gives it new device
# entries (the /dev/sgN MakeMKV uses gets a new number), and ARM keeps the dead old ones: MakeMKV then doesn't list that
# drive and every rip in it fails. Spot that, and restart ARM once nothing is ripping or counting down.
_stale = {"since": 0, "last_restart": 0, "told": False}


def arm_devices_stale():
    """Optical drives whose /dev entry inside ARM no longer matches the real device (missing or wrong number)."""
    out = ARM_LOGS / ".devcheck.txt"
    cmd = ("for d in /sys/block/sr* /sys/class/scsi_generic/sg*; do [ -e \"$d\" ] || continue; n=$(basename $d); "
           "case $n in sg*) [ \"$(cat $d/device/type 2>/dev/null)\" = 5 ] || continue;; esac; "
           "echo \"$n|$(cat $d/dev 2>/dev/null)|$(stat -c '%t:%T' /dev/$n 2>/dev/null)\"; done > /home/arm/logs/.devcheck.txt")
    try:
        arm_exec(cmd, timeout=15)
        lines = out.read_text().split() if out.exists() else []
    except Exception:
        return None
    finally:
        try:
            out.unlink()
        except OSError:
            pass
    bad = []
    for ln in lines:
        name, want, have = (ln.split("|") + ["", "", ""])[:3]
        if not want:
            continue
        try:
            wa, wb = (int(x) for x in want.split(":"))
            ha, hb = (int(x, 16) for x in have.split(":")) if have else (-1, -1)
        except ValueError:
            continue
        if (wa, wb) != (ha, hb):
            bad.append(name)
    return bad


def arm_device_watch():
    """Every couple of minutes. Restarts ARM (at most every 15 min) when a drive's entry went stale and ARM is idle."""
    if now() - _stale.get("t", 0) < 120:
        return
    _stale["t"] = now()
    bad = arm_devices_stale()
    if bad is None:
        return
    if not bad:
        _stale.update(since=0, told=False)
        return
    _stale["since"] = _stale["since"] or now()
    busy = [j for j in arm_jobs(8).get("jobs", []) if j.get("active")]
    if busy or running_now().get("rip"):
        if not _stale["told"] and now() - _stale["since"] > 600:
            _stale["told"] = True
            notify("info", f"💿 ARM can't see a drive that was reset or replugged ({', '.join(bad)}). It'll restart ARM by itself "
                           f"once the current rip finishes.")
        return
    if now() - _stale["last_restart"] < 900:
        return
    _stale["last_restart"] = now()
    r = arm_safe_restart()
    tidy_note(f"A drive was reset/replugged ({', '.join(bad)}) and ARM still had its old device entry – "
              + ("restarted ARM so it can use the drive again" if r.get("ok") else f"couldn't restart ARM: {r.get('msg')}"))
    if r.get("ok"):
        notify("info", "💿 A drive was reset or replugged, so ARM was restarted to see it again. Put the disc back in if it was ejected.")
        _stale.update(since=0, told=False)


PRECHECK = {}   # job_id -> {"state", "titles", "arm_pick", "best", "runtime", ...}


def _parse_makemkv_info(text):
    t = {}
    for m in re.finditer(r'^TINFO:(\d+),(\d+),\d+,"(.*)"$', text, re.M):
        tid, code, val = int(m.group(1)), int(m.group(2)), m.group(3)
        d = t.setdefault(tid, {"id": tid})
        if code == 9:
            d["dur"] = _hms(val)
        elif code == 8:
            d["chapters"] = int(val) if val.isdigit() else 0
        elif code == 11:
            d["size"] = int(val) if val.isdigit() else 0
        elif code == 16:
            d["playlist"] = val
    for m in re.finditer(r'^SINFO:(\d+),\d+,19,\d+,"(\d+)x(\d+)"$', text, re.M):   # 19 = video size
        d = t.get(int(m.group(1)))
        if d is not None and "w" not in d:
            d["w"], d["h"] = int(m.group(2)), int(m.group(3))
    return [v for v in t.values() if v.get("dur")]


def stop_precheck(why=""):
    """Make sure our title check isn't holding the drive when ARM starts ripping."""
    busy = [k for k, v in PRECHECK.items() if isinstance(v, dict) and v.get("state") == "reading"]
    try:
        arm_exec("pkill -KILL -f '^pipeline-precheck' || true", timeout=15, user="root")
    except Exception:
        pass
    for k in busy:
        PRECHECK[k] = {"state": "error", "error": "stopped so ARM can start ripping"}
    if busy:
        jlog("title check stopped –", why)


def precheck_disc(j):
    """During ARM's countdown, list the disc's titles and compare ARM's main-feature pick with TMDb's runtime."""
    jid = j["job_id"]
    if j.get("video_type") == "series" or j.get("extras") or not j.get("mainfeature"):
        return
    prev = PRECHECK.get(jid)
    key = (letters(j.get("title") or ""), str(j.get("year") or "")[:4])
    if prev and prev.get("key") == key:
        if prev.get("state") == "done" and prev.get("titles") and jid not in _bare_done:
            try:                          # the label arrived late (slow drive): look again now
                tv_from_bare_label(j, prev["titles"], prev)
            except Exception as e:
                jlog("bare-label TV check failed", e)
        return
    if prev and prev.get("state") == "done" and prev.get("titles"):   # title edited: re-judge without re-reading the disc
        tm = tmdb_movie_info(j.get("title") or "", j.get("year") or "")
        PRECHECK[jid] = judge_titles(prev["titles"], prev.get("arm_pick"), tm.get("runtime"), key)
        return
    if not j.get("wait_until") or j["wait_until"] - now() < 200:   # not enough time left to read the disc safely
        return
    PRECHECK[jid] = {"state": "reading", "key": key}

    def work():
        out = ARM_LOGS / f".titles-{jid}.txt"
        try:
            # `timeout` runs inside the container: stopping the docker exec alone would leave MakeMKV running and
            # holding the drive, and ARM's own rip then fails with "Failed to open disc"
            # renamed to "pipeline-precheck" so it can be stopped without touching ARM's own MakeMKV runs
            dev = "/dev/" + (dev_name(j.get("devpath")) or dev_name(DRIVE) or "sr0")
            arm_exec(f"timeout -s KILL 110 bash -c 'exec -a pipeline-precheck makemkvcon -r --minlength=120 info dev:{dev}'"
                     f" > /home/arm/logs/.titles-{jid}.txt 2>&1", timeout=130, user="arm")
            text = out.read_text(errors="replace") if out.exists() else ""
        except Exception as e:
            PRECHECK[jid] = {"state": "error", "error": str(e)}
            return
        if "MSG:5021" in text:
            PRECHECK[jid] = {"state": "error", "error": "MakeMKV has expired"}
            return
        titles = _parse_makemkv_info(text)
        cfg_min, cfg_max = int(j.get("minlength") or 360), int(j.get("maxlength") or 99999)
        cand = [t for t in titles if cfg_min <= t["dur"] <= cfg_max]
        arm_pick = sorted(cand, key=lambda t: (-t.get("chapters", 0), -t.get("size", 0), t["id"]))[0] if cand else None
        tm = tmdb_movie_info(j.get("title") or "", j.get("year") or "")
        res = judge_titles(sorted(titles, key=lambda t: -t["dur"])[:12], arm_pick, tm.get("runtime"), key)
        shape = tv_shape(titles)
        res["tv_shape"] = shape
        PRECHECK[jid] = res
        rt, best, wrong = res["runtime"], res["best"], res["wrong"]
        try:
            if tv_from_bare_label(j, titles, res):
                return
        except Exception as e:
            jlog("bare-label TV check failed", e)
        if shape and not res["pick_ok"]:
            notify("error", f"📺 {j.get('title')}: this disc holds {shape[0]} titles of about {shape[1]} min – it looks like a TV disc, "
                            f"not the movie ARM picked (label '{j.get('label')}').\n"
                            f"Open the app before the countdown ends and set the show + 'season N' as the title, type TV.")
        elif wrong:
            notify("error", f"⚠️ {j.get('title')}: ARM is about to rip title {arm_pick['id']} ({hms(arm_pick['dur'])}) as the movie, "
                            f"but TMDb says it runs {rt} min – title {best['id']} ({hms(best['dur'])}) fits.\n"
                            f"Open the app and press 🎞 Extras mode before the countdown ends, then pick the right one.")
        try:
            out.unlink()
        except OSError:
            pass
    threading.Thread(target=work, daemon=True).start()


def judge_titles(titles, arm_pick, rt, key):
    fits = [t for t in titles if runtime_match(t["dur"], rt) and not looks_like_gallery({"duration": t["dur"], "size": t.get("size", 0)})]
    best = max(fits, key=lambda t: t.get("size", 0)) if fits else None
    pick_ok = bool(arm_pick and runtime_match(arm_pick["dur"], rt))
    wrong = bool(arm_pick and best and arm_pick["id"] != best["id"] and not pick_ok)
    return {"state": "done", "key": key, "titles": titles, "arm_pick": arm_pick, "best": best, "runtime": rt,
            "wrong": wrong, "pick_ok": pick_ok}


def hms(sec):
    sec = int(sec or 0)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def arm_safe_restart():
    run = running_now()
    trays = [d["tray"] for d in drive_info()]
    # closing the tray makes ARM run a few-second "is there a disc?" check - don't count that as a rip
    if run["rip"] or (run["armjob"] and any(t not in (1, 2) for t in trays)):
        return {"ok": False, "msg": "An ARM job is still running (rip in progress). Try again when it's finished."}
    # an open tray is fine now: ARM's own Telegram messages are off, so its "tray open" complaint goes nowhere
    if not os.path.exists("/var/run/docker.sock"):
        return {"ok": False, "msg": "The Docker socket isn't mounted into this container, so it can't restart ARM."}
    st, body = docker("POST", f"/containers/{ARM_CONTAINER}/restart?t=20")
    if st in (204, 200):
        return {"ok": True, "msg": "ARM restarted."}
    return {"ok": False, "msg": f"Docker said {st}: {body[:200].decode('utf-8', 'replace')}"}


# ------------------------------------------------------------------ Tdarr API
_tdarr_cache = {"t": 0, "data": None}


def tdarr(collection, mode="getAll", extra=None):
    payload = {"data": {"collection": collection, "mode": mode}}
    if extra:
        payload["data"].update(extra)
    h = {"x-api-key": TDARR_KEY} if TDARR_KEY else {}
    return http_json(f"{TDARR_URL}/api/v2/cruddb", "POST", payload, h, timeout=20)


def tdarr_nodes():
    """Live node + worker state. Tdarr keeps this in memory, served by /api/v2/get-nodes."""
    h = {"x-api-key": TDARR_KEY} if TDARR_KEY else {}
    try:
        nodes = http_json(f"{TDARR_URL}/api/v2/get-nodes", headers=h, timeout=15)
    except Exception:
        nodes = tdarr("NodeJSONDB")
    return list(nodes.values()) if isinstance(nodes, dict) else nodes or []


def _num(v):
    try:
        return round(float(v), 1)
    except (TypeError, ValueError):
        return None


def expected_output(src, preset):
    """Predict where the Rip Encoder / TV Encoder flows will put the finished file."""
    if not src:
        return None
    src = str(src)
    m = re.search(r"-Z\s+(.+?)(?:\s+--|$)", preset or "")
    pname = (m.group(1) if m else "").lower()
    res = "2160p" if ("4k" in pname or "2160" in pname) else "1080p" if pname else None
    for prefix, dest, rename in (("/rips/movies/", "Movies", True), ("/nas/_rips/movies/", "Movies", True),
                                 ("/tvready/", "TV Shows", False)):
        if src.startswith(prefix):
            rel = Path(src[len(prefix):])
            name = f"{rel.stem} - {res}.mkv" if (rename and res) else rel.name
            out = f"{dest}/{rel.parent}/{name}" if str(rel.parent) != "." else f"{dest}/{name}"
            m2 = FOLDER_RE.match(rel.parent.name) if dest == "Movies" else None
            if setting("tidy_library") and m2 and looks_dashed(m2["name"]):
                real = canonical_title(m2["name"], m2["year"], "movie")
                if real:
                    out = out.replace(m2["name"], real)
            return out
    m = re.search(r"-o\s+(\S.*?\.mkv)", preset or "")
    return m.group(1) if m else None


def tdarr_status():
    if now() - _tdarr_cache["t"] < 4 and _tdarr_cache["data"]:
        return _tdarr_cache["data"]
    out = {"workers": [], "health_workers": [], "queue": [], "errors": [], "recent": [], "nodes": [], "error": None}
    try:
        out["nodes"] = []
        for n in tdarr_nodes():
            out["nodes"].append({"id": n.get("_id"), "name": n.get("nodeName") or n.get("_id"),
                                 "paused": bool(n.get("nodePaused") or (n.get("config") or {}).get("nodePaused"))})
            workers = n.get("workers") or {}
            if isinstance(workers, list):
                workers = {str(i): w for i, w in enumerate(workers)}
            for wid, w in workers.items():
                if not isinstance(w, dict):
                    continue
                f = w.get("file") or (w.get("originalfileObj") or {}).get("_id") or (w.get("job") or {}).get("file")
                out["workers"].append({
                    "node": n.get("nodeName") or n.get("_id"), "id": wid, "file": f,
                    "percentage": _num(w.get("percentage")), "fps": w.get("fps"), "eta": w.get("ETA"),
                    "status": w.get("status"),
                    "type": w.get("workerType"), "start": w.get("startTime"),
                    "src_gb": _num(w.get("originalfileSizeInGbytes") or w.get("sourcefileSizeInGbytes")),
                    "est_gb": _num(w.get("estSize")),
                    "output": expected_output(f, w.get("preset")),
                })
        files = tdarr("FileJSONDB")
        files = files.values() if isinstance(files, dict) else files or []
        for f in files:
            tdm = str(f.get("TranscodeDecisionMaker") or "")
            fp = f.get("ffProbeData") or {}
            vstreams = [x for x in (fp.get("streams") or []) if x.get("codec_type") == "video"]
            item = {"file": f.get("_id") or f.get("file"), "size_gb": round((f.get("file_size") or 0) / 1024, 2),
                    "status": tdm, "library": f.get("DB"), "updated": f.get("lastTranscodeDate"),
                    "duration": _num((fp.get("format") or {}).get("duration")),
                    "height": vstreams[0].get("height") if vstreams else None,
                    "bumped": f.get("bumped") or 0}
            low = tdm.lower()
            if "queued" in low:
                out["queue"].append(item)
            elif "error" in low or "cancel" in low:
                out["errors"].append(item)
            elif "transcode success" in low:  # real encodes only, not health checks / "not required"
                out["recent"].append(item)

        def _ts(x):
            v = x.get("updated")
            if isinstance(v, (int, float)):
                return v / 1000 if v > 1e11 else v
            try:
                return time.mktime(time.strptime(str(v)[:19], "%Y-%m-%dT%H:%M:%S"))
            except Exception:
                return 0
        heights = {}
        for f in files:
            vs = [x for x in ((f.get("ffProbeData") or {}).get("streams") or []) if x.get("codec_type") == "video"]
            if vs:
                heights[f.get("_id") or f.get("file")] = vs[0].get("height")
        for w in out["workers"]:
            w["height"] = heights.get(w.get("file"))
        out["health_workers"] = [w for w in out["workers"] if "health" in str(w.get("type") or "").lower()]
        out["workers"] = [w for w in out["workers"] if "health" not in str(w.get("type") or "").lower()]
        active = {w["file"] for w in out["workers"] if w.get("file")}
        out["queue"] = [q for q in out["queue"] if q["file"] not in active]
        # Tdarr works bumped files first (latest bump first); keep its order for the rest
        out["queue"].sort(key=lambda q: -(q.get("bumped") or 0))
        out["recent"] = sorted(out["recent"], key=_ts)[-30:]
    except Exception as e:
        out["error"] = f"Tdarr API: {e}" + ("" if TDARR_KEY else " (no TDARR_API_KEY set)")
    _tdarr_cache.update(t=now(), data=out)
    return out


# ------------------------------------------------------------------ organiser log
LOGLINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (\S+)\s+(.*)$")


def organiser_runs(limit=15):
    runs, cur = [], None
    for line in tail(TVLOG, 600):
        m = LOGLINE.match(line)
        if not m:
            continue
        ts, kind, rest = m.groups()
        if kind == "START":
            cur = {"start": ts, "title": rest, "matched": [], "unmatched": [], "events": [], "end": None, "state": "running"}
            runs.append(cur)
            continue
        if cur is None:
            cur = {"start": ts, "title": "(earlier)", "matched": [], "unmatched": [], "events": [], "end": None, "state": "running"}
            runs.append(cur)
        cur["events"].append({"t": ts, "kind": kind, "text": rest})
        if kind == "MATCHED":
            cur["matched"].append(rest)
        elif kind == "UNMATCHED":
            cur["unmatched"].append(rest)
        elif kind == "DONE":
            cur["end"], cur["state"] = ts, ("partial" if cur["unmatched"] else "ok")
        elif kind in ("ERROR", "TIMEOUT"):
            cur["state"] = "error"
        elif kind == "WAITING":
            cur["state"] = "waiting"
    return list(reversed(runs))[:limit]


RUN_NOW = Path("/mnt/scratch/tvmatch/.run-now")     # a systemd path unit on the host starts the organiser when this changes
HOLD_JOBS = {}                                        # ARM job id -> title letters, for discs you want to name yourself
_inbox_seen = {"set": None}


def organiser_run_now(folder=None):
    """Start the TV organiser now instead of waiting up to 5 minutes (also retries subtitle waits straight away).
    With a folder: the organiser does just that one, skipping its 'wait until the copy has settled' pause."""
    RUN_NOW.parent.mkdir(parents=True, exist_ok=True)
    if folder:
        d = safe_under(folder, DONE_TV)
        if not d.is_dir():
            raise ValueError("that folder isn't waiting for the organiser")
        if running_now().get("matcher"):
            raise RuntimeError("the matcher is busy with another disc – this one goes next once you press it again")
        RUN_NOW.write_text(json.dumps({"folder": str(d), "at": now()}))
        return {"ok": True}
    if DONE_TV.exists():
        for d in DONE_TV.iterdir():
            (d / ".nosubs").unlink(missing_ok=True)
    RUN_NOW.write_text(str(now()))
    return {"ok": True}


def organiser_hold(path, hold):
    d = safe_under(path, DONE_TV)
    if not d.is_dir():
        raise ValueError("not an organiser folder")
    if hold:
        (d / ".hold").touch()
    else:
        (d / ".hold").unlink(missing_ok=True)
        organiser_run_now()
    return {"ok": True}


_subs_lib = {"t": 0}


def subs_to_library(force=False):
    """Give library episodes the subtitles the matcher already downloaded, as '<episode>.en.srt' next to the file,
    so Jellyfin doesn't have to fetch them again. Never touches an episode that already has a subtitle file."""
    if not setting("copy_subs_to_library") or (not force and now() - _subs_lib["t"] < 900) or not TVSHOWS.exists():
        return 0
    _subs_lib["t"] = now()
    cache = {}
    for f in SUB_CACHE.rglob("*.srt"):
        m = EP_RE.search(f.name)
        if m:
            show = letters(re.sub(r"\s*-?\s*S\d+E\d+.*$", "", f.stem, flags=re.I) or f.parent.name)
            cache.setdefault((show, int(m.group(1)), int(m.group(2))), f)
    n = 0
    for sd in TVSHOWS.iterdir():
        if not sd.is_dir() or sd.name.startswith((".", "_")):
            continue
        fm = FOLDER_RE.match(sd.name)
        show = letters(fm.group("name") if fm else sd.name)
        for season in sd.glob("Season *"):
            try:
                names = [f.name for f in season.iterdir()]
            except OSError:
                continue
            for v in season.iterdir():
                if v.suffix.lower() not in VIDEO_EXT or v.name.startswith("."):
                    continue
                m = EP_RE.search(v.name)
                if not m or m.group(3):          # two-part files: the subtitles of one part wouldn't fit
                    continue
                if any(x.startswith(v.stem) and x.lower().endswith((".srt", ".ass", ".ssa", ".vtt", ".sub")) for x in names):
                    continue
                src = cache.get((show, int(m.group(1)), int(m.group(2))))
                if not src:
                    continue
                try:
                    dst = season / f"{v.stem}.en.srt"
                    shutil.copyfile(src, dst)
                    try:
                        os.chown(dst, OWNER_UID, OWNER_GID)
                    except OSError:
                        pass
                    n += 1
                except OSError as e:
                    jlog("subs to library", v.name, e)
    if n:
        jlog(f"subtitles: gave {n} library episode(s) the matcher's subtitles")
        _jf["pending"] = True
    return n


def match_soon_watch():
    """A TV disc just finished ripping: start the matcher on its folder right away instead of after the settle wait."""
    q = _W.get("match_soon") or []
    if not q or not DONE_TV.exists():
        return
    if running_now().get("matcher"):
        return                       # busy with another disc: try again on the next pass
    new_q, started = [], False
    for item in q:
        t, path, title = item
        if now() - t > 1800:
            continue                 # gave up after 30 min – the normal 5-minute run has it by now
        if started:
            new_q.append(item)       # one at a time; the next waits for this one
            continue
        d = DONE_TV / Path(str(path)).name if path else None
        if not d or not d.is_dir():
            key = letters(re.sub(r"\(\d{4}\)", "", title))[:10]
            cands = [x for x in DONE_TV.iterdir() if x.is_dir() and now() - x.stat().st_mtime < 900 and letters(x.name).startswith(key)]
            d = max(cands, key=lambda x: x.stat().st_mtime) if cands else None
        if not d or not any(d.rglob("*.mkv")):
            new_q.append(item)       # ARM hasn't moved it into place yet
            continue
        if (d / ".hold").exists():
            continue                 # you're naming this one yourself
        try:
            organiser_run_now(str(d))
            started = True
            jlog("matching straight after the rip:", d.name)
        except Exception as e:
            jlog("match after rip:", e)
            new_q.append(item)
    _W["match_soon"] = new_q


def hold_watch():
    """Put new TV rips on hold when you asked for it (globally, or for that disc while it ripped)."""
    if not DONE_TV.exists():
        return
    dirs = {str(d): d for d in DONE_TV.iterdir() if d.is_dir()}
    if _inbox_seen["set"] is None:           # first look after a restart: leave existing folders alone
        _inbox_seen["set"] = set(dirs)
        return
    for k, d in dirs.items():
        if k in _inbox_seen["set"]:
            continue
        _inbox_seen["set"].add(k)
        want = setting("hold_tv") or any(t and letters(d.name).startswith(t) for t in HOLD_JOBS.values())
        if want:
            (d / ".hold").touch()
            jlog("holding new TV rip for you:", d.name)


def rip_titles():
    """Titles of the disc that's ripping right now, as MakeMKV finishes them."""
    if not RAW.exists():
        return []
    dirs = [d for d in RAW.iterdir() if d.is_dir()]
    if not dirs:
        return []
    d = max(dirs, key=lambda x: x.stat().st_mtime)
    if now() - d.stat().st_mtime > 6 * 3600:
        return []
    out = []
    for f in sorted(d.glob("*.mkv")):
        st = f.stat()
        growing = now() - st.st_mtime < 20
        out.append({"path": str(f), "name": f.name, "size": st.st_size, "growing": growing,
                    "duration": None if growing else _dur_cached(str(f))})
    return out


_kick = {}      # drive -> {"since": when "disc ok" started, "handled": ARM took it / we already kicked}


def _recent_job_on(dn, hours=12):
    """Did ARM start a job on this drive in the last `hours` (ARM's clock may be off by an hour, so be generous)?"""
    import datetime as _dt
    for j in arm_jobs(10).get("jobs", []):
        if j.get("drive") != dn:
            continue
        if j.get("active"):
            return True
        try:
            st = _dt.datetime.fromisoformat(str(j.get("start_time"))[:19]).timestamp()
            if abs(now() - st) < hours * 3600:
                return True
        except Exception:
            pass
    return False


_kick_boot = {"done": False}


def _last_job_id():
    try:
        con = arm_db()
        try:
            return con.execute("SELECT COALESCE(MAX(job_id), 0) FROM job").fetchone()[0]
        finally:
            con.close()
    except Exception:
        return None


def _job_since(dn, base):
    """Has ARM created a job for this drive since the disc went in (job numbers only go up)?"""
    if base is None:
        return False
    return any(j.get("drive") == dn and int(j.get("job_id") or 0) > base for j in arm_jobs(10).get("jobs", []))


def drive_kick():
    """Make every disc get ripped, even when ARM never hears about it. USB drives drop the 'disc inserted' signal, and
    slow drives are still spinning up when ARM looks (it gives up after 10 s). For each drive with a disc in it:
      - done when ARM has created a job for that drive since the disc went in (rip, refusal, failure - ARM had it);
      - otherwise, 90 s after the disc appears, start ARM on it the way ARM's own trigger does, and if still no job
        3 minutes later, try again - 3 tries, then a notification to take the disc out and put it back.
    A drive that wrongly says 'tray open' with a disc in it (some USB bridges do) is checked by reading the disc label.
    Only straight after the app (re)starts does 'ARM ran a job on this drive in the last 2 hours' count as done -
    that's the disc that was already in it."""
    if not setting("kick_drives"):
        return
    boot = not _kick_boot["done"]
    _kick_boot["done"] = True
    run = running_now()
    busy = set(run.get("armdrives") or []) | {r.get("drive") for r in run.get("rips") or []}
    # a drive with ANY active ARM job (countdown, info, ripping) already has ARM - never start it again
    busy |= {j.get("drive") for j in arm_jobs(10).get("jobs", []) if j.get("active")}
    for dev in drives():
        dn = dev_name(dev)
        st = _kick.get(dn)
        ts = tray_status(dev)
        if ts in (2, 3):                     # 'tray open' / 'not ready': confirm by reading the label, once a minute
            if st and st.get("label_check", 0) > now() - 60:
                ts = 4 if st.get("label_ok") else 9      # 9: recently checked, unreadable - keep waiting
            else:
                ok = bool(read_disc_label(dev))
                st = _kick.setdefault(dn, {"since": now(), "tries": 0, "last": 0, "base": _last_job_id(),
                                           "handled": boot and _recent_job_on(dn, hours=2)})
                st.update(label_check=now(), label_ok=ok)
                ts = 4 if ok else ts
        if ts == 9:
            continue
        if ts != 4:                          # no disc (or tray open with nothing readable): start afresh next time
            _kick.pop(dn, None)
            continue
        if st is None or "base" not in st:
            st = _kick[dn] = {"since": now(), "tries": 0, "last": 0, "base": _last_job_id(),
                              "handled": boot and _recent_job_on(dn, hours=2)}
        if st["handled"] or dn in busy:
            continue
        if _job_since(dn, st["base"]):
            st["handled"] = True             # ARM has it (whatever it decides)
            continue
        if now() - st["since"] < 90 or now() - st["last"] < 180:
            continue
        if st["tries"] >= 3:
            st["handled"] = True
            notify("error", f"💿 The disc in {dn} still hasn't started after 3 tries – take it out, wipe it and put it back in.")
            tidy_note(f"{dn}: ARM didn't take the disc after 3 tries – gave up on it")
            continue
        st["tries"] += 1
        st["last"] = now()
        try:
            arm_exec(f"nohup /sbin/setuser arm /opt/arm/scripts/docker/docker_arm_wrapper.sh {dn} >/dev/null 2>&1 &", timeout=10)
            tidy_note(f"Disc in {dn} was sitting unnoticed – started ARM on it (try {st['tries']})")
            if st["tries"] == 1:
                notify("info", f"💿 The disc in {dn} wasn't picked up by ARM – started the rip for it.")
        except Exception as e:
            jlog("drive kick failed", dn, repr(e))


def busy_flag():
    """app/.busy tells the auto-updater a long job is running (episode check, re-sort, play-all cut, moves...), so it
    waits instead of restarting the app in the middle of it. Rewritten every 10 s; the updater ignores a stale one.
    A job that has run for over 6 hours doesn't count (so a stuck one can't block updates for ever)."""
    f = APP_DIR / ".busy"
    running = [t for t in TASKS.values() if t["state"] == "running" and now() - t.get("started", now()) < 6 * 3600]
    labels = [t["label"] for t in running]
    with PLAY_LOCK:      # someone watching a preview: an update would restart the app and cut the video off
        watching = [s for s in PLAY.values() if now() - s.get("touched", s["created"]) < 120]
    if watching:
        labels.append("a video preview (" + Path(watching[0]["file"]).name[:60] + ")")
    try:
        if labels:
            f.write_text(", ".join(labels)[:200])
        elif f.exists():
            f.unlink()
    except OSError:
        pass


def arm_clear_placeholder_labels():
    """ARM reuses the title of an earlier successful rip 'with the same label'. A slow drive gives a disc the
    placeholder label 'not identified', so every slow disc matched the one old rip that also had it (job #105,
    'Adventure Time season 6 disc 2') and was refused as a duplicate. Placeholder labels on finished jobs are
    cleared, so a placeholder never matches anything."""
    try:
        con = arm_db(write=True)
        try:
            n = con.execute("UPDATE job SET label=NULL WHERE status='success' AND (label='' OR lower(label) IN "
                            "('not identified','no_label','none','unknown'))").rowcount
            con.commit()
        finally:
            con.close()
        if n:
            tidy_note(f"cleared the placeholder label on {n} finished ARM job(s) so new discs aren't matched to them")
    except Exception as e:
        jlog("placeholder label tidy failed", repr(e))


def inbox_tidy():
    """Folders ARM left in the TV inbox with no video in them (a rip that failed, a refused duplicate, or one the
    matcher already emptied): after 15 minutes they go to the trash so the inbox only lists real work."""
    for d in [x for root in (DONE_TV, DONE_MOV) if root.exists() for x in root.iterdir()]:   # movies folder too
        try:
            if not d.is_dir() or (d / ".hold").exists() or list_videos(d) or now() - d.stat().st_mtime < 900:
                continue
            if sum(f.stat().st_size for f in d.rglob("*") if f.is_file()) > 50e6:
                continue                      # something big that isn't a video - leave it for you to look at
            if not any(d.iterdir()):
                d.rmdir()
            else:
                move_to_trash([str(d)])
            jlog("inbox: removed empty folder", d.name)
        except Exception as e:
            jlog("inbox tidy", d, e)


def tv_inbox():
    out = []
    if DONE_TV.exists():
        for d in sorted(p for p in DONE_TV.iterdir() if p.is_dir()):
            vids = list_videos(d)
            if not vids and not (d / ".hold").exists():
                continue                      # nothing to match (inbox_tidy clears it away)
            marker = d / ".nosubs"
            out.append({"name": d.name, "path": str(d), "files": len(vids), "size": sum(v["size"] for v in vids),
                        "held": (d / ".hold").exists(),
                        "videos": [{"path": v["path"], "size": v["size"], "duration": _dur_cached(v["path"])} for v in vids]
                                  if (d / ".hold").exists() else [],
                        "subs": SUBS_STATE.get(str(d)), "needsubs": (d / ".needsubs").exists(),
                        "nosubs": marker.exists(), "retry_at": marker.stat().st_mtime + 3600 if marker.exists() else None})
    return out


# ------------------------------------------------------------------ status
_libidx = {"t": 0, "idx": {}}


def library_encoded_index():
    """(letters(title), year) -> Movies folder that already holds a new ' - 1080p/2160p.mkv' encode (cached 60 s)."""
    if now() - _libidx["t"] < 60:
        return _libidx["idx"]
    idx = {}
    if MOVIES.exists():
        for d in MOVIES.iterdir():
            m = FOLDER_RE.match(d.name)
            if d.is_dir() and m:
                try:
                    if any(NEW_ENC.search(e.name) for e in d.iterdir() if e.is_file()):
                        idx[(letters(m["name"]), m["year"])] = d
                except OSError:
                    pass
    _libidx.update(t=now(), idx=idx)
    return idx


def stage_summary():
    out = []
    idx = None
    for key, label, root in STAGES:
        vids = list_videos(root)
        leftovers = 0
        if key == "movies" and vids:
            idx = idx if idx is not None else library_encoded_index()
            for v in vids:
                m = FOLDER_RE.match(Path(v["rel"]).parts[0])
                if m and (letters(m["name"]), m["year"]) in idx:
                    v["encoded"] = True
                    leftovers += 1
        if key == "unmatched" and vids:
            waiting = {}
            for v in vids:
                top = Path(v["rel"]).parts[0] if len(Path(v["rel"]).parts) > 1 else None
                if top is None:
                    continue
                if top not in waiting:
                    st = playall_state(root / top)
                    waiting[top] = bool(st and not st["needs_you"])
                if waiting[top]:
                    v["playall_waiting"] = True
                    leftovers += 1
        if key == "rip" and vids:
            # MakeMKV writes continuously while ripping; anything untouched for hours is a leftover of a failed rip
            for v in vids:
                if now() - v.get("mtime", now()) > 3 * 3600:
                    v["stale"] = True
                    leftovers += 1
        out.append({"key": key, "label": label, "path": str(root), "count": len(vids) - leftovers, "leftovers": leftovers,
                    "size": sum(v["size"] for v in vids), "files": vids[:200]})
    return out


def status():
    run = running_now()
    arm = arm_jobs(8)
    td = tdarr_status()
    stages = stage_summary()
    alerts = []
    un = next(s for s in stages if s["key"] == "unmatched")
    if un["count"]:
        alerts.append({"level": "warn", "text": f"{un['count']} unmatched episode(s) need you", "tab": "unmatched"})
    for i in tv_inbox():
        if i["nosubs"]:
            alerts.append({"level": "warn", "text": f"Subtitle download failed for '{i['name']}' - retrying automatically", "tab": "organiser"})
    if td.get("errors"):
        alerts.append({"level": "error", "text": f"{len(td['errors'])} Tdarr encode error(s)", "tab": "tdarr"})
    if td.get("error"):
        alerts.append({"level": "info", "text": td["error"], "tab": "tdarr"})
    if arm.get("error"):
        alerts.append({"level": "info", "text": arm["error"], "tab": "arm"})
    for j in arm.get("jobs", []):
        if j.get("active") and j.get("video_type") == "series" and j.get("mainfeature"):
            alerts.append({"level": "warn", "text": f"ARM job '{j.get('title')}' is a TV series with Main Feature ON - only one episode will rip", "tab": "arm"})
    enrich_jobs(arm.get("jobs", []))
    if _mkv["locked"]:
        alerts.append({"level": "error", "text": f"MakeMKV {_mkv.get('version') or ''} has expired (\"version too old\") – every disc will fail until it's updated", "tab": "arm"})
    for j in arm.get("jobs", []):
        if j.get("active") and j.get("duplicate"):
            alerts.append({"level": "warn", "text": f"'{j.get('title')}' is already in your library ({j['duplicate']['folder']}) – abandon the rip if you don't need it", "tab": "arm"})
    try:
        xr = [x for x in extras_all() if x["state"] == "review"]
    except Exception:
        xr = []
    for x in xr:
        alerts.append({"level": "info", "text": f"Extras for {x['title']} are waiting for your approval", "tab": "extras"})
    td = dict(td)
    try:
        td["eta"] = queue_eta(td)
    except Exception:
        td["eta"] = None
    h = health()
    alerts = health_alerts(h) + alerts
    return {"time": now(), "version": APP_VERSION, "running": run, "stages": stages, "arm": arm, "tdarr": td, "health": h, "pve": pve_summary(), "extras_review": len(xr), "redo_open": _redo_open(), "failed_open": len(failed_rips()),
            "organiser": {"runs": organiser_runs(6), "inbox": tv_inbox()}, "alerts": alerts,
            "tray": tray_status(), "drives": drive_info(), "drive_health": drive_health(), "links": {"arm": ARM_LINK, "tdarr": TDARR_LINK}, "tasks": list(TASKS.values())[-10:], "tidy": TIDY_LOG[-8:]}



# ------------------------------------------------------------------ Home Assistant (read-only summary)
# The ARM Pipeline integration in custom_components/arm_pipeline polls this every 30 s with its own token.
# The token opens ONLY this summary: nothing here can change anything.
_ha_cache = {"t": 0, "d": None}
HA_FAILS = {}
TRAY_TEXT = {0: "unknown", 1: "empty", 2: "tray open", 3: "loading disc", 4: "disc in", -1: "can't open"}


def ha_summary():
    if _ha_cache["d"] and now() - _ha_cache["t"] < 10:
        return _ha_cache["d"]
    st = status()
    run, td, h = st["running"], st["tdarr"], st["health"]
    jobs = [j for j in st["arm"].get("jobs", []) if j.get("active")]
    dh = st.get("drive_health") or {}
    drives = []
    for d in st.get("drives") or []:
        seen = _tray.get(d["dev"], (0, 0))[1]
        responding = bool(seen) and now() - seen < 60      # the background checker gets an answer every few seconds
        job = next((j for j in jobs if j.get("drive") == d["name"]), None)
        pr = (job or {}).get("progress") or {}
        stt = str((job or {}).get("status") or "").lower()
        state = ("not responding" if not responding else
                 "waiting to start" if job and "wait" in stt else
                 "reading disc" if job and "info" in stt else
                 "ripping" if job else TRAY_TEXT.get(d["tray"], str(d["tray"])))
        drives.append({"name": d["name"], "model": d["model"], "state": state, "responding": responding,
                       "tray": TRAY_TEXT.get(d["tray"], str(d["tray"])),
                       "title": (job or {}).get("title_manual") or (job or {}).get("title"),
                       "type": (job or {}).get("video_type"), "job_id": (job or {}).get("job_id"),
                       "progress": pr.get("overall"), "step": pr.get("task") or pr.get("op"),
                       "speed_mbs": d.get("speed"),
                       "health": (dh.get(d["name"]) or {}).get("state")})
    w = (td.get("workers") or [None])[0]
    stg = {x["key"]: x["count"] for x in st["stages"]}
    eta = td.get("eta") or {}
    needs = [str(a["text"])[:200] for a in st["alerts"] if a.get("level") in ("warn", "error")]
    disk = lambda x: {"free_gb": round(x["free"] / 1e9, 1), "used_pct": x["used_pct"]} if "free" in x else {}
    d = {"version": APP_VERSION, "time": now(), "drives": drives,
         "ripping": sum(1 for x in drives if x["state"] == "ripping"),
         "matching": bool(run.get("matcher")),
         "encoding": {"active": len(td.get("workers") or []), "file": Path(w["file"]).name if w and w.get("file") else None,
                      "progress": w.get("percentage") if w else None, "fps": w.get("fps") if w else None,
                      "queue": len(td.get("queue") or []), "errors": len(td.get("errors") or []),
                      "eta_seconds": eta.get("seconds"), "finish": eta.get("finish")},
         "stages": {"tv_to_match": stg.get("tvinbox", 0) + stg.get("work", 0), "unmatched": stg.get("unmatched", 0),
                    "tv_to_encode": stg.get("ready", 0), "movies_to_encode": stg.get("movies", 0),
                    "unidentified": stg.get("unident", 0)},
         "extras_review": st.get("extras_review", 0), "redo_open": st.get("redo_open", 0),
         "needs_you": len(needs), "needs_you_list": needs[:10],
         "two_parters": len(twopart_list()),
         "disk": {"scratch": disk(h.get("scratch") or {}), "nas": disk(h.get("nas") or {})},
         "cpu_temp": h.get("cpu_temp")}
    _ha_cache.update(t=now(), d=d)
    return d


def _lan_ip(ip):
    import ipaddress
    try:
        a = ipaddress.ip_address(ip.split("%")[0])
        if a.version == 6 and a.ipv4_mapped:
            a = a.ipv4_mapped
        return a.is_private or a.is_loopback
    except ValueError:
        return False


def ha_token_ok(header):
    tok = setting("ha_token") or ""
    m = re.fullmatch(r"Bearer ([A-Za-z0-9_\-]{20,100})", (header or "").strip())
    return bool(len(tok) >= 32 and m and hmac.compare_digest(m.group(1).encode(), tok.encode()))

# ------------------------------------------------------------------ background tasks (copies/moves)
TASKS = {}


def start_task(kind, label, fn):
    tid = uuid.uuid4().hex[:8]
    TASKS[tid] = {"id": tid, "kind": kind, "label": label, "state": "running", "progress": 0, "msg": "", "started": now()}

    def run():
        try:
            fn(TASKS[tid])
            TASKS[tid]["state"] = "done"
            TASKS[tid]["progress"] = 100
        except Exception as e:
            TASKS[tid]["state"] = "error"
            TASKS[tid]["msg"] = str(e)
            jlog("task failed", kind, e)
    threading.Thread(target=run, daemon=True).start()
    return tid


def copy_with_progress(src, dst, task, base=0, span=100):
    total = max(1, os.path.getsize(src))
    done = 0
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        while True:
            buf = fi.read(8 * 1024 * 1024)
            if not buf:
                break
            fo.write(buf)
            done += len(buf)
            task["progress"] = int(base + span * done / total)
    shutil.copystat(src, dst)


def land(tmp, final):
    """Put a finished file (or a folder of them) at `final` in one step, so Tdarr never sees half of it. Tdarr's
    queue folders live on the P366 since Dec 2026 - a rename can't cross machines, so then: copy next to it under a
    hidden .part name (Tdarr ignores those), check the size, rename into place, delete the original."""
    tmp, final = Path(tmp), Path(final)
    final.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(tmp, final)
        return
    except OSError as e:
        if e.errno != 18:            # EXDEV: different filesystem
            raise
    if tmp.is_dir():
        final.mkdir(parents=True, exist_ok=True)
        for f in sorted(tmp.rglob("*")):
            rel = f.relative_to(tmp)
            if f.is_dir():
                (final / rel).mkdir(parents=True, exist_ok=True)
            else:
                land(f, final / rel)
        shutil.rmtree(tmp, ignore_errors=True)
        return
    part = final.with_name("." + final.name + ".part")
    shutil.copyfile(tmp, part)
    if part.stat().st_size != tmp.stat().st_size:
        part.unlink(missing_ok=True)
        raise OSError(f"the copy of {final.name} came out a different size – the original was kept")
    os.rename(part, final)
    tmp.unlink()


def move_file(src, dst, task, base=0, span=100):
    """Move across filesystems with progress (copy then delete), or rename if on the same one."""
    Path(dst).parent.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(src, dst)
        task["progress"] = int(base + span)
        return
    except OSError:
        pass
    copy_with_progress(src, dst, task, base, span)
    os.remove(src)


def remove_if_empty(d):
    try:
        d = Path(d)
        for f in d.glob(".nosubs"):
            f.unlink()
        if d.is_dir() and not any(d.iterdir()):
            d.rmdir()
    except Exception:
        pass


def clean_name(s):
    s = s.replace(": ", " - ").replace(":", "-")
    return re.sub(r'[\\/*?"<>|]', "", s).strip()


def assign_episode(src, show_dir, show_name, season, episode):
    src = safe_under(src, UNMATCHED, DONE_TV, UNIDENT, READY)
    show_dir, show_name = clean_name(show_dir), clean_name(show_name)
    season, episode = int(season), int(episode)
    final_dir = READY / show_dir / f"Season {season:02d}"
    final = final_dir / f"{show_name} S{season:02d}E{episode:02d}{src.suffix.lower()}"
    if final.exists() or (TVSHOWS / show_dir / f"Season {season:02d}" / final.name).exists():
        raise FileExistsError(f"{final.name} already exists in the pipeline or library")

    def job(task):
        stage = STAGING / uuid.uuid4().hex[:8]
        stage.mkdir(parents=True, exist_ok=True)
        tmp = stage / final.name
        task["msg"] = f"copying to staging as {final.name}"
        move_file(str(src), str(tmp), task, 0, 95)
        final_dir.mkdir(parents=True, exist_ok=True)
        land(tmp, final)  # in one step, so Tdarr never sees a partial file (works across to the P366 too)
        chown_tree(READY / show_dir)
        shutil.rmtree(stage, ignore_errors=True)
        remove_if_empty(src.parent)
        task["msg"] = f"sent to Tdarr: {show_dir}/Season {season:02d}/{final.name}"
        jlog("ASSIGNED", src, "->", final)
    return start_task("assign", f"{src.name} → {final.name}", job)


def season_complete(g):
    """True when the library + Tdarr's queue already hold every episode TMDb lists for that season."""
    try:
        show, year, se = g.get("show"), g.get("year"), g.get("season")
        if not show or se is None:
            return None
        meta = _tv_meta(show, year) or {}
        total = (meta.get("seasons") or {}).get(int(se))
        if not total:
            return None
        want = letters(show)[:10]
        have = set()
        for root in (TVSHOWS, READY):
            if not root.exists():
                continue
            for d in root.iterdir():
                if d.is_dir() and letters(d.name).startswith(want):
                    for v in d.rglob("*"):
                        m = EP_RE.search(v.name)
                        if m and int(m.group(1)) == int(se) and v.suffix.lower() in VIDEO_EXT:
                            a = int(m.group(2)); b = int(m.group(3)) if m.group(3) else a
                            have.update(range(a, b + 1))
        return len(have) >= total
    except Exception:
        return None


def is_playall(dur, others, name=""):
    """A disc's 'play all' title: far longer than the other titles next to it (or set aside as one by the matcher).
    It holds several episodes, so the matcher and the episode check can never line it up with one."""
    if str(name).strip().lower().endswith("(play all)"):
        return True
    ds = sorted(d for d in others if d and d > 0)
    if len(ds) >= 1 and dur:
        med = ds[len(ds) // 2] if len(ds) >= 3 else ds[0]
        return dur > 2.5 * med
    return False


def retry_unmatched_folder(folder, show, season, year):
    folder = safe_under(folder, UNMATCHED)
    if folder.name.strip().lower().endswith("(play all)"):
        raise ValueError("that's a disc's play-all - it holds several episodes, so the matcher can't name it. "
                         "Delete it, or keep it if the episodes inside it weren't ripped on their own.")
    show = clean_name(show)
    name = f"{show} S{int(season):02d}" + (f" ({year})" if year else "")
    target = DONE_TV / name
    if target.exists():
        target = DONE_TV / f"{name} {time.strftime('%H%M%S')}"

    def job(task):
        stage = STAGING / uuid.uuid4().hex[:8] / target.name
        stage.mkdir(parents=True, exist_ok=True)
        vids = [Path(v["path"]) for v in list_videos(folder)]
        durs = {v: probe(str(v))["duration"] or 0 for v in vids}
        kept = [v for v in vids if is_playall(durs[v], [durs[o] for o in vids if o != v])]
        vids = [v for v in vids if v not in kept]      # a play-all stays here - it can't be matched as one episode
        if not vids:
            raise RuntimeError("the only video here is a play-all - nothing the matcher can name")
        for i, v in enumerate(vids):
            task["msg"] = f"moving {v.name} ({i + 1}/{len(vids)})"
            move_file(str(v), str(stage / v.name), task, 100 * i / len(vids), 100 / len(vids))
        chown_tree(stage)
        os.rename(stage, target)  # appears in the organiser inbox in one step
        shutil.rmtree(stage.parent, ignore_errors=True)
        remove_if_empty(folder)
        task["msg"] = f"back in organiser inbox as '{target.name}' - it will retry within 5-10 min" + (
            f" ({len(kept)} play-all title(s) left in unmatched)" if kept else "")
    return start_task("retry", f"re-run matcher: {folder.name}", job)


def retry_inbox_now(folder):
    folder = safe_under(folder, DONE_TV)
    m = folder / ".nosubs"
    if m.exists():
        m.unlink()
    return {"ok": True, "msg": "Retry flag cleared - the organiser picks it up on its next 5-minute tick."}


# ------------------------------------------------------------------ media info + HLS playback
_probe_cache = {}


def probe(path):
    st = os.stat(path)
    key = (path, st.st_size, st.st_mtime)
    if key in _probe_cache:
        return _probe_cache[key]
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                        "format=duration:stream=index,codec_type,codec_name,channels,width,height:stream_tags=language,title",
                        "-of", "json", path], capture_output=True, text=True, timeout=60)
    data = json.loads(r.stdout or "{}")
    info = {"duration": float(data.get("format", {}).get("duration") or 0), "streams": data.get("streams", [])}
    _probe_cache[key] = info
    return info


VAAPI_OK = None


def vaapi_ok():
    global VAAPI_OK
    if VAAPI_OK is None:
        if not os.path.exists(VAAPI_DEVICE):
            VAAPI_OK = False
        else:
            r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-vaapi_device", VAAPI_DEVICE,
                                "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10", "-t", "1",
                                "-vf", "format=nv12,hwupload", "-c:v", "h264_vaapi", "-f", "null", "-"],
                               capture_output=True, text=True, timeout=30)
            VAAPI_OK = r.returncode == 0
            jlog("VAAPI available:", VAAPI_OK, r.stderr.strip()[:200])
    return VAAPI_OK


PLAY = {}  # session id -> {"proc", "dir", "file", "start"}
PLAY_LOCK = threading.Lock()


def stop_play(sid=None):
    with PLAY_LOCK:
        for k in list(PLAY.keys()):
            if sid and k != sid:
                continue
            s = PLAY.pop(k)
            try:
                s["proc"].kill()
            except Exception:
                pass
            shutil.rmtree(s["dir"], ignore_errors=True)


def start_play(path, t=0.0, audio=None):
    path = str(safe_under(path, UNMATCHED, DONE_TV, UNIDENT, READY, DONE_MOV, WORK, RAW, MOVIES, TVSHOWS, RIPS,
                          SCRATCH_MEDIA / TRASH_NAME))
    info = probe(path)
    auds = [s for s in info["streams"] if s.get("codec_type") == "audio"]
    if audio is None:
        eng = [i for i, s in enumerate(auds) if (s.get("tags") or {}).get("language", "").startswith("en")]
        audio = eng[0] if eng else 0
    stop_play()  # one viewer at a time keeps the Ripper's load predictable
    sid = uuid.uuid4().hex[:10]
    d = HLS_ROOT / sid
    d.mkdir(parents=True, exist_ok=True)
    t = max(0.0, float(t))
    cmd = ["nice", "-n", "5", "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin"]
    if vaapi_ok():
        cmd += ["-vaapi_device", VAAPI_DEVICE]
    cmd += ["-ss", f"{t:.2f}", "-i", path, "-map", "0:v:0", "-map", f"0:a:{int(audio)}?", "-sn", "-dn"]
    if vaapi_ok():
        cmd += ["-vf", "scale=-2:'min(720,ih)',format=nv12,hwupload", "-c:v", "h264_vaapi", "-qp", "24", "-g", "96"]
    else:
        cmd += ["-vf", "scale=-2:'min(720,ih)'", "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-g", "96",
                "-pix_fmt", "yuv420p"]
    cmd += ["-c:a", "aac", "-ac", "2", "-b:a", "160k",
            "-f", "hls", "-hls_time", "4", "-hls_list_size", "0", "-hls_playlist_type", "event",
            "-hls_segment_filename", str(d / "seg%05d.ts"), str(d / "index.m3u8")]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=open(d / "ffmpeg.log", "w"))
    with PLAY_LOCK:
        PLAY[sid] = {"proc": proc, "dir": d, "file": path, "start": t, "created": now()}
    return {"sid": sid, "start": t, "duration": info["duration"], "audio": audio,
            "audio_tracks": [{"i": i, "codec": s.get("codec_name"), "ch": s.get("channels"),
                              "lang": (s.get("tags") or {}).get("language"), "title": (s.get("tags") or {}).get("title")}
                             for i, s in enumerate(auds)],
            "hw": bool(vaapi_ok())}


def play_reaper():
    while True:
        time.sleep(60)
        with PLAY_LOCK:
            old = [k for k, s in PLAY.items() if now() - s.get("touched", s["created"]) > 300]
        for k in old:
            stop_play(k)


# ------------------------------------------------------------------ TMDb + subtitles
def tmdb(path, **params):
    key = matcher_secrets()["tmdb"]
    if not key:
        raise RuntimeError("no TMDb key found in the matcher config")
    params["api_key"] = key
    return http_json(f"https://api.themoviedb.org/3{path}?{urllib.parse.urlencode(params)}")


_posters = {}


def poster_for(title, year="", kind=""):
    """TMDb poster + backdrop for a title (cached). kind: 'tv' | 'movie' | ''."""
    key = (letters(title), str(year)[:4], kind)
    hit = _posters.get(key)
    if hit and now() - hit["t"] < 86400 * 7:
        return hit["data"]
    data = {"poster": None, "backdrop": None, "title": None}
    try:
        if kind == "tv":
            res = tmdb("/search/tv", query=title, **({"first_air_date_year": year} if year else {})).get("results", [])
        elif kind == "movie":
            res = tmdb("/search/movie", query=title, **({"year": year} if year else {})).get("results", [])
        else:
            res = [r for r in tmdb("/search/multi", query=title).get("results", []) if r.get("media_type") in ("movie", "tv")]
        if res:
            r = res[0]
            img = "https://image.tmdb.org/t/p/"
            data = {"poster": img + "w342" + r["poster_path"] if r.get("poster_path") else None,
                    "backdrop": img + "w780" + r["backdrop_path"] if r.get("backdrop_path") else None,
                    "title": r.get("title") or r.get("name")}
    except Exception as e:
        data["error"] = str(e)
    _posters[key] = {"t": now(), "data": data}
    return data


def parse_folder_guess(name):
    """'Ted Lasso (2020) S03 20261126-0728' -> show, year, season."""
    n = re.sub(r"\s\d{8}-\d{4}$", "", name)
    y = re.search(r"\((\d{4})", n)
    s = re.search(r"\bS(?:eason)?\s*0*(\d{1,2})\b", n, re.I)
    show = re.sub(r"\(.*?\)", "", n[: s.start()] if s else n)
    show = re.sub(r"[-_.]+", " ", show).strip()
    return {"show": show, "year": y.group(1) if y else "", "season": int(s.group(1)) if s else 1}


def srt_parse(text):
    out = []
    for block in re.split(r"\n\s*\n", text.replace("\r", "")):
        lines = [l for l in block.strip().split("\n") if l.strip()]
        tl = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if tl is None:
            continue
        m = re.findall(r"(\d+):(\d+):(\d+)[,.](\d+)", lines[tl])
        if len(m) < 2:
            continue
        to_s = lambda h, mi, s, ms: int(h) * 3600 + int(mi) * 60 + int(s) + int(ms[:3].ljust(3, "0")) / 1000
        txt = re.sub(r"<[^>]+>|\{[^}]+\}", "", " ".join(lines[tl + 1:])).strip()
        if txt:
            out.append({"s": round(to_s(*m[0]), 2), "e": round(to_s(*m[1]), 2), "t": txt})
    return out


def find_cached_sub(show, season, episode):
    tag = f"S{int(season):02d}E{int(episode):02d}"
    norm = lambda x: re.sub(r"[^a-z0-9]", "", x.lower())
    want = norm(show)
    for f in SUB_CACHE.rglob(f"*{tag}*.srt"):
        if want and want in norm(f.parent.name + f.name):
            return f
    return None


_os_token = {"t": 0, "token": None, "base": "https://api.opensubtitles.com"}


def opensubs_headers(auth=False):
    s = matcher_secrets()
    if not s["os_key"]:
        raise RuntimeError("no OpenSubtitles API key found in the matcher config")
    h = {"Api-Key": s["os_key"], "User-Agent": s.get("os_agent") or "RipperPipeline v1"}
    if auth:
        if not _os_token["token"] or now() - _os_token["t"] > 3600 * 12:
            r = http_json(f"{_os_token['base']}/api/v1/login", "POST",
                          {"username": s["os_user"], "password": s["os_pass"]}, h)
            _os_token.update(t=now(), token=r.get("token"))
            if r.get("base_url"):
                _os_token["base"] = "https://" + r["base_url"].replace("https://", "")
        h["Authorization"] = f"Bearer {_os_token['token']}"
    return h


def _os_step(step, fn):
    """Run one OpenSubtitles step; tag any HTTP error with the step so the message says what failed."""
    try:
        return fn()
    except urllib.error.HTTPError as e:
        e.os_step = step
        raise


def opensubs_fetch(tmdb_id, show, season, episode, dir_name=None, rank=0):
    h = opensubs_headers()
    q = urllib.parse.urlencode({"episode_number": int(episode), "languages": "en",
                                "parent_tmdb_id": tmdb_id, "season_number": int(season)})   # API wants sorted params
    res = _os_step("search", lambda: http_json(f"https://api.opensubtitles.com/api/v1/subtitles?{q}", headers=h))
    by_id = False
    if not res.get("data"):
        # OpenSubtitles numbers seasons the IMDb way, TMDb sometimes differently (Futurama...): ask for the exact
        # episode by its own IMDb id instead, which doesn't depend on numbering
        try:
            imdb = (tmdb(f"/tv/{tmdb_id}/season/{int(season)}/episode/{int(episode)}/external_ids").get("imdb_id") or "")
        except Exception:
            imdb = ""
        if imdb.startswith("tt"):
            q2 = urllib.parse.urlencode({"imdb_id": int(imdb[2:]), "languages": "en"})
            res = _os_step("search", lambda: http_json(f"https://api.opensubtitles.com/api/v1/subtitles?{q2}", headers=h))
            by_id = True
    cands = []
    for d in res.get("data", []):
        a = d.get("attributes", {})
        fd = a.get("feature_details") or {}
        if not by_id:   # found by IMDb id = the right episode, even if OpenSubtitles numbers it differently
            if fd.get("episode_number") not in (None, int(episode)) or fd.get("season_number") not in (None, int(season)):
                continue        # uploaded under the wrong episode
            names = " ".join([str(a.get("release") or "")] + [str(f.get("file_name") or "") for f in a.get("files", [])])
            tags = {(int(x), int(y)) for x, y in re.findall(r"S(\d{1,2})E(\d{1,3})", names, re.I)}
            if tags and (int(season), int(episode)) not in tags:
                continue        # its own name says it's a different episode
        for f in a.get("files", []):
            cands.append((a.get("download_count", 0), f.get("file_id"), a.get("release")))
    if not cands:
        raise RuntimeError("OpenSubtitles has no English subtitles for this episode (searched by number and by IMDb id)")
    cands.sort(reverse=True)
    if rank >= len(cands):
        raise RuntimeError("no other subtitle to try for this episode")
    _, file_id, release = cands[rank]
    ah = _os_step("login", lambda: opensubs_headers(auth=True))
    try:
        link = _os_step("download", lambda: http_json(f"{_os_token['base']}/api/v1/download", "POST", {"file_id": file_id}, ah))
    except urllib.error.HTTPError as e:
        if e.code == 401:          # token expired early: log in again once
            _os_token["token"] = None
            ah = _os_step("login", lambda: opensubs_headers(auth=True))
            link = _os_step("download", lambda: http_json(f"{_os_token['base']}/api/v1/download", "POST", {"file_id": file_id}, ah))
        else:
            raise
    # the file itself comes from their CDN, which blocks Python's default User-Agent with a 403
    req = urllib.request.Request(link["link"], headers={"User-Agent": h["User-Agent"]})
    def grab():
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read().decode("utf-8", "replace")
    text = _os_step("file", grab)
    name = dir_name or clean_name(show)       # the organiser's exact show name when it asked for these
    dest_dir = SUB_CACHE / name
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{name} - S{int(season):02d}E{int(episode):02d}.srt"
    dest.write_text(text)
    chown_tree(dest_dir)
    return dest, release


# ------------------------------------------------------------------ subtitle pre-fetch for the TV organiser
# The organiser drops <inbox folder>/.needsubs ({"tmdb_id", "show_name", "season"}) instead of running the
# 80-minute matcher with no subtitles; the app downloads the season, and the organiser goes ahead next round.
SUBS_STATE = {}   # folder path -> {"state", "msg", "t", "got", "total"}


def _os_error(e):
    """Turn an OpenSubtitles HTTP error into (fatal?, readable message) naming the step that failed."""
    code = getattr(e, "code", None)
    step = getattr(e, "os_step", "request")
    try:
        body = json.loads(e.read().decode("utf-8", "replace"))
        msg = body.get("message") or body.get("errors") or ""
    except Exception:
        msg = ""
    msg = msg if isinstance(msg, str) else "; ".join(map(str, msg))
    tail = f" ({step} step, HTTP {code}{': ' + msg if msg else ''})"
    if code in (406, 429) or "quota" in msg.lower() or "allowed" in msg.lower():
        return True, "OpenSubtitles daily download limit reached" + tail
    if code == 401 and step == "login":
        return True, "OpenSubtitles rejected the username/password in the matcher settings" + tail
    if code == 403 and step == "search":
        return True, "OpenSubtitles refused the API key" + tail
    return False, "OpenSubtitles hiccup" + tail     # anything else: retry, then carry on


def prefetch_season(folder, req):
    key = str(folder)
    tmdb_id, show, season = int(req["tmdb_id"]), req["show_name"], int(req["season"])
    st = SUBS_STATE[key] = {"state": "fetching", "msg": f"downloading {show} season {season} subtitles", "t": now(), "got": 0, "total": 0}
    try:
        eps = [e["episode_number"] for e in tmdb(f"/tv/{tmdb_id}/season/{season}").get("episodes", [])]
    except Exception as e:
        st.update(state="error", msg=f"TMDb lookup failed: {e}")
        return
    st["total"] = len(eps)
    dest = SUB_CACHE / show
    missing, hiccup = [], None
    for n in eps:
        if list(dest.glob(f"*S{season:02d}E{n:02d}.srt")):
            st["got"] += 1
            continue
        err = None
        for attempt in range(2):          # one retry after a pause for anything that isn't clearly fatal
            try:
                time.sleep(1.2 if attempt == 0 else 8)   # their API allows ~1 request/second per user
                opensubs_fetch(tmdb_id, show, season, n, dir_name=show)
                st["got"] += 1
                err = None
                break
            except urllib.error.HTTPError as e:
                err = e
                fatal, msg = _os_error(e)
                if fatal:
                    break
            except Exception as e:
                err = e
                if "no English subtitles" in str(e):
                    break
        if err is None:
            continue
        if isinstance(err, urllib.error.HTTPError):
            if fatal:
                st.update(state="error", msg=msg)
                notify_once(f"subs|{show}|{season}", f"❌ Couldn't get subtitles for {show} season {season}: {msg}.\n"
                            f"The TV organiser will wait and retry; open the app's TV organiser tab for details.", True,
                            setting("notify_errors"))
                return
            jlog(f"subtitles {show} S{season:02d}E{n:02d}: {msg}")
            hiccup = msg
        missing.append(n)       # no subs for that episode – the matcher copes with gaps
    if st["got"]:
        try:
            (folder / ".needsubs").unlink()
        except OSError:
            pass
        st.update(state="done", msg=f"{st['got']}/{st['total']} episodes' subtitles ready" + (f" (none for E{', E'.join(map(str, missing))})" if missing else ""))
        record("subtitles", f"{show} season {season}", st["msg"])
        notify_once(f"subs|{show}|{season}", "", False, False)   # clear any earlier failure
    elif hiccup:     # every download failed for some passing reason: say so, and the watcher retries in 30 min
        st.update(state="error", msg=hiccup)
        notify_once(f"subs|{show}|{season}", f"❌ Couldn't get subtitles for {show} season {season}: {hiccup}.\n"
                    "Retrying every 30 minutes.", True, setting("notify_errors"))
    else:
        st.update(state="error", msg="OpenSubtitles has no English subtitles for this season")
        notify_once(f"subs|{show}|{season}", f"❌ No English subtitles on OpenSubtitles for {show} season {season} – "
                    "episodes will need matching by hand in the app.", True, setting("notify_errors"))


def subs_prefetch_watch():
    if not DONE_TV.exists():
        return
    for f in DONE_TV.glob("*/.needsubs"):
        key = str(f.parent)
        st = SUBS_STATE.get(key)
        if st and (st["state"] == "fetching" or (st["state"] == "error" and now() - st["t"] < 1800)):
            continue   # busy, or failed recently: try again every 30 min
        try:
            req = json.loads(f.read_text())
        except Exception:
            continue
        threading.Thread(target=prefetch_season, args=(f.parent, req), daemon=True).start()


def sub_trigrams(path):
    try:
        return _trigrams(_words(" ".join(x["t"] for x in srt_parse(Path(path).read_text("utf-8", "replace")))))
    except OSError:
        return set()


def same_text(a, b):
    """True when two subtitle files are (nearly) the same episode's dialogue."""
    if not a or not b:
        return False
    return len(a & b) / max(1, min(len(a), len(b))) > 0.5


def refetch_distinct(tmdb_id, show, season, episode, others, dir_name=None, start=0, tries=4):
    """Download the episode's next-best subtitles until one isn't a copy of another episode's (others: {ep: trigrams}).
    Saves it as the cached subtitle and returns its path (None if nothing better was found)."""
    name = dir_name or clean_name(show)
    dest = SUB_CACHE / name / f"{name} - S{int(season):02d}E{int(episode):02d}.srt"
    for rank in range(start, start + tries):
        try:
            time.sleep(1.2)
            src, _ = opensubs_fetch(tmdb_id, show, season, episode, dir_name=name, rank=rank)
        except Exception as e:
            jlog("refetch subs", show, season, episode, rank, e)
            return None
        tri = sub_trigrams(src)
        clash = [ep for ep, t in others.items() if ep != int(episode) and same_text(tri, t)]
        if not clash:
            if Path(src) != dest:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dest)
            # clear out other cached copies (e.g. the matcher's own folder) so this one is what gets used
            for f in SUB_CACHE.rglob(f"*S{int(season):02d}E{int(episode):02d}*.srt"):
                if f != dest and re.sub(r"[^a-z0-9]", "", show.lower()) in re.sub(r"[^a-z0-9]", "", (f.parent.name + f.name).lower()):
                    try:
                        f.unlink()
                    except OSError:
                        pass
            jlog("subtitle replaced", show, f"S{int(season):02d}E{int(episode):02d}", "rank", rank)
            return dest
        jlog("subtitle candidate is a copy of", clash, "for", show, season, episode, "rank", rank)
    return None


def fix_duplicate_subs(tmdb_id, show, season, tris, dir_name=None):
    """tris: {episode: trigrams} for a season. When two episodes have the same dialogue, one of them got the
    other's subtitles. Try fresh subtitles for each in turn, keeping the first that differs from everything else
    (the episode whose real subtitles all clash is the one that was right). Returns the replaced episodes."""
    eps = sorted(e for e, t in tris.items() if t)
    pairs = [(a, b) for i, a in enumerate(eps) for b in eps[i + 1:] if same_text(tris[a], tris[b])]
    fixed = []
    for a, b in pairs:
        if not same_text(tris[a], tris[b]):
            continue                      # already sorted out by an earlier pair
        for e in (a, b):
            others = {k: v for k, v in tris.items() if k != e}
            new = refetch_distinct(tmdb_id, show, season, e, others, dir_name)
            if new:
                tris[e] = sub_trigrams(new)
                fixed.append(e)
                break
    return fixed


def get_subs(tmdb_id, show, season, episode):
    f = find_cached_sub(show, season, episode)
    src = "cache"
    if not f:
        f, rel = opensubs_fetch(tmdb_id, show, season, episode)
        src = f"OpenSubtitles ({rel})"
    return {"source": src, "file": str(f), "lines": srt_parse(Path(f).read_text("utf-8", "replace"))}


def search_season_subs(tmdb_id, show, season, phrase):
    """Find which episode(s) contain a line you heard."""
    norm = lambda x: re.sub(r"[^a-z0-9 ]", "", x.lower())
    words = norm(phrase).split()
    if not words:
        return []
    eps = tmdb(f"/tv/{int(tmdb_id)}/season/{int(season)}").get("episodes", [])
    hits = []
    for e in eps:
        n = e["episode_number"]
        try:
            subs = get_subs(tmdb_id, show, season, n)["lines"]
        except Exception as ex:
            hits.append({"episode": n, "name": e.get("name"), "error": str(ex), "matches": []})
            continue
        found = []
        for i, l in enumerate(subs):
            window = norm(" ".join(x["t"] for x in subs[i:i + 2]))
            if all(w in window for w in words):
                found.append({"s": l["s"], "t": l["t"]})
        if found:
            hits.append({"episode": n, "name": e.get("name"), "matches": found[:5]})
    return hits


# ------------------------------------------------------------------ title tidy (ARM's TMDb titles use dashes for spaces)
TIDY_LOG = []
_tidy_seen = set()
_canon_cache = {}


def tidy_note(msg):
    TIDY_LOG.append({"t": now(), "msg": msg})
    del TIDY_LOG[:-30]
    jlog("TIDY", msg)


def looks_dashed(name):
    """ARM-style title: dashes where spaces should be, e.g. 'The-Monuments-Men'."""
    return "-" in name and " " not in name.strip()


def letters(x):
    return re.sub(r"[^a-z0-9]", "", x.lower())


def canonical_title(name, year="", kind="movie"):
    """Look the title up on TMDb and return its real name, but only if it's clearly the same title."""
    key = (name, year, kind)
    if key in _canon_cache:
        return _canon_cache[key]
    query = re.sub(r"-+", " ", name).strip()
    params = {"query": query}
    if year:
        params["year" if kind == "movie" else "first_air_date_year"] = year
    try:
        res = tmdb("/search/movie" if kind == "movie" else "/search/tv", **params).get("results", [])
    except Exception as e:
        jlog("TIDY lookup failed", name, e)
        return None
    out = None
    for r in res[:5]:
        real = r.get("title") or r.get("name") or ""
        ry = (r.get("release_date") or r.get("first_air_date") or "")[:4]
        if letters(real) == letters(name) and (not year or not ry or ry == str(year)):
            out = clean_name(real)
            break
    _canon_cache[key] = out
    return out


def tidy_arm_titles():
    """During ARM's manual wait, replace a dashed title with the real TMDb title."""
    try:
        jobs = arm_jobs(5).get("jobs", [])
    except Exception:
        return
    for j in jobs:
        jid, title = j.get("job_id"), str(j.get("title") or "")
        if jid in _tidy_seen or not j.get("active") or "wait" not in str(j.get("status") or "").lower():
            continue
        if not looks_dashed(title):
            continue
        _tidy_seen.add(jid)
        kind = "tv" if j.get("video_type") == "series" else "movie"
        real = canonical_title(title, j.get("year") or "", kind)
        if real and real != title:
            try:
                arm_set_title(jid, real, j.get("year") or "", j.get("video_type") or "movie")
                tidy_note(f"ARM job #{jid}: '{title}' → '{real}'")
            except Exception as e:
                jlog("TIDY ARM update failed", e)


FOLDER_RE = re.compile(r"^(?P<name>.+?) \((?P<year>\d{4})\)$")


def tidy_library():
    """Rename ARM-dashed movie folders/files in the library to their real titles."""
    if not MOVIES.exists():
        return
    for d in MOVIES.iterdir():
        m = FOLDER_RE.match(d.name)
        if not d.is_dir() or not m or not looks_dashed(m["name"]):
            continue
        try:
            newest = max([f.stat().st_mtime for f in d.iterdir()] + [d.stat().st_mtime])
        except Exception:
            continue
        if now() - newest < setting("tidy_min_age_min") * 60:  # still being written by Tdarr
            continue
        real = canonical_title(m["name"], m["year"], "movie")
        if not real or real == m["name"]:
            continue
        old_base, new_base = d.name, f"{real} ({m['year']})"
        target = MOVIES / new_base
        if target.exists():
            tidy_note(f"skipped '{old_base}': '{new_base}' already exists")
            _canon_cache[(m["name"], m["year"], "movie")] = None
            continue
        for f in d.iterdir():
            if old_base in f.name:
                f.rename(d / f.name.replace(old_base, new_base))
        d.rename(target)
        tidy_note(f"Movies: '{old_base}' → '{new_base}'")


# ------------------------------------------------------------------ settings
SETTINGS_FILE = Path(E("SETTINGS_FILE", "/mnt/scratch/pipeline-app/settings.json"))
DEFAULTS = {
    "auto_mainfeature_off": True, "notify_auto_mainfeature": False,
    "notify_errors": True, "notify_ready": True, "notify_info": False, "notify_duplicate": True, "block_lower_quality": True, "notify_rip_done": True,
    "daily_digest": False, "daily_digest_hour": 21,
    "backup_enabled": True, "backup_hour": 4, "backup_keep": 14,
    "auto_tv_ident": True, "kick_drives": True, "match_when_ripped": True, "copy_subs_to_library": True, "split_two_parters": True, "hold_tv": False, "verify_nightly": True, "verify_hour": 3, "verify_model": "base.en", "tidy_arm_titles": E("AUTO_TIDY", "1") == "1", "tidy_library": E("AUTO_TIDY", "1") == "1", "tidy_min_age_min": 30,
    "disk_scratch_warn_gb": 100, "disk_nas_warn_pct": 90, "notify_disk": True,
    "cpu_temp_warn_c": 90, "notify_temp": True,
    "trash_days": 7,
    "telegram_token": "", "telegram_chat": "",
    "jellyfin_url": "http://10.10.1.8:8096", "jellyfin_public_url": "", "jellyfin_api_key": "",
    "jellyfin_auto_scan": True,
    "ha_token": "",       # read-only token for the Home Assistant integration (/api/ha)
    # the P366 (Proxmox host running Tdarr): read-only API token with the PVEAuditor role, for the Health card
    "pve_url": "https://10.10.1.14:8006", "pve_node": "pvenas", "pve_name": "P366", "pve_token": "",
    "pve_fingerprint": "",  # SHA-256 of its certificate, pinned the first time it answers
    # Tdarr: keep 4K off the Ripper and never two 4K encodes at once on the P366
    "tdarr_auto_workers": False, "tdarr_big_node": "P366Node", "tdarr_small_node": "RipperNode", "tdarr_big_workers": 2,
}
SECRET_KEYS = {"telegram_token", "jellyfin_api_key", "ha_token", "pve_token"}
_settings = None
_settings_lock = threading.Lock()


def settings():
    global _settings
    if _settings is None:
        cfg = dict(DEFAULTS)
        try:
            cfg.update(json.loads(SETTINGS_FILE.read_text()))
        except Exception:
            pass
        _settings = cfg
    return _settings


def setting(k):
    return settings().get(k, DEFAULTS.get(k))


def settings_public():
    out = {}
    for k, v in settings().items():
        if k in SECRET_KEYS:
            out[k] = ("••••" + str(v)[-4:]) if v else ""
            out[k + "_set"] = bool(v)
        else:
            out[k] = v
    return out


def save_settings(new):
    global _settings
    with _settings_lock:
        cfg = dict(settings())
        for k, v in new.items():
            if k not in DEFAULTS:
                continue
            if k in SECRET_KEYS and (v is None or str(v).startswith("••••")):
                continue  # unchanged masked value
            d = DEFAULTS[k]
            if isinstance(d, bool):
                v = v in (True, "true", "1", 1, "on")
            elif isinstance(d, int):
                v = int(float(v))
            else:
                v = str(v).strip()
            cfg[k] = v
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = SETTINGS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, indent=2))
        os.chmod(tmp, 0o600)
        os.replace(tmp, SETTINGS_FILE)
        _settings = cfg
    return settings_public()


# ------------------------------------------------------------------ Telegram
def tg(text):
    tok, chat = setting("telegram_token"), setting("telegram_chat")
    if not tok or not chat:
        return False
    try:
        data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", data, timeout=15)
        return True
    except Exception as e:
        jlog("telegram failed:", e)
        return False


_notified = {}


def notify_once(key, text, active=True, enabled=True):
    """Send once when a condition starts; reset when it clears."""
    if not active:
        _notified.pop(key, None)
        return
    if key in _notified:
        return
    _notified[key] = now()
    if enabled:
        tg(text)


# ------------------------------------------------------------------ health (disk, CPU, memory)
def cpu_temp():
    best = None
    for hw in glob.glob("/sys/class/hwmon/hwmon*"):
        try:
            name = Path(hw, "name").read_text().strip()
        except Exception:
            continue
        temps = []
        for f in glob.glob(f"{hw}/temp*_input"):
            try:
                label = Path(f.replace("_input", "_label")).read_text().strip() if os.path.exists(f.replace("_input", "_label")) else ""
                temps.append((label, int(Path(f).read_text()) / 1000))
            except Exception:
                pass
        if name in ("coretemp", "k10temp", "zenpower") and temps:
            pkg = [t for l, t in temps if l.startswith(("Package", "Tctl", "Tdie"))]
            return round(pkg[0] if pkg else max(t for _, t in temps), 1)
        if temps:
            best = max([best or 0] + [t for _, t in temps])
    if best is None:
        for z in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
            try:
                best = max(best or 0, int(Path(z).read_text()) / 1000)
            except Exception:
                pass
    return round(best, 1) if best else None


def health():
    def disk(path):
        try:
            u = shutil.disk_usage(path)
            return {"path": path, "total": u.total, "free": u.free, "used_pct": round(100 * u.used / u.total, 1)}
        except Exception as e:
            return {"path": path, "error": str(e)}
    mem = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, v = line.split(":", 1)
            mem[k] = int(v.split()[0]) * 1024
    except Exception:
        pass
    load = os.getloadavg()
    up = float(Path("/proc/uptime").read_text().split()[0]) if os.path.exists("/proc/uptime") else None
    return {"scratch": disk("/mnt/scratch"), "nas": disk("/mnt/media"), "cpu_temp": cpu_temp(),
            "load": [round(x, 2) for x in load], "cores": os.cpu_count(),
            "mem_total": mem.get("MemTotal"), "mem_avail": mem.get("MemAvailable"), "uptime": up}


# ------------------------------------------------------------------ the P366 (Proxmox) for the Health card
# Read-only: a Proxmox API token whose user only has PVEAuditor, and only GETs. Proxmox uses its own certificate,
# so the app pins that certificate's fingerprint the first time and refuses to send the token anywhere else after.
_pve = {"t": 0, "d": None, "busy": False}
P366_SHARE = Path(E("P366_SHARE", "/mnt/scratch/tdarr/p366"))   # the P366's read-only share: status/ and reports/


def _pve_fp_ok(fp):
    pinned = str(setting("pve_fingerprint") or "").lower().replace(":", "")
    if not pinned:
        save_settings({"pve_fingerprint": fp})
        jlog("proxmox", "pinned certificate", fp)
        return True
    return hmac.compare_digest(pinned, fp)


def pve_get(path):
    import ssl
    tok = str(setting("pve_token") or "").strip()
    if not re.fullmatch(r"[\w.@-]+![\w.-]+=[0-9a-fA-F-]{36}", tok):
        raise RuntimeError("no Proxmox token set (format: user@pve!name=xxxxxxxx-…)")
    u = urllib.parse.urlparse(setting("pve_url"))
    if u.scheme != "https" or not u.hostname or not _lan_ip(u.hostname):
        raise RuntimeError("the Proxmox address must be https:// on your local network")
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE          # self-signed - checked by the pinned fingerprint below instead
    c = http.client.HTTPSConnection(u.hostname, u.port or 8006, context=ctx, timeout=6)
    try:
        c.connect()
        fp = hashlib.sha256(c.sock.getpeercert(True)).hexdigest()
        if not _pve_fp_ok(fp):
            raise RuntimeError("the P366's certificate changed – token not sent. If you replaced it, clear the "
                               "fingerprint in Settings → P366")
        c.request("GET", "/api2/json" + path, headers={"Authorization": "PVEAPIToken=" + tok})
        r = c.getresponse()
        body = r.read(1_000_000)
        if r.status == 401:
            raise RuntimeError("Proxmox refused the token")
        if r.status == 403:
            raise RuntimeError("the token's user can't read this node – give it the PVEAuditor role")
        if r.status != 200:
            raise RuntimeError(f"Proxmox answered {r.status}")
        return json.loads(body).get("data")
    finally:
        c.close()


def _pve_refresh():
    try:
        st = pve_get(f"/nodes/{urllib.parse.quote(setting('pve_node'))}/status") or {}
        mem = st.get("memory") or {}
        d = {"name": setting("pve_name"), "cpu_pct": round(100 * float(st.get("cpu") or 0), 1),
             "load": [round(float(x), 2) for x in (st.get("loadavg") or [])],
             "cores": (st.get("cpuinfo") or {}).get("cpus"),
             "mem_total": mem.get("total"), "mem_avail": mem.get("available") or mem.get("free"),
             "uptime": st.get("uptime")}
        try:   # its CPU temperature: written every 15 s on the P366 into a folder it shares read-only with the Ripper
            j = json.loads((P366_SHARE / "status" / "p366.json").read_text())
            if now() - float(j.get("t", 0)) < 120 and float(j.get("cpu_temp") or 0) > 0:
                d["cpu_temp"] = round(float(j["cpu_temp"]), 1)
        except (OSError, ValueError, TypeError):
            pass
        try:   # Tdarr's SSD on the P366 is mounted here over NFS, so its free space is visible from the Ripper
            if os.path.ismount(DONE_MOV):
                u = shutil.disk_usage(DONE_MOV)
                d["tdarr_disk"] = {"total": u.total, "free": u.free, "used_pct": round(100 * u.used / u.total, 1)}
        except OSError:
            pass
    except Exception as e:
        d = {"name": setting("pve_name"), "error": str(e)[:200]}
    _pve.update(t=now(), d=d, busy=False)


def pve_summary():
    """The P366's numbers for the Health card: the last answer, refreshed in the background every 15 s, so a slow
    or switched-off P366 never holds up a page. None until a token is set."""
    if not setting("pve_token"):
        return None
    if not _pve["busy"] and now() - _pve["t"] > 15:
        _pve["busy"] = True
        threading.Thread(target=_pve_refresh, daemon=True, name="pve").start()
    return _pve["d"]


def health_alerts(h):
    out = []
    sc, nas = h["scratch"], h["nas"]
    low_scratch = sc.get("free") is not None and sc["free"] < setting("disk_scratch_warn_gb") * 1e9
    full_nas = nas.get("used_pct") is not None and nas["used_pct"] >= setting("disk_nas_warn_pct")
    hot = h["cpu_temp"] is not None and h["cpu_temp"] >= setting("cpu_temp_warn_c")
    if low_scratch:
        out.append({"level": "error", "text": f"Scratch SSD low: {sc['free']/1e9:.0f} GB free – rips and encodes can fail", "tab": "overview"})
    if full_nas:
        out.append({"level": "error", "text": f"NAS {nas['used_pct']:.0f}% full", "tab": "overview"})
    if hot:
        out.append({"level": "warn", "text": f"Ripper CPU at {h['cpu_temp']:.0f} °C", "tab": "overview"})
    errs_on = setting("notify_errors")
    notify_once("disk_scratch", f"⚠️ Ripper scratch SSD is low: {sc.get('free', 0)/1e9:.0f} GB free", low_scratch, errs_on and setting("notify_disk"))
    notify_once("disk_nas", f"⚠️ NAS is {nas.get('used_pct', 0):.0f}% full", full_nas, errs_on and setting("notify_disk"))
    notify_once("cpu_hot", f"🌡 Ripper CPU is at {h['cpu_temp']} °C", hot, errs_on and setting("notify_temp"))
    return out


# ------------------------------------------------------------------ auto Main Feature OFF for TV discs
_mf_done = set()


def auto_mainfeature():
    if not setting("auto_mainfeature_off"):
        return
    try:
        jobs = arm_jobs(5).get("jobs", [])
    except Exception:
        return
    for j in jobs:
        jid = j.get("job_id")
        if jid in _mf_done or not j.get("active") or "wait" not in str(j.get("status") or "").lower():
            continue
        if j.get("video_type") == "series" and j.get("mainfeature"):
            _mf_done.add(jid)
            try:
                arm_set_mainfeature(jid, False)
                tidy_note(f"ARM job #{jid} ({j.get('title')}): TV disc – Main Feature switched OFF")
                if setting("notify_auto_mainfeature"):
                    notify("info", f"📀 TV disc: {j.get('title')} – Main Feature switched OFF so every episode rips.")
            except Exception as e:
                jlog("auto mainfeature failed", e)


# ------------------------------------------------------------------ TV disc auto-identify
# Box-set discs usually carry the show, season and disc in their volume label ("FRIENDS_S1_D2",
# "Friends S1D2", "THE_OFFICE_SEASON_3_DISC_1"), while ARM's own lookup often lands on a movie
# ("Friends with Benefits"). During the countdown we read the label, find the show on TMDb and
# switch the job to a TV rip named "<Show> season N disc D" - no typing needed.
_tv_seen = set()
_tv_user = set()    # jobs you named yourself (Edit title / Identify) - no automatic renaming after that
_SEP = r"[\s_.\-]*"
TV_LABEL_RES = [
    re.compile(rf"^(?P<name>.*?){_SEP}(?:S|SEASON|SER|SERIES){_SEP}(?P<s>\d{{1,2}}){_SEP}(?:D|DISC|DISK|DVD|BD|V|VOL){_SEP}(?P<d>\d{{1,2}})\b", re.I),
    re.compile(rf"^(?P<name>.*?){_SEP}(?:SEASON|SERIES){_SEP}(?P<s>\d{{1,2}})(?:\b|_)", re.I),
    re.compile(rf"^(?P<name>.*?){_SEP}S(?P<s>\d{{1,2}})(?:\b|_|$)", re.I),
]


def parse_tv_label(label):
    """'FRIENDS_S1_D2' -> ('Friends', 1, 2); disc may be None; None when it doesn't look like a TV disc."""
    label = str(label or "").strip()
    for rx in TV_LABEL_RES:
        m = rx.match(label)
        if m:
            name = re.sub(r"[\s_.\-]+", " ", m.group("name")).strip()
            if len(letters(name)) < 2:
                return None
            d = m.groupdict().get("d")
            return name, int(m.group("s")), int(d) if d else None
    return None


def _show_has_season(show_id, season):
    try:
        return any(x.get("season_number") == int(season) for x in tmdb(f"/tv/{show_id}").get("seasons", []))
    except Exception:
        return False


_DIGIT = "zero one two three four five six seven eight nine".split()
_TENS = {2: "twenty", 3: "thirty", 4: "forty", 5: "fifty", 6: "sixty", 7: "seventy", 8: "eighty", 9: "ninety"}
_TEENS = "ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()


def _num_forms(n):
    """Ways a number is written in a show's name: '99' -> 'ninenine' (Brooklyn Nine-Nine), 'ninetynine'."""
    forms = {"".join(_DIGIT[int(c)] for c in n)}
    v = int(n)
    if v < 10:
        forms.add(_DIGIT[v])
    elif v < 20:
        forms.add(_TEENS[v - 10])
    elif v < 100:
        forms.add(_TENS[v // 10] + (_DIGIT[v % 10] if v % 10 else ""))
    return forms


def name_forms(s):
    """letters() of a name, plus the same with each number spelled out - so a label 'BROOKLYN_99' matches
    TMDb's 'Brooklyn Nine-Nine' and '9-1-1' still matches '911'."""
    out = {letters(s)}
    for m in re.finditer(r"\d+", s):
        out |= {letters(s[:m.start()] + " " + f + " " + s[m.end():]) for f in _num_forms(m.group(0))}
    return out


def find_tv_show(name, season=None):
    """Best TMDb TV match for a disc-label name: an exact name match wins, else the most popular result.
    'Criminal Minds: Evolution S16' - TMDb files that season under plain 'Criminal Minds' - so a label with a
    subtitle also tries the part before it, but only takes it when that show really has the season."""
    variants = [name]
    for sep in (":", " - ", " – "):
        if sep in name and len(letters(name.split(sep)[0])) >= 3:
            variants.append(name.split(sep)[0].strip())
    for i, nm in enumerate(dict.fromkeys(variants)):
        try:
            res = tmdb("/search/tv", query=nm).get("results", [])
        except Exception as e:
            jlog("TV ident lookup failed", nm, e)
            return None
        if not res:
            continue
        forms = name_forms(nm)
        exact = [r for r in res[:10] if letters(r.get("name") or "") in forms]
        r = max(exact, key=lambda r: r.get("popularity", 0)) if exact else res[0]
        if not exact and not any(f in letters(r.get("name") or "") for f in forms):
            continue       # label like 'BBT' - too unsure to rename on our own
        if (i > 0 or not exact) and season is not None and not _show_has_season(r.get("id"), season):
            continue       # a looser match has to at least have the season the label names
        return {"name": clean_name(r.get("name") or nm), "year": (r.get("first_air_date") or "")[:4], "id": r.get("id"),
                "poster": f"https://image.tmdb.org/t/p/w342{r['poster_path']}" if r.get("poster_path") else None}
    return None


def tv_disc_title(show, season, disc):
    return f"{show} season {season}" + (f" disc {disc}" if disc else "")


_label_tries = {}
_label_first_title = {}


def read_disc_label(devpath):
    """The disc's volume label, read now (ARM reads it the instant the drive reports a disc - a slow drive
    hasn't got it yet, and the job ends up 'not identified')."""
    dn = dev_name(devpath)
    if not dn:
        return ""
    out = ARM_LOGS / f".label-{dn}.txt"
    try:
        arm_exec(f"blkid -o value -s LABEL /dev/{dn} > /home/arm/logs/.label-{dn}.txt 2>/dev/null", timeout=20)
        return out.read_text(errors="replace").strip() if out.exists() else ""
    except Exception:
        return ""
    finally:
        try:
            out.unlink()
        except OSError:
            pass


def _no_label(v):
    return not v or str(v).strip().lower() in ("not identified", "none", "unknown", "no_label", "")


def label_late(j):
    """ARM got no label: read it again during the countdown and name the job from it."""
    jid = j.get("job_id")
    n = _label_tries.get(jid, 0)
    if n >= 12:
        return False
    _label_first_title.setdefault(jid, letters(j.get("title") or ""))
    _label_tries[jid] = n + 1
    lab = read_disc_label(j.get("devpath"))
    if _no_label(lab):
        return False
    con = arm_db(write=True)
    try:
        if "label" in table_cols(con, "job"):
            con.execute("UPDATE job SET label=? WHERE job_id=?", (lab, int(jid)))
            con.commit()
    finally:
        con.close()
    j["label"] = lab
    _label_tries[jid] = 99
    tidy_note(f"ARM job #{jid}: the drive was slow – read the disc label afterwards: '{lab}'")
    if letters(j.get("title") or "") != _label_first_title.get(jid):
        _tv_seen.add(jid)                 # you've already fixed the title yourself - leave it
        _tv_user.add(jid)
        return True
    if parse_tv_label(lab):
        return True                       # auto_tv_ident names it from here
    # a film: name it from the label when TMDb has an exact match
    name = re.sub(r"[\s_.\-]+", " ", lab).strip()
    try:
        res = tmdb("/search/movie", query=name).get("results", [])
    except Exception:
        res = []
    hit = next((r for r in res[:8] if letters(r.get("title") or "") == letters(name)), None)
    if hit:
        title, year = clean_name(hit.get("title") or name), (hit.get("release_date") or "")[:4]
        try:
            arm_set_title(jid, title, year, "movie")
            j.update({"title": title, "year": year, "video_type": "movie"})
            tidy_note(f"ARM job #{jid}: named from its late label → '{title}' ({year})")
            notify("info", f"📀 Got the disc label late ('{lab}') – renamed the rip to {title} ({year}).")
        except Exception as e:
            jlog("late label rename failed", e)
    else:
        notify("info", f"📀 The drive was slow to read the disc – its label is '{lab}'. "
                       f"Check the title in the app before the countdown ends.")
    return True


# words box sets add to a show's name on the label: 'ADVENTURE TIME FINAL SEASONS', 'FRIENDS COMPLETE SERIES'
_SET_WORDS = re.compile(r"(?:\s+(?:the|final|complete|first|last|entire|seasons?|series|collection|box|set|"
                        r"vol(?:ume)?|part|dvd|bd|blu ?ray|disc|disk|\d+))+$", re.I)


_bare_done = set()


def tv_from_bare_label(j, titles, res):
    """A label that's just a show's name ('BROOKLYN_NINE-NINE') has no season, so the label pass can't read it and
    ARM's movie search lands on a film with similar words ('Goodbye Brooklyn Nine-Nine'). When the disc's titles look
    like a run of episodes and the label (minus box-set words) is exactly a TV show on TMDb, switch the job to that
    show as TV during the countdown. The season can't be read from the label, so you're asked to add it."""
    jid = j.get("job_id")
    # (not _tv_seen: the label pass marks every job it has looked at, and a bare label is exactly what it can't read)
    if not setting("auto_tv_ident") or jid in _tv_user or jid in _bare_done or j.get("video_type") == "series":
        return False
    lab = j.get("label")
    if _no_label(lab):
        return False                      # a slow drive: the label is read later, and we try again then
    _bare_done.add(jid)                   # one look per job once the label is known
    if parse_tv_label(lab):
        return False                      # a label with a season: the label pass handles it
    shape = tv_shape(titles, lo_min=8)    # 8 min so 11-minute cartoons count
    if not shape:
        return False
    name = _SET_WORDS.sub("", re.sub(r"[\s_.]+", " ", str(lab)).strip()).strip(" -")
    if len(letters(name)) < 3:
        return False
    try:
        hits = tmdb("/search/tv", query=name).get("results", [])
    except Exception as e:
        jlog("bare-label TV lookup failed", name, e)
        return False
    exact = [r for r in hits[:10] if letters(r.get("name") or "") in name_forms(name)]
    if not exact:
        return False                      # not sure enough to rename on our own
    r = max(exact, key=lambda r: r.get("popularity", 0))
    show, year = clean_name(r.get("name") or name), (r.get("first_air_date") or "")[:4]
    if letters(j.get("title") or "") == letters(show) and res.get("pick_ok"):
        return False
    cur = next((x for x in arm_jobs(10).get("jobs", []) if x.get("job_id") == jid), None)
    if not cur or "wait" not in str(cur.get("status") or "").lower():
        return False                      # the countdown ended while we were reading the disc
    if letters(cur.get("title") or "") != letters(j.get("title") or ""):
        _bare_done.add(jid)               # you changed the title yourself meanwhile - leave it
        return False
    _bare_done.add(jid)
    _tv_seen.add(jid)
    guess = next_disc_guess(show, jid)
    title = tv_disc_title(show, *guess) if guess else show
    arm_set_title(jid, title, year, "series")
    _set_poster(jid, f"https://image.tmdb.org/t/p/w342{r['poster_path']}" if r.get("poster_path") else None)
    tidy_note(f"ARM job #{jid}: label '{lab}' is the TV show {show} ({year}) and the disc holds {shape[0]} "
              f"episode-length titles – switched from '{j.get('title')}' to TV '{title}'"
              + (" (season/disc guessed from your last disc of it)" if guess else ""))
    if guess:
        notify("info", f"📺 Disc '{lab}' is {show} ({year}), not '{j.get('title')}' – switched it to TV as '{title}'. "
                       f"The label has no season or disc number, so that's the one after the last {show} disc you ripped – "
                       f"if it's a different disc, fix it with Edit title before the countdown ends.")
    else:
        notify("info", f"📺 Disc '{lab}' is {show} ({year}), not '{j.get('title')}' – switched it to TV so every episode rips. "
                       f"The label has no season: if you can, set the title to '{show} season N' with Edit title before "
                       f"the countdown ends.")
    return True


def next_disc_guess(show, jid, days=4):
    """(season, disc) of the disc after the last one of this show that ripped successfully in the past few days -
    box-set discs that carry only the show's name usually go in one after another. None if there's nothing to go on."""
    want, best = letters(show), None
    for x in arm_jobs(60).get("jobs", []):
        if x.get("job_id") == jid or "success" not in str(x.get("status") or "").lower():
            continue
        try:
            t0 = time.mktime(time.strptime(str(x.get("start_time"))[:19], "%Y-%m-%d %H:%M:%S"))
            if now() - t0 > days * 86400:
                break                     # newest first: everything after this is older still
        except Exception:
            pass
        for t in (x.get("title_manual"), x.get("title")):
            m = re.match(r"^(?P<name>.+?) season (?P<s>\d+)(?: disc (?P<d>\d+))?", str(t or ""), re.I)
            if m and letters(m["name"]) == want:
                k = (int(m["s"]), int(m["d"] or 0))
                best = max(best or k, k)  # the furthest disc you've got to, not just the latest job
                break
    if not best:
        return None
    return best[0], best[1] + 1 if best[1] else None


def auto_tv_ident(j):
    """Called for each job in ARM's countdown. Returns True when it switched the job to a TV rip."""
    jid = j.get("job_id")
    if not setting("auto_tv_ident") or jid in _tv_seen:
        return False
    if _no_label(j.get("label")):
        if not label_late(j) and _label_tries.get(jid, 0) < 12:
            return False                  # try again on the next pass, the drive may still be spinning up
    _tv_seen.add(jid)
    parsed = parse_tv_label(j.get("label")) or parse_tv_label(j.get("title"))
    if not parsed:
        return False
    name, season, disc = parsed
    show = find_tv_show(name, season)
    if not show:
        notify("info", f"📀 Disc '{j.get('label')}' looks like {name} season {season}"
                       f"{f' disc {disc}' if disc else ''}, but TMDb has no show by that name – set the title in the app.")
        return False
    title = tv_disc_title(show["name"], season, disc)
    if j.get("video_type") == "series" and letters(j.get("title") or "") == letters(title):
        return False
    try:
        arm_set_title(jid, title, show["year"], "series")
    except Exception as e:
        jlog("TV ident update failed", e)
        return False
    tidy_note(f"ARM job #{jid}: disc label '{j.get('label')}' → TV '{title}' ({show['year']})")
    notify("info", f"📀 TV disc recognised from its label: {title} ({show['year']}). Every episode will rip – "
                   f"no need to change anything.")
    return True


def _set_poster(jid, url):
    if not url:
        return
    con = arm_db(write=True)
    try:
        if "poster_url" in table_cols(con, "job"):
            con.execute("UPDATE job SET poster_url=? WHERE job_id=?", (url, int(jid)))
            con.commit()
    finally:
        con.close()


def arm_identify(job_id):
    """The 🔍 Identify button: read the disc's label again and name the job from it (TV: '<Show> season N disc D',
    series, Main Feature off; film: an exact TMDb match). Not sure -> hand back the label so the page can open
    Edit title already searched for it."""
    j = next((x for x in arm_jobs(10).get("jobs", []) if x.get("job_id") == int(job_id)), None)
    if not j:
        raise ValueError("job not found")
    if "wait" not in str(j.get("status") or "").lower():
        raise RuntimeError("ARM has already started this rip – the title can only be changed during the countdown.")
    lab = read_disc_label(j.get("devpath")) or ("" if _no_label(j.get("label")) else j.get("label"))
    if _no_label(lab):
        return {"ok": False, "label": "", "msg": "The drive didn't give a label – the disc has none, or the drive is still spinning up. Try again in a few seconds, or set the title yourself."}
    if lab != j.get("label"):
        con = arm_db(write=True)
        try:
            if "label" in table_cols(con, "job"):
                con.execute("UPDATE job SET label=? WHERE job_id=?", (lab, int(job_id)))
                con.commit()
        finally:
            con.close()
    _tv_seen.add(int(job_id))           # you're in charge of this one now - the automatic pass leaves it alone
    _tv_user.add(int(job_id))
    parsed = parse_tv_label(lab)
    if parsed:
        name, season, disc = parsed
        show = find_tv_show(name, season)
        if not show:
            return {"ok": False, "label": lab, "query": name,
                    "msg": f"The label says {name} season {season} – TMDb has no show that clearly matches. Pick it below."}
        title = tv_disc_title(show["name"], season, disc)
        arm_set_title(job_id, title, show["year"], "series")
        arm_set_mainfeature(job_id, False)
        _set_poster(job_id, show.get("poster"))
        tidy_note(f"ARM job #{job_id}: 🔍 Identify – label '{lab}' → TV '{title}' ({show['year']})")
        return {"ok": True, "label": lab, "title": title, "year": show["year"], "type": "series",
                "msg": f"{title} ({show['year']}) – TV, Main Feature off so every episode rips"}
    name = re.sub(r"[\s_.\-]+", " ", lab).strip()
    try:
        res = tmdb("/search/movie", query=name).get("results", [])
    except Exception:
        res = []
    hit = next((r for r in res[:8] if letters(r.get("title") or "") == letters(name)), None)
    if not hit:
        return {"ok": False, "label": lab, "query": name, "msg": f"The label is '{lab}' – no exact TMDb match. Pick it below."}
    title, year = clean_name(hit.get("title") or name), (hit.get("release_date") or "")[:4]
    arm_set_title(job_id, title, year, "movie")
    _set_poster(job_id, f"https://image.tmdb.org/t/p/w342{hit['poster_path']}" if hit.get("poster_path") else None)
    tidy_note(f"ARM job #{job_id}: 🔍 Identify – label '{lab}' → film '{title}' ({year})")
    return {"ok": True, "label": lab, "title": title, "year": year, "type": "movie", "msg": f"{title} ({year}) – film"}


def tv_type_guard():
    """A job titled like a TV disc ('<show> season N disc M') but still typed 'movie' rips into the movies folder and
    Tdarr encodes every episode as a movie (Brooklyn Nine-Nine S3 D2). Whenever that happens - e.g. the title was set
    during the countdown and the type stayed 'movie' - switch the job to TV while it's still in ARM's hands."""
    for j in arm_jobs(8).get("jobs", []):
        if not j.get("active") or j.get("video_type") == "series":
            continue
        parsed = parse_tv_label(j.get("title")) or parse_tv_label(j.get("title_manual"))
        if not parsed:
            continue
        try:
            con = arm_db(write=True)
            try:
                con.execute("UPDATE job SET video_type='series' WHERE job_id=?", (int(j["job_id"]),))
                if "video_type_manual" in table_cols(con, "job"):
                    con.execute("UPDATE job SET video_type_manual='series' WHERE job_id=?", (int(j["job_id"]),))
                con.commit()
            finally:
                con.close()
            tidy_note(f"ARM job #{j['job_id']} ({j.get('title')}) is a TV disc but was typed 'movie' – switched to TV "
                      f"so its episodes go to the TV matcher, not Tdarr's movie library")
        except Exception as e:
            jlog("tv type guard failed", j.get("job_id"), repr(e))


def movies_tv_guard():
    """Safety net: a TV-looking folder that still lands in the movies folder is moved to the TV inbox (and taken out of
    Tdarr's movie queue) before Tdarr encodes it as a movie. Waits until ARM has stopped writing to it."""
    if not DONE_MOV.exists():
        return
    for d in [x for x in DONE_MOV.iterdir() if x.is_dir()]:
        name = re.sub(r"\s*\(\d{4}\)\s*$", "", d.name)
        if not parse_tv_label(name):
            continue
        files = [f for f in d.rglob("*") if f.is_file()]
        if not files or now() - max(f.stat().st_mtime for f in files) < 120:
            continue
        act = active_paths()
        busy = [f for f in files if str(f) in act]
        dst = DONE_TV / d.name
        if dst.exists():
            continue
        forgot = _tdarr_forget([str(d)])
        try:
            os.rename(d, dst)
        except OSError as e:
            jlog("movies tv guard: move failed", d, repr(e))
            continue
        chown_tree(dst)
        msg = (f"'{d.name}' was ripped into the movies folder but it's a TV disc – moved it to the TV inbox for the "
               f"matcher ({forgot} file(s) taken out of Tdarr's movie queue)")
        if busy:
            msg += f"; Tdarr was mid-way through {len(busy)} – check Movies for a stray '{d.name}' folder"
        tidy_note(msg)
        notify("info", "📺 " + msg)
        _W.setdefault("match_soon", []).append((now(), str(dst), d.name))     # match it now, not in 5 minutes


def tv_shape(titles, lo_min=18):
    """(count, typical minutes) when a disc's titles look like a run of episodes, else None."""
    eps = [t["dur"] for t in titles if lo_min * 60 <= t["dur"] <= 65 * 60]
    if len(eps) < 3:
        return None
    eps.sort()
    med = eps[len(eps) // 2]
    alike = [d for d in eps if abs(d - med) <= med * 0.25]
    return (len(alike), round(med / 60)) if len(alike) >= 3 else None


# ------------------------------------------------------------------ cleanup finder + trash
RIPS = Path("/mnt/media/_rips")
NEW_ENC = re.compile(r" - (1080p|2160p)\.mkv$", re.I)


def _size(p):
    p = Path(p)
    if p.is_file():
        return p.stat().st_size
    total = 0
    for root, _, files in os.walk(p):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def tdarr_busy_files():
    td = _tdarr_cache.get("data") or {}
    return [str(x.get("file")) for x in td.get("queue", []) + td.get("workers", [])]


def cleanup_candidates():
    cands = []
    lib_new = {}  # normalized "title year" -> folder with a new encode
    if MOVIES.exists():
        for d in MOVIES.iterdir():
            if not d.is_dir():
                continue
            try:
                entries = list(d.iterdir())
            except Exception:
                continue
            vids = [e for e in entries if e.is_file() and e.suffix.lower() in VIDEO_EXT]
            new = [v for v in vids if NEW_ENC.search(v.name)]
            m = FOLDER_RE.match(d.name)
            if new and m:
                lib_new[(letters(m["name"]), m["year"])] = d
            if new:
                new_stems = {v.stem for v in new}
                for old in (v for v in vids if v not in new):
                    stem = old.stem
                    group = [old]
                    if stem not in new_stems:  # same name as the new encode -> its sidecars belong to the new file too
                        group += [e for e in entries
                                  if e != old and e.name.startswith(stem + ".")
                                  and not e.name.endswith(".nfo")
                                  and not (e.is_file() and e.suffix.lower() in VIDEO_EXT)]
                    assert not any(g in new for g in group)  # never touch a new encode
                    cands.append({"kind": "old copy", "why": f"next to new encode {new[0].name}",
                                  "paths": [str(g) for g in group], "label": f"Movies/{d.name}/{old.name}",
                                  "size": sum(_size(g) for g in group),
                                  "keep": [str(sorted(new, key=lambda v: "2160p" not in v.name)[0])], "old_video": str(old)})
        # same movie in a second folder with a slightly different year and no new encode
        for d in MOVIES.iterdir():
            m = FOLDER_RE.match(d.name)
            if not d.is_dir() or not m or (letters(m["name"]), m["year"]) in lib_new:
                continue
            for dy in (-1, 1):
                twin = lib_new.get((letters(m["name"]), str(int(m["year"]) + dy)))
                if twin:
                    cands.append({"kind": "duplicate folder", "why": f"same title as {twin.name} (new encode)",
                                  "paths": [str(d)], "label": f"Movies/{d.name}", "size": _size(d),
                                  "keep": [str(newest_encode(twin) or "")], "old_video": biggest_video(d)})
    # backlog sources that are already encoded into the library
    busy = tdarr_busy_files()
    for src_movies, where in ((RIPS / "movies", "_rips/movies"), (DONE_MOV, "Ripper SSD · completed/movies")):
        if not src_movies.exists():
            continue
        for d in src_movies.iterdir():
            m = FOLDER_RE.match(d.name)
            if d.is_dir() and m:
                key = (letters(m["name"]), m["year"])
                if key in lib_new and not any(d.name in b for b in busy):
                    cands.append({"kind": "encoded source", "why": f"already in library as {lib_new[key].name}",
                                  "paths": [str(d)], "label": f"{where}/{d.name}", "size": _size(d),
                                  "keep": [str(newest_encode(lib_new[key]) or "")], "old_video": biggest_video(d)})
    src_tv = RIPS / "tv"
    if src_tv.exists() and TVSHOWS.exists():
        have = {f.name.lower(): f for f in TVSHOWS.glob("*/Season */*") if f.suffix.lower() in VIDEO_EXT}
        for d in src_tv.iterdir():
            vids = list_videos(d) if d.is_dir() else []
            names = [Path(v["path"]).name.lower() for v in vids]
            if vids and all(n in have for n in names):
                cands.append({"kind": "encoded source", "why": f"all {len(vids)} episodes are in TV Shows",
                              "paths": [str(d)], "label": f"_rips/tv/{d.name}", "size": _size(d),
                              "keep": [str(have[n]) for n in names], "old_video": None,
                              "pairs": [[v["path"], str(have[Path(v["path"]).name.lower()])] for v in vids]})
    cands += tv_duplicates()
    for c in cands:
        c["id"] = hashlib.sha1("|".join(c["paths"]).encode()).hexdigest()[:12]
    return cands


RES_TAG = re.compile(r" - (\d{3,4})p\b", re.I)


def tv_duplicates():
    """Episodes with more than one video in a season folder (e.g. a re-encode next to the old file).
    Keeps the version with a resolution in its name (' - 480p', ' - 1080p'); if several have one, the newest."""
    out = []
    if not TVSHOWS.exists():
        return out
    for sd in TVSHOWS.glob("*/Season *"):
        if not sd.is_dir():
            continue
        try:
            entries = list(sd.iterdir())
        except OSError:
            continue
        groups = {}
        for f in entries:
            if f.is_file() and f.suffix.lower() in VIDEO_EXT and not f.name.startswith("."):
                m = EP_RE.search(f.name)
                if m:
                    groups.setdefault(m.group(0).upper(), []).append(f)
        for tag, vids in groups.items():
            if len(vids) < 2:
                continue
            tagged = [v for v in vids if RES_TAG.search(v.name)]
            keep = max(tagged or vids, key=lambda v: v.stat().st_mtime)
            for old in vids:
                if old == keep:
                    continue
                group = [old] + [e for e in entries if e != old and e.is_file() and e.name.startswith(old.stem + ".")
                                 and e.suffix.lower() not in VIDEO_EXT and not e.name.startswith(keep.stem + ".")]
                res = RES_TAG.search(keep.name)
                out.append({"kind": "duplicate episode", "why": f"keeping {keep.name}" + ("" if res else " (newest)"),
                            "paths": [str(g) for g in group], "label": f"TV Shows/{sd.parent.name}/{sd.name}/{old.name}",
                            "size": sum(_size(g) for g in group), "keep": [str(keep)], "old_video": str(old)})
    return out


def newest_encode(folder):
    vids = [v for v in Path(folder).iterdir() if v.is_file() and NEW_ENC.search(v.name)]
    return sorted(vids, key=lambda v: "2160p" not in v.name)[0] if vids else None


def biggest_video(folder):
    vids = [v for v in Path(folder).rglob("*") if v.is_file() and v.suffix.lower() in VIDEO_EXT]
    return str(max(vids, key=lambda v: v.stat().st_size)) if vids else None


def verify_replacement(new_path, old_path=None):
    """Is the file we're keeping really there, playable, and as long as the one we're deleting?"""
    r = {"keep": new_path, "ok": False, "problems": []}
    if not new_path or not os.path.isfile(new_path):
        r["problems"].append("replacement file is missing")
        return r
    r["keep_size"] = os.path.getsize(new_path)
    try:
        info = probe(new_path)
    except Exception as e:
        r["problems"].append(f"replacement won't open: {e}")
        return r
    r["keep_dur"] = round(info["duration"], 1)
    if not any(x.get("codec_type") == "video" for x in info["streams"]):
        r["problems"].append("replacement has no video track")
    if not any(x.get("codec_type") == "audio" for x in info["streams"]):
        r["problems"].append("replacement has no audio track")
    if r["keep_size"] < float(E("MIN_KEEP_BYTES", "50e6")):
        r["problems"].append("replacement is suspiciously small")
    if old_path and os.path.isfile(old_path):
        try:
            od = probe(old_path)["duration"]
            r["old_dur"] = round(od, 1)
            if od and abs(od - info["duration"]) > max(60, od * 0.02):
                r["problems"].append(f"length differs: new {info['duration']/60:.0f} min vs old {od/60:.0f} min")
        except Exception:
            pass
    r["ok"] = not r["problems"]
    return r


def verify_candidate(c):
    if c.get("pairs"):
        res = [verify_replacement(new, old) for old, new in c["pairs"]]
        bad = [r for r in res if not r["ok"]]
        return {"ok": not bad, "keep": f"{len(res)} episodes in TV Shows",
                "problems": [f"{Path(r['keep']).name}: {'; '.join(r['problems'])}" for r in bad][:5]}
    keep = (c.get("keep") or [None])[0]
    return verify_replacement(keep, c.get("old_video"))


def cleanup_with_checks():
    out = cleanup_candidates()
    for c in out:
        try:
            c["check"] = verify_candidate(c)
        except Exception as e:
            c["check"] = {"ok": False, "problems": [str(e)]}
        k = c["check"]
        if c["kind"] == "old copy" and k.get("old_dur") and k.get("keep_dur") and k["old_dur"] < 0.5 * k["keep_dur"]:
            # far shorter than the movie: a bonus feature someone saved next to it, not an old copy
            c["kind"] = "extra"
            c["why"] = f"{k['old_dur']/60:.0f} min next to a {k['keep_dur']/60:.0f} min movie – looks like a bonus feature"
            c["check"] = {"ok": False, "problems": ["not a copy of the movie"], "extra": True}
    return out


def make_extra(cid, cat="featurettes"):
    """Turn a stray bonus video next to a movie into a proper Jellyfin extra (remuxed to MKV, no quality loss)."""
    if cat not in EXTRA_CATS:
        raise ValueError("unknown extras type")
    c = next((x for x in cleanup_candidates() if x["id"] == cid), None)
    if not c or not c.get("old_video"):
        raise ValueError("item not found – refresh Cleanup")
    src = Path(c["old_video"])
    side = [Path(p) for p in c["paths"] if Path(p) != src]
    folder = src.parent / cat
    dst = folder / (clean_name(src.stem) + ".mkv")

    def job(task):
        folder.mkdir(exist_ok=True)
        tmp = EXTRAS_WORK / (uuid.uuid4().hex[:10] + ".mkv")
        EXTRAS_WORK.mkdir(parents=True, exist_ok=True)
        task["msg"] = f"remuxing {src.name}"
        r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), "-map", "0:v", "-map", "0:a?",
                            "-map", "0:s?", "-c", "copy", "-c:s", "srt", str(tmp)], capture_output=True, text=True)
        if r.returncode != 0:  # e.g. image subtitles: drop them rather than fail
            r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), "-map", "0:v", "-map", "0:a?",
                                "-c", "copy", str(tmp)], capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip()[-300:])
        task["progress"] = 50
        part = dst.with_name("." + dst.name + ".part")
        move_file(str(tmp), str(part), task, 50, 45)
        os.rename(part, dst)
        for sc in side:  # matching subtitles follow the extra
            if sc.exists():
                os.rename(sc, folder / (clean_name(src.stem) + sc.name[len(src.stem):]))
        moved, errs = move_to_trash([str(src)])
        chown_tree(folder)
        record("extras", f"{src.parent.name}", f"{src.name} → {cat}/{dst.name}")
        _jf["pending"] = True
        task["msg"] = f"now an extra: {cat}/{dst.name}"
    return start_task("extras", f"make extra: {src.name}", job)


def unidentified_to_movie(folder, title, year, replace=False):
    """ARM couldn't name a disc: name it and hand the main title to Tdarr like any other movie."""
    src = safe_under(folder, UNIDENT)
    if not src.is_dir() or src == UNIDENT.resolve():
        raise ValueError("pick a folder inside unidentified")
    title, year = clean_name(str(title)), str(year).strip()[:4]
    if not title or not year.isdigit():
        raise ValueError("need a title and a 4-digit year")
    vids = sorted((v for v in src.rglob("*") if v.is_file() and v.suffix.lower() in VIDEO_EXT), key=lambda v: v.stat().st_size)
    if not vids:
        raise ValueError("no video in that folder")
    name = f"{title} ({year})"
    if (DONE_MOV / name).exists():
        raise ValueError(f"{name} is already waiting for Tdarr")
    if library_match(title, year) and not (replace or redo_match(title)):
        raise FileExistsError(f"{name} is already in your library – if this is a re-rip, confirm to send it anyway")
    stage = STAGING / uuid.uuid4().hex[:8] / name
    stage.mkdir(parents=True)
    os.rename(vids[-1], stage / f"{name}.mkv")   # biggest title = the movie (same SSD, instant)
    land(stage, DONE_MOV / name)
    shutil.rmtree(stage.parent, ignore_errors=True)
    chown_tree(DONE_MOV / name)
    rest = [v.name for v in vids[:-1]]
    if not any(f.is_file() for f in src.rglob("*")):
        shutil.rmtree(src, ignore_errors=True)
    record("ripped", name, "named by hand from unidentified" + (" (re-rip – old copy still in the library until Cleanup)" if library_match(title, year) else ""))
    tidy_note(f"{name}: sent to Tdarr from unidentified" + (f" ({len(rest)} other title(s) left behind)" if rest else ""))
    return {"ok": True, "name": name, "left": rest}


def trash_checked(ids, force=False):
    cands = {c["id"]: c for c in cleanup_candidates()}
    moved, errors, blocked = 0, [], []
    for i in ids:
        c = cands.get(i)
        if not c:
            continue
        chk = verify_candidate(c)
        if not chk["ok"] and not force:
            blocked.append(f"{c['label']}: {'; '.join(chk['problems'])}")
            continue
        n, errs = move_to_trash(c["paths"])
        errors += errs
        if n:
            moved += n
            record("trashed", c["label"], json.dumps({"kind": c["kind"], "why": c["why"], "keep": chk.get("keep"),
                                                       "keep_dur": chk.get("keep_dur"), "old_dur": chk.get("old_dur"),
                                                       "verified": chk["ok"], "problems": chk.get("problems")}),
                   round(c["size"] / 1e9, 2), None)
    return moved, errors, blocked


def deletion_log(limit=200):
    con = hist_db()
    rows = con.execute("SELECT ts,kind,title,detail,size_before FROM events WHERE kind IN ('trashed','purged') "
                       "ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
    con.close()
    out = []
    for ts, kind, title, detail, size in rows:
        try:
            d = json.loads(detail or "{}")
        except Exception:
            d = {"note": detail}
        keep = d.get("keep")
        out.append({"ts": ts, "kind": kind, "label": title, "size_gb": size, **d,
                    "keep_exists_now": bool(keep and os.path.exists(keep)) if keep and keep.startswith("/") else None})
    return out


MEDIA_ROOT = Path("/mnt/media")
SCRATCH_MEDIA = Path("/mnt/scratch/arm/media")
TRASH_NAME = "_trash"


NAS_TRASH = MEDIA_ROOT / TRASH_NAME      # one trash for the whole media share (you asked for it at the top)


def trash_root_for(src):
    """Where something deleted goes: the Ripper SSD keeps its own trash (raw rips stay on the Ripper); everything on
    the NAS goes to /_trash at the top of the media share, under the folder it came from (TV Shows/..., Movies/...)."""
    if str(src).startswith("/mnt/scratch/"):
        # on the Ripper SSD keep trash beside raw/ and completed/ so neither ARM nor Tdarr ever looks in it
        root = SCRATCH_MEDIA / TRASH_NAME
        root.mkdir(parents=True, exist_ok=True)
        ssd_trash_owner()
        return root, Path("/mnt/scratch")
    Path(src).relative_to(MEDIA_ROOT)
    NAS_TRASH.mkdir(parents=True, exist_ok=True)
    ign = NAS_TRASH / ".ignore"  # Jellyfin skips folders containing .ignore
    if not ign.exists():
        ign.write_text("Ripper Pipeline trash - ignored by Jellyfin\n")
    return NAS_TRASH, MEDIA_ROOT


def ssd_trash_owner():
    """The Ripper's trash must belong to you (like the folders around it), not to root: the TV organiser runs as
    you and bins play-alls there - a root-owned trash gave it 'Permission denied'."""
    root = SCRATCH_MEDIA / TRASH_NAME
    try:
        own = SCRATCH_MEDIA.stat()
        if root.is_dir() and (root.stat().st_uid, root.stat().st_gid) != (own.st_uid, own.st_gid):
            os.chown(root, own.st_uid, own.st_gid)
            tidy_note("the Ripper's trash folder belonged to root – gave it back to you so the organiser can bin play-alls")
    except OSError as e:
        jlog("ssd trash owner", repr(e))


def trash_roots():
    roots = [NAS_TRASH] if NAS_TRASH.is_dir() else []
    roots += [d for d in MEDIA_ROOT.glob(f"*/{TRASH_NAME}") if d.is_dir()]     # old per-folder trash, until it's empty
    if (SCRATCH_MEDIA / TRASH_NAME).is_dir():
        roots.append(SCRATCH_MEDIA / TRASH_NAME)
    return roots


def _move_slow(src, dst):
    """Movies is its own TrueNAS dataset, so moving out of it is a copy. Copy under a temporary name, check the size,
    then rename and delete the original - in the background, so the page never waits on a 50 GB copy."""
    def job(task):
        tmp = dst.with_name(".copying-" + dst.name)
        total = _size(src)
        task["msg"] = f"copying {src.name} to the trash ({total / 1e9:.1f} GB)"
        if src.is_dir():
            shutil.copytree(src, tmp, dirs_exist_ok=True)
        else:
            shutil.copy2(src, tmp)
        if _size(tmp) != total:
            shutil.rmtree(tmp, ignore_errors=True) if tmp.is_dir() else tmp.unlink(missing_ok=True)
            raise RuntimeError(f"the copy of {src.name} came out a different size – the original was left where it was")
        os.rename(tmp, dst)
        shutil.rmtree(src) if src.is_dir() else src.unlink()
        if src.parent.parent != MEDIA_ROOT and src.parent != MEDIA_ROOT:     # never a library's own top folder
            remove_if_empty(src.parent)
        task["msg"] = f"{src.name} is in the trash"
    return start_task("trash", f"{src.name} – moving to trash", job)


def move_to_trash(paths):
    stamp = time.strftime("%Y%m%d-%H%M%S")
    moved, errors = 0, []
    for p in paths:
        name = Path(p).name
        try:
            src = safe_under(p, MOVIES, TVSHOWS, RIPS, DONE_MOV, DONE_TV, UNIDENT, READY, UNMATCHED, RAW)
            root, area = trash_root_for(src)
            dst = root / stamp / src.relative_to(area)
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.rename(src, dst)
            except OSError as e:
                if e.errno != 18:          # EXDEV: another dataset (Movies) - copy it over in the background
                    raise
                _move_slow(src, dst)
            moved += 1
        except (OSError, PermissionError, ValueError) as e:
            errors.append(f"{name}: {getattr(e, 'strerror', None) or e}")
    for root in trash_roots():  # drop empty stamp folders left by failures
        sd = root / stamp
        if sd.exists() and not any(f.is_file() for f in sd.rglob("*")) and not any(
                t["state"] == "running" and t["kind"] == "trash" for t in TASKS.values()):
            shutil.rmtree(sd, ignore_errors=True)
    return moved, errors


def migrate_trash():
    """Once: the old TV Shows/_trash (and any other per-folder trash on the same dataset) moves into /_trash."""
    for old in [d for d in MEDIA_ROOT.glob(f"*/{TRASH_NAME}") if d.is_dir()]:
        top = old.parent.name
        for d in [x for x in old.iterdir() if x.is_dir()]:
            dst = NAS_TRASH / d.name / top
            if dst.exists():
                continue
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.rename(d, dst)
            except OSError as e:
                if e.errno == 18:      # Movies/_trash: another dataset - leave it; it's still listed and emptied
                    break
                jlog("trash move failed", d, repr(e))
        if not any(x for x in old.iterdir() if x.name != ".ignore"):
            (old / ".ignore").unlink(missing_ok=True)
            remove_if_empty(old)
    if NAS_TRASH.is_dir() and not (NAS_TRASH / ".ignore").exists():
        (NAS_TRASH / ".ignore").write_text("Ripper Pipeline trash - ignored by Jellyfin\n")


def trash_list():
    out = []
    for root in trash_roots():
        area = "Ripper SSD" if str(root).startswith(str(SCRATCH_MEDIA)) else ("NAS" if root == NAS_TRASH else root.parent.name)
        for d in sorted((x for x in root.iterdir() if x.is_dir()), reverse=True):
            out.append({"name": f"{area} · {d.name}", "size": _size(d),
                        "items": [f"{area}/{x.relative_to(d)}" for x in d.glob("*")][:20]})
    return sorted(out, key=lambda x: x["name"].split(" · ")[-1], reverse=True)


SKIPPED_TV = Path("/mnt/scratch/tvmatch/skipped")


def empty_trash(older_than_days=None):
    n = 0
    # re-ripped episodes the organiser didn't encode (Jellyfin already had them confirmed)
    if SKIPPED_TV.exists():
        for d in SKIPPED_TV.iterdir():
            if d.is_dir() and (older_than_days is None or now() - d.stat().st_mtime > older_than_days * 86400):
                shutil.rmtree(d, ignore_errors=True)
                n += 1
    for root in trash_roots():
        for d in root.iterdir():
            if not d.is_dir():
                continue
            if older_than_days is not None:
                try:
                    t = time.mktime(time.strptime(d.name[:15], "%Y%m%d-%H%M%S"))
                except ValueError:
                    continue
                if now() - t < older_than_days * 86400:
                    continue
            items = [str(x.relative_to(d)) for x in d.rglob("*") if x.is_file() and x.suffix.lower() in VIDEO_EXT]
            shutil.rmtree(d, ignore_errors=True)
            n += 1
            try:
                record("purged", f"{'NAS' if root == NAS_TRASH else root.parent.name}/_trash/{d.name}", json.dumps({"files": items[:50]}))
            except Exception:
                pass
    return n


# ------------------------------------------------------------------ file browser
FILE_ROOTS = {  # key: (label, path, note) - in the order files pass through them; Ripper SSD only; the NAS holds finished encodes and is left alone
    "raw": ("Raw rips", RAW, "Ripper SSD · ARM's folder while a disc rips"),
    "ssd": ("Finished rips", SCRATCH_MEDIA / "completed", "Ripper SSD · movies, TV, unidentified"),
    "unmatched": ("Unmatched", UNMATCHED, "Ripper SSD · episodes that need you"),
    "tvready": ("TV for Tdarr", READY, "Ripper SSD · matched episodes"),
    "skipped": ("Already had", SKIPPED_TV, "Ripper SSD · re-ripped episodes Jellyfin already had – auto-deleted"),
    "trash": ("Trash", SCRATCH_MEDIA / TRASH_NAME, "Ripper SSD · deleted items, kept a few days"),
}
_dirsize = {}


def dir_size(p):
    """Folder size, cached by the folder's mtime so browsing big folders stays quick."""
    try:
        mt = p.stat().st_mtime
    except OSError:
        return 0
    hit = _dirsize.get(str(p))
    if hit and hit[0] == mt and now() - hit[2] < 600:
        return hit[1]
    size = _size(p)
    _dirsize[str(p)] = (mt, size, now())
    return size


def busy_paths():
    """Files ARM, the matcher or Tdarr are using right now – never offer those for deletion."""
    out = set(tdarr_busy_files())
    run = running_now()
    if run.get("rip"):
        out.add(str(run["rip"].get("target") or ""))
    return {b for b in out if b}


_TDARR_MAP = (("/rips/movies/", DONE_MOV), ("/tvready/", READY), ("/nas/", MEDIA_ROOT), ("/rips/", SCRATCH_MEDIA / "completed"))


def _tdarr_to_local(p):
    for pre, root in _TDARR_MAP:
        if p.startswith(pre):
            return str(root / p[len(pre):])
    return p


def _local_to_tdarr(p):
    """Reverse of _tdarr_to_local: the path Tdarr knows a local file by."""
    p = str(p)
    for pre, root in sorted(_TDARR_MAP, key=lambda x: -len(str(x[1]))):
        r = str(root)
        if p == r or p.startswith(r + "/"):
            return pre + p[len(r) + 1:]
    return p


def active_paths():
    """Files being worked on this very moment (encoding in Tdarr, or a disc ripping into its raw folder).
    Unlike busy_paths() this leaves out files that are only waiting in Tdarr's queue."""
    td = _tdarr_cache.get("data") or {}
    out = {_tdarr_to_local(str(w.get("file"))) for w in td.get("workers", []) if w.get("file")}
    rip = (running_now().get("rip") or {}).get("target")
    if rip and rip != "disc":
        out.add(str(RAW / rip))
    return out


def _queued_under(src):
    """Tdarr queue entries for src itself or anything inside it: [(tdarr_path, local_path, library_id)]."""
    td = _tdarr_cache.get("data") or {}
    out = []
    for q in td.get("queue", []):
        f = str(q.get("file") or "")
        loc = _tdarr_to_local(f)
        if loc == str(src) or loc.startswith(str(src) + "/"):
            out.append((f, loc, q.get("library")))
    return out


def _tdarr_follow_rename(moves):
    """After renaming files Tdarr had queued: forget the old names and get Tdarr to pick up the new ones.
    moves: [(old_tdarr_path, new_local_path, library_id)]. Best effort - Tdarr's own scan catches anything missed."""
    done, notes = 0, []
    h = {"x-api-key": TDARR_KEY} if TDARR_KEY else {}
    for old, new_local, lib in moves:
        new = _local_to_tdarr(new_local)
        try:
            tdarr("FileJSONDB", "removeOne", {"docID": old})
            if lib:
                http_json(f"{TDARR_URL}/api/v2/scan-files", "POST",
                          {"data": {"scanConfig": {"dbID": lib, "arrayOrPath": [new], "mode": "scanFindNew"}}}, h, timeout=20)
            done += 1
        except Exception as e:
            notes.append(f"{base_name(new)}: {e}")
    _tdarr_cache["t"] = 0
    return done, notes


def _tdarr_forget(paths):
    """Take files out of Tdarr's queue before they're deleted (only queued ones - never one being encoded)."""
    n = 0
    for p in paths:
        for old, _loc, _lib in _queued_under(p):
            try:
                tdarr("FileJSONDB", "removeOne", {"docID": old})
                n += 1
            except Exception:
                pass
    if n:
        _tdarr_cache["t"] = 0
    return n


def browse(root_key, rel=""):
    if root_key not in FILE_ROOTS:
        raise ValueError("unknown place")
    label, root, _ = FILE_ROOTS[root_key]
    d = safe_under(root / rel, root) if rel else root
    if not d.is_dir():
        raise FileNotFoundError("folder not found")
    busy = {_tdarr_to_local(b) for b in busy_paths()}
    act = active_paths()
    entries = []
    for e in sorted(os.scandir(d), key=lambda e: (not e.is_dir(), e.name.lower())):
        if e.name.startswith(".") or e.name == TRASH_NAME:
            continue
        p = Path(e.path)
        try:
            st = e.stat()
        except OSError:
            continue
        isdir = e.is_dir()
        inuse = any(b == str(p) or b.startswith(str(p) + "/") for b in busy)
        working = any(b == str(p) or b.startswith(str(p) + "/") for b in act)
        entries.append({"working": working, "queued": inuse and not working,"name": e.name, "dir": isdir, "unident": isdir and p.parent == UNIDENT, "size": dir_size(p) if isdir else st.st_size,
                        "mtime": st.st_mtime, "video": (not isdir) and p.suffix.lower() in VIDEO_EXT,
                        "busy": inuse, "path": str(p)})
    relp = str(d.relative_to(root)) if d != root else ""
    in_unident = d.parent.resolve() == UNIDENT.resolve()
    return {"roots": [{"key": k, "label": v[0], "note": v[2]} for k, v in FILE_ROOTS.items() if v[1].exists()],
            "root": root_key, "label": label, "path": relp, "entries": entries,
            "unident_folder": str(d) if in_unident else None,
            "total": sum(e["size"] for e in entries)}


def file_info(path):
    p = safe_under(path, *[v[1] for v in FILE_ROOTS.values()])
    info = probe(str(p))
    v = next((x for x in info["streams"] if x.get("codec_type") == "video"), {})
    tr = lambda t: [{"lang": (x.get("tags") or {}).get("language", "?"), "codec": x.get("codec_name"),
                     "ch": x.get("channels"), "title": (x.get("tags") or {}).get("title")}
                    for x in info["streams"] if x.get("codec_type") == t]
    return {"duration": info["duration"], "video": f"{v.get('codec_name', '?')} {v.get('width', '?')}×{v.get('height', '?')}" if v else None,
            "audio": tr("audio"), "subs": tr("subtitle"), "size": p.stat().st_size}


def rename_by_hand(path, new_name, with_folder=False):
    """Rename a file or folder on the Ripper SSD (same folder, new name).
    Files that are only waiting in Tdarr's queue can be renamed too - Tdarr is told about the new name.
    with_folder: for a file whose folder carries the same name (Movie (2008)/Movie (2008).mkv), rename the folder to match."""
    roots = [v[1] for v in FILE_ROOTS.values()]
    try:
        src = safe_under(path, *roots)
    except PermissionError:
        raise PermissionError("only the Ripper SSD can be changed from here")
    new_name = str(new_name).strip()
    if not new_name or new_name in (".", "..") or "/" in new_name or new_name.startswith("."):
        raise ValueError("that isn't a usable name")
    new_name = re.sub(r'[\\:*?"<>|]', "", new_name)
    protected = _protected_dirs()
    if src in protected:
        raise PermissionError("that's one of the pipeline's own folders")
    tdarr_status()                      # fresh view of what Tdarr is doing
    act = active_paths()
    folder = src.parent if (with_folder and src.is_file()) else None
    if folder is not None and (folder in protected or folder.name != src.stem):
        folder = None                   # only rename a folder that's named after this file
    check = folder or src
    if any(b == str(check) or b.startswith(str(check) + "/") for b in act):
        raise PermissionError("in use right now (ripping or being encoded) - try again when it's finished")
    if src.is_file() and src.suffix and not Path(new_name).suffix:
        new_name += src.suffix          # keep .mkv if it was left off
    dst = src.with_name(new_name)
    if dst.exists() and dst != src:
        raise FileExistsError(f"'{new_name}' already exists here")
    new_folder = None
    if folder is not None:
        new_folder = folder.with_name(Path(new_name).stem)
        if new_folder == folder:
            new_folder = None
        elif new_folder.exists():
            raise FileExistsError(f"a folder called '{new_folder.name}' already exists")
    queued = _queued_under(check)
    os.rename(src, dst)
    final = dst
    if new_folder is not None:
        os.rename(folder, new_folder)
        final = new_folder / dst.name
    _dirsize.clear()

    def _swap(loc, old, new):
        old = str(old)
        return str(new) + loc[len(old):] if (loc == old or loc.startswith(old + "/")) else loc

    def _now_at(loc):
        loc = _swap(loc, src, dst)
        return _swap(loc, folder, new_folder) if new_folder is not None else loc
    moved_q, notes = _tdarr_follow_rename([(f, _now_at(loc), lib) for f, loc, lib in queued]) if queued else (0, [])
    was = src.name + (f" (folder {folder.name})" if new_folder is not None else "")
    record("renamed", _ssd_label(final), f"was {was}")
    msg = ""
    if queued:
        msg = (f"Tdarr's queue updated to the new name" if not notes
               else "Tdarr couldn't be updated straight away - it will pick up the new name on its next scan")
    return {"ok": True, "path": str(final), "name": final.name, "folder": new_folder.name if new_folder else None,
            "tdarr": msg, "tdarr_errors": notes}


def trash_by_hand(paths, note=""):
    roots = [v[1] for v in FILE_ROOTS.values()]
    tdarr_status()                      # fresh view of what Tdarr is doing
    busy = active_paths()               # ripping or encoding right now; files only queued in Tdarr can go
    ok_paths, refused = [], []
    for p in paths:
        try:
            rp = safe_under(p, *roots)
        except PermissionError:
            refused.append(f"{Path(p).name}: only the Ripper SSD can be cleaned from here")
            continue
        protected = _protected_dirs()
        if rp in protected:
            refused.append(f"{rp.name}: that's one of the pipeline's own folders")
            continue
        if any(b == str(rp) or b.startswith(str(rp) + "/") for b in busy):
            refused.append(f"{rp.name}: in use right now (ripping or being encoded)")
            continue
        ok_paths.append((str(rp), dir_size(rp) if rp.is_dir() else rp.stat().st_size))
    _tdarr_forget([p for p, _ in ok_paths])
    trash_root = (SCRATCH_MEDIA / TRASH_NAME).resolve()
    purge = [(p, sz) for p, sz in ok_paths if Path(p).is_relative_to(trash_root)]
    ok_paths = [x for x in ok_paths if x not in purge]
    purged = 0
    for p, sz in purge:       # already in the trash: this is "delete for good"
        try:
            shutil.rmtree(p) if os.path.isdir(p) else os.remove(p)
            purged += 1
            record("purged", "Ripper SSD/_trash/" + str(Path(p).relative_to(trash_root)), json.dumps({"files": [Path(p).name]}),
                   round(sz / 1e9, 2), None)
        except OSError as e:
            refused.append(f"{Path(p).name}: {e.strerror or e}")
    moved, errors = move_to_trash([p for p, _ in ok_paths])
    moved += purged
    for p, size in ok_paths:
        if not os.path.exists(p):
            record("trashed", p.replace(str(SCRATCH_MEDIA) + "/", "Ripper SSD/").replace("/mnt/scratch/", "Ripper SSD/"),
                   json.dumps({"kind": "by hand", "why": note or "deleted from the file browser", "keep": None, "verified": None}),
                   round(size / 1e9, 2), None)
    _dirsize.clear()
    return {"moved": moved, "errors": errors + refused}


def _protected_dirs():
    roots = [v[1] for v in FILE_ROOTS.values()]
    return {r.resolve() for r in roots} | {x.resolve() for x in (DONE_MOV, DONE_TV, UNIDENT, UNMATCHED, READY)}


def _ssd_label(p):
    return str(p).replace(str(SCRATCH_MEDIA) + "/", "Ripper SSD/").replace("/mnt/scratch/", "Ripper SSD/")


def _safe_name(name):
    name = re.sub(r'[\\/:*?"<>|]', "", str(name)).strip()
    if not name or name in (".", "..") or name.startswith("."):
        raise ValueError("that isn't a usable name")
    return name


def _dest_dir(root_key, rel):
    if root_key not in FILE_ROOTS:
        raise ValueError("unknown place")
    root = FILE_ROOTS[root_key][1]
    d = safe_under(root / rel, root) if rel else root.resolve()
    if not d.is_dir():
        raise FileNotFoundError("that folder doesn't exist any more")
    return d


def move_by_hand(paths, root_key, rel):
    """Move files/folders between places on the Ripper SSD. Never replaces anything already there."""
    dest = _dest_dir(root_key, rel)
    roots = [v[1] for v in FILE_ROOTS.values()]
    tdarr_status()                      # fresh view of what Tdarr is doing
    busy = active_paths()               # ripping or encoding right now; files only queued in Tdarr can move
    prot = _protected_dirs()
    watched = [r.resolve() for r in (READY, DONE_MOV)]
    moved, errors, follow = 0, [], []
    for p in paths:
        try:
            src = safe_under(p, *roots)
            if src in prot:
                raise PermissionError("that's one of the pipeline's own folders")
            if any(b == str(src) or b.startswith(str(src) + "/") for b in busy):
                raise PermissionError("in use right now (ripping or being encoded)")
            if src.parent == dest:
                continue
            queued = _queued_under(src)
            if src.is_dir() and (dest == src or dest.is_relative_to(src)):
                raise ValueError("can't move a folder into itself")
            dst = dest / src.name
            if dst.exists():
                raise FileExistsError(f"'{src.name}' already exists there – rename one first")
            land(src, dst)
            chown_tree(dst) if dst.is_dir() else None
            record("moved", _ssd_label(dst), f"from {_ssd_label(src.parent)}")
            moved += 1
            for old, loc, lib in queued:          # it was waiting in Tdarr: forget the old spot, queue the new one if Tdarr watches it
                new_loc = str(dst) + loc[len(str(src)):]
                keep = any(Path(new_loc).resolve().is_relative_to(w) for w in watched)
                follow.append((old, new_loc, lib if keep else None))
        except (OSError, PermissionError, ValueError) as e:
            errors.append(f"{Path(p).name}: {getattr(e, 'strerror', None) or e}")
    if follow:
        _tdarr_follow_rename(follow)
    _dirsize.clear()
    return {"moved": moved, "errors": errors, "dest": _ssd_label(dest)}


def mkdir_by_hand(root_key, rel, name):
    d = _dest_dir(root_key, rel) / _safe_name(name)
    if d.exists():
        raise FileExistsError(f"'{d.name}' already exists here")
    d.mkdir()
    try:
        os.chown(d, OWNER_UID, OWNER_GID)
    except OSError:
        pass
    _dirsize.clear()
    return {"ok": True, "path": str(d)}


def _library_folder(base, title, year):
    """Existing library folder for a title (any spelling), else the standard 'Title (Year)'."""
    want = letters(f"{title}{year}")
    if base.exists():
        for d in base.iterdir():
            if d.is_dir() and letters(d.name) == want:
                return d
    return base / f"{clean_name(title)} ({year})" if year else base / clean_name(title)


def extra_by_hand(path, kind, title, year, season, cat, name):
    """Encode one ripped title as a Jellyfin extra and put it next to the movie / show on the NAS."""
    roots = [v[1] for v in FILE_ROOTS.values()]
    src = safe_under(path, *roots)
    if not src.is_file():
        raise ValueError("pick a video file")
    if cat not in EXTRA_CATS:
        raise ValueError("unknown extras type")
    busy = {_tdarr_to_local(b) for b in busy_paths()}
    if str(src) in busy:
        raise PermissionError("in use right now (ripping or in Tdarr)")
    title, year = str(title).strip(), str(year).strip()
    if not title:
        raise ValueError("title needed")
    label = _safe_name(name or src.stem)
    if kind == "tv":
        folder = _library_folder(TVSHOWS, title, year)
        # Jellyfin reads extras folders inside a season folder too, so they show under that season
        dest_dir = (folder / f"Season {int(season):02d}" if season not in (None, "") else folder) / EXTRA_CATS[cat]
    else:
        folder = _library_folder(MOVIES, title, year)
        dest_dir = folder / EXTRA_CATS[cat]
    dst, n = dest_dir / f"{label}.mkv", 1
    while dst.exists():
        dst = dest_dir / f"{label} ({n}).mkv"
        n += 1

    def job(task):
        task["msg"] = f"encoding {src.name}"
        enc = EXTRAS_WORK / (uuid.uuid4().hex[:10] + ".mkv")
        encode_extra(str(src), enc, task, 0, 85)
        dest_dir.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name("." + dst.name + ".part")
        move_file(str(enc), str(tmp), task, 85, 15)
        os.rename(tmp, dst)
        chown_tree(folder)
        t = EXTRAS_TRASH / time.strftime("%Y%m%d-%H%M%S") / src.name   # original rip kept a few days on the Ripper
        t.parent.mkdir(parents=True, exist_ok=True)
        os.rename(src, t)
        remove_if_empty(src.parent)
        _dirsize.clear()
        rel = dst.relative_to(folder.parent)
        record("extras", f"{folder.name}", f"{rel} (from {src.name})")
        notify("ready", f"🎁 Extra added: {rel}")
        _jf["pending"] = True
        task["msg"] = f"added as {rel}"
    return start_task("extras", f"{src.name} → {folder.name}/{EXTRA_CATS[cat]}", job)


# ------------------------------------------------------------------ library: episode checklist per show
_tvmeta = {}
_shows = {"t": 0, "data": None, "busy": False, "disk": None}
SHOWS_CACHE = Path("/mnt/scratch/pipeline-app/shows-cache.json")
try:     # the last scan, so the page opens instantly after a restart (a fresh scan starts in the background)
    _shows["disk"] = json.loads(SHOWS_CACHE.read_text())
except Exception:
    pass
EP_RE = re.compile(r"S(\d{1,2})E(\d{1,3})(?:-?E(\d{1,3}))?", re.I)


def _tv_meta(name, year):
    key = (letters(name), str(year))
    hit = _tvmeta.get(key)
    if hit and now() - hit["t"] < 86400:
        return hit["data"]
    data = None
    try:
        res = tmdb("/search/tv", query=name, **({"first_air_date_year": year} if year else {})).get("results", [])
        if not res and year:
            res = tmdb("/search/tv", query=name).get("results", [])
        if res:
            r = res[0]
            d = tmdb(f"/tv/{r['id']}")
            data = {"id": r["id"], "name": d.get("name"), "poster": f"https://image.tmdb.org/t/p/w342{d['poster_path']}" if d.get("poster_path") else None,
                    "status": d.get("status"),
                    "seasons": {x["season_number"]: x.get("episode_count") or 0 for x in d.get("seasons", [])}}
    except Exception as e:
        jlog("show checklist lookup failed", name, e)
    _tvmeta[key] = {"t": now(), "data": data}
    return data


# every folder name Jellyfin treats as extras (any capitalisation)
JF_EXTRA_DIRS = {"extras", "specials", "other", "behind the scenes", "deleted scenes", "featurettes", "interviews",
                 "scenes", "shorts", "trailers", "clips", "samples", "backdrops", "theme-music"}


def _is_extras_dir(name):
    n = name.lower()
    return n in JF_EXTRA_DIRS or n in {v.lower() for v in EXTRA_CATS.values()}


def _scan_eps(root, where, shows, only=None):
    """Read episode numbers from a TV root. only = a show key (letters(name)+year): just that show's folders."""
    if not root.exists():
        return
    for sd in root.iterdir():
        if not sd.is_dir() or sd.name.startswith((".", "_")):
            continue
        m = FOLDER_RE.match(sd.name)
        name, year = (m.group("name"), m.group("year")) if m else (sd.name, "")
        if only is not None and letters(name) + year != only:
            continue
        sh = shows.setdefault(letters(name) + year, {"name": name, "year": year, "seasons": {}})
        for f in sd.rglob("*"):
            if f.suffix.lower() not in VIDEO_EXT or "/_trash/" in str(f):
                continue
            if any(_is_extras_dir(part) for part in f.relative_to(sd).parts[:-1]):
                continue
            e = EP_RE.search(f.name)
            if not e:
                sh.setdefault("unreadable", []).append(str(f.relative_to(sd)))
                continue
            se, a = int(e.group(1)), int(e.group(2))
            b = int(e.group(3)) if e.group(3) else a
            box = sh["seasons"].setdefault(se, {"library": set(), "pipeline": set(), "paths": {}})
            for n in range(a, max(a, b) + 1):
                box[where].add(n)
                if where == "library":
                    box["paths"][n] = str(f)


_durs = {}


def _dur_cached(p):
    """Length of a file in seconds, remembered until the file changes."""
    try:
        m = os.stat(p).st_mtime
    except (OSError, TypeError):
        return 0
    hit = _durs.get(p)
    if hit and hit[0] == m:
        return hit[1]
    d = probe(str(p))["duration"] or 0
    _durs[p] = (m, d)
    return d


def library_to_extra(path, cat="extras", name=""):
    """An 'episode' that's really a bonus feature: move it (already encoded) into the season's extras folder."""
    p = safe_under(path, TVSHOWS)
    if not p.is_file():
        raise ValueError("not a file")
    if cat not in EXTRA_CATS:
        raise ValueError("unknown extras type")
    if str(p) in {_tdarr_to_local(b) for b in busy_paths()}:
        raise PermissionError("in use by Tdarr right now")
    dest_dir = p.parent / EXTRA_CATS[cat]
    dest_dir.mkdir(exist_ok=True)
    label = _safe_name(name) if name else re.sub(r"\s*-?\s*S\d+E\d+(-?E\d+)?\s*-?\s*", " ", p.stem).strip() or p.stem
    moves = []
    for g in p.parent.iterdir():
        if g.is_file() and g.name.startswith(p.stem):
            moves.append((g, dest_dir / (label + g.name[len(p.stem):])))
    if any(b.exists() for _, b in moves):
        raise FileExistsError("something with that name is already in the extras folder")
    for a, b in moves:
        os.rename(a, b)
    con = verify_db()
    con.execute("DELETE FROM verify WHERE path=?", (str(p),))
    con.commit()
    con.close()
    record("renamed", f"{p.parent.parent.name}/{p.parent.name}/{EXTRA_CATS[cat]}/{label}{p.suffix}", f"was {p.name} – moved to extras")
    _jf["pending"] = True
    _shows["t"] = 0
    return {"ok": True}


def show_checklist(force=False):
    if _shows["data"] is not None and not force and now() - _shows["t"] < 300:
        return _shows["data"]
    shows = {}
    _scan_eps(TVSHOWS, "library", shows)
    _scan_eps(READY, "pipeline", shows)
    out = [_show_entry(sh) for sh in shows.values()]
    out.sort(key=lambda x: re.sub(r"^(the|a|an)\s+", "", x["name"].lower()))
    _shows.update(t=now(), data=out)
    _shows_save(out)
    return out


def _shows_save(out):
    try:
        tmp = SHOWS_CACHE.with_suffix(".tmp")
        tmp.write_text(json.dumps(out, default=str))
        os.replace(tmp, SHOWS_CACHE)
        _shows["disk"] = None
    except Exception as e:
        jlog("shows cache save failed", repr(e))


def show_refresh_one(name, year):
    """↻ on one show: re-read just its folders and ask TMDb again (fresh episode counts), then swap its entry into
    the cached list - seconds, instead of re-checking the whole library."""
    key = letters(name) + str(year or "")
    _tvmeta.pop((letters(name), str(year or "")), None)
    shows = {}
    _scan_eps(TVSHOWS, "library", shows, only=key)
    _scan_eps(READY, "pipeline", shows, only=key)
    entry = _show_entry(shows[key]) if key in shows else None
    if not _shows_lock.acquire(blocking=False):      # a whole-library check is running: it will include this show
        return {"ok": True, "pending": True, "show": entry}
    try:
        data = list(_shows["data"] or _shows.get("disk") or [])
        data = [x for x in data if letters(x["name"]) + str(x.get("year") or "") != key]
        if entry:
            data.append(entry)
        data.sort(key=lambda x: re.sub(r"^(the|a|an)\s+", "", x["name"].lower()))
        _shows["data"] = data
        _shows_save(data)
    finally:
        _shows_lock.release()
    return {"ok": True, "show": entry}


def _show_entry(sh):
    if True:
        meta = _tv_meta(sh["name"], sh["year"]) or {}
        seasons = []
        for n in sorted(sh["seasons"]):
            box = sh["seasons"][n]
            total = (meta.get("seasons") or {}).get(n) or 0
            have = box["library"] | box["pipeline"]
            top = max([total] + list(have))
            missing = [e for e in range(1, total + 1) if e not in have] if total else [e for e in range(1, top + 1) if e not in have]
            # numbers past the season's real last episode: almost always a bonus feature / gag reel named as an episode
            extra = []
            if total:
                lens = sorted(d for p2 in box["paths"].values() if (d := _dur_cached(p2)) > 0)
                med = lens[len(lens) // 2] if lens else 0
                for e in sorted(x for x in have if x > total):
                    p2 = box["paths"].get(e)
                    d = _dur_cached(p2) if p2 else 0
                    why = f"Season {n} only has {total} episodes"
                    if d and med >= 300 and (d < 0.6 * med or d > 1.6 * med):
                        why += f" – and it runs {round(d / 60)} min vs ~{round(med / 60)} min episodes, so probably a bonus feature"
                    extra.append({"episode": e, "path": p2, "minutes": round(d / 60) if d else None, "why": why})
            seasons.append({"season": n, "total": total, "library": sorted(box["library"]), "paths": box["paths"],
                            "pipeline": sorted(box["pipeline"] - box["library"]), "missing": missing, "extra": extra})
        others = sorted(k for k, v in (meta.get("seasons") or {}).items() if k > 0 and v and k not in sh["seasons"])
        complete = all(not x["missing"] and not x["extra"] and x["total"] for x in seasons) and not others
        return {"name": sh["name"], "year": sh["year"], "poster": meta.get("poster"), "tmdb_id": meta.get("id"),
                "status": meta.get("status"), "seasons": seasons, "not_started": others, "complete": complete,
                "gaps": sum(len(x["missing"]) for x in seasons), "extras": sum(len(x["extra"]) for x in seasons), "unreadable": sh.get("unreadable", [])[:30]}



_shows_lock = threading.Lock()


def show_checklist_bg(force=False):
    """For the web page: never makes the browser wait on the scan (the proxy cuts requests off at 60 s).
    Returns the list when it's ready, else {"pending": True} and keeps scanning in the background."""
    if _shows["data"] is not None and not force:
        if not _shows["busy"] and now() - _shows["t"] < 900:
            return _shows["data"]
        if _shows["busy"] and not _shows.get("forced") and _shows["t"]:
            return _shows["data"]      # a routine background refresh: just show what we have
    if _shows.get("error") and not _shows["busy"] and not force:
        err, _shows["error"] = _shows["error"], None      # report it once; the next visit tries again
        return {"pending": False, "error": err}
    if not _shows["busy"]:
        def work():
            try:
                with _shows_lock:
                    show_checklist(True)
            except Exception as e:
                jlog("shows scan failed", repr(e))
                _shows["error"] = str(e)
            finally:
                _shows["busy"] = False
        _shows.update(busy=True, error=None, started=now(), forced=force or not _shows["t"])
        threading.Thread(target=work, daemon=True).start()
    stale = _shows["data"] if _shows["data"] is not None else _shows.get("disk")
    return {"pending": True, "since": _shows.get("started"), "stale": stale if not force else None}

# ------------------------------------------------------------------ episode check (are library episodes labelled right?)
# Listens to three 30-second bits of each episode (Whisper, on the Ripper's CPU) and compares what's said with the
# subtitles of every episode in that season. Reference subtitles come from OpenSubtitles by TMDb episode number
# (independent of the file), falling back to the .srt Jellyfin saved next to an episode.
WHISPER_DIR = Path("/mnt/scratch/pipeline-app/whisper")
VERIFY = {"running": False, "task": None, "last_error": None, "subs_error": None}
VERIFY_Q = []          # checks asked for while one was running: [{"show", "only_new", "full"}], run in order
_whisper = {"model": None}
_verify_lock = threading.Lock()


def verify_db():
    con = hist_db()
    con.execute("""CREATE TABLE IF NOT EXISTS verify(path TEXT PRIMARY KEY, show TEXT, season INTEGER, episode TEXT,
                   verdict TEXT, best INTEGER, score REAL, best_score REAL, detail TEXT, ts REAL, mtime REAL)""")
    try:     # added later: the season of the best match, when it's in a different season
        con.execute("ALTER TABLE verify ADD COLUMN best_season INTEGER")
    except Exception:
        pass
    return con


def whisper_model():
    if _whisper["model"] is None:
        try:
            from faster_whisper import WhisperModel
        except ImportError:
            raise RuntimeError("the episode checker needs the updated app image – it builds automatically with this "
                               "update; if it still says this, run: cd ~/arm && docker compose up -d --build pipeline")
        WHISPER_DIR.mkdir(parents=True, exist_ok=True)
        _whisper["model"] = WhisperModel(setting("verify_model") or "base.en", device="cpu", compute_type="int8",
                                         cpu_threads=max(1, (os.cpu_count() or 4) // 2), download_root=str(WHISPER_DIR))
    return _whisper["model"]


def _words(text):
    return re.sub(r"[^a-z0-9' ]", " ", text.lower().replace("’", "'")).split()


def _trigrams(words):
    return {" ".join(words[i:i + 3]) for i in range(len(words) - 2)}


def _wav_samples(wav):
    """16 kHz mono 16-bit wav -> float32 numpy array, the format Whisper wants."""
    import wave
    import numpy as np
    with wave.open(str(wav), "rb") as w:
        data = w.readframes(w.getnframes())
    return np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0


# ------------------------------------------------------------------ the file's own subtitles (instead of listening)
# A ripped MKV usually carries the disc's subtitles. Reading them is faster and more exact than listening: text tracks
# (SRT/ASS/mov_text) are read as they are; DVD/Blu-ray tracks are pictures, so they're drawn onto a blank frame by
# ffmpeg and read with Tesseract OCR. No usable track (an .mp4 from Tdarr, a disc without subtitles) = listen as before.
SUB_TEXT = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text"}
SUB_BITMAP = {"dvd_subtitle", "hdmv_pgs_subtitle", "dvb_subtitle", "xsub"}
SUBOCR_DIR = Path("/tmp/subocr")
_subcache = {}            # (path, size, mtime) -> {"kind", "lines" | "events", ...}
_sublock = threading.Lock()


def sub_track(path):
    """The subtitle track to read: English (or unlabelled), not 'forced'; a text track beats a picture track."""
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                              "stream=index,codec_type,codec_name,width,height:stream_tags=language,title:stream_disposition=forced",
                              "-of", "json", str(path)], capture_output=True, text=True, timeout=60).stdout
        streams = json.loads(out or "{}").get("streams", [])
    except Exception:
        return None
    vid = next((x for x in streams if x.get("codec_type") == "video" and x.get("width")), {})
    subs = [x for x in streams if x.get("codec_type") == "subtitle"]
    best = None
    for n, x in enumerate(subs):
        codec = x.get("codec_name") or ""
        kind = "text" if codec in SUB_TEXT else "bitmap" if codec in SUB_BITMAP else None
        if not kind:
            continue
        tags = {k.lower(): str(v).lower() for k, v in (x.get("tags") or {}).items()}
        if (x.get("disposition") or {}).get("forced") or "forced" in tags.get("title", ""):
            continue
        lang = tags.get("language", "und")
        if lang not in ("eng", "en", "und", ""):
            continue
        rank = (0 if lang in ("eng", "en") else 1, 0 if kind == "text" else 1, n)
        if best is None or rank < best[0]:
            best = (rank, {"n": n, "codec": codec, "kind": kind, "w": vid.get("width") or 720, "h": vid.get("height") or 480})
    return best[1] if best else None


def _pgm_read(f):
    import numpy as np
    data = Path(f).read_bytes()
    parts, i = [], 0
    while len(parts) < 4:                       # P5 <w> <h> <max> then one whitespace byte
        while data[i:i + 1].isspace():
            i += 1
        j = i
        while not data[j:j + 1].isspace():
            j += 1
        parts.append(data[i:j]); i = j
    w, h = int(parts[1]), int(parts[2])
    return np.frombuffer(data, dtype=np.uint8, count=w * h, offset=i + 1).reshape(h, w)


def _pgm_write(f, img):
    Path(f).write_bytes(b"P5\n%d %d\n255\n" % (img.shape[1], img.shape[0]) + img.tobytes())


def _sub_events(path, trk, dur, render=None):
    """Picture subtitles -> [(start, end, cropped image)], from one ffmpeg pass over the whole file."""
    import numpy as np
    d = SUBOCR_DIR / uuid.uuid4().hex[:10]
    d.mkdir(parents=True, exist_ok=True)
    try:
        canvas = f"color=c=black:s={trk['w']}x{trk['h']}:r=4"
        flt = render or f"[0:v][1:s:{trk['n']}]overlay=eof_action=pass"
        # the blank canvas is what ends the pass (its own length); only the subtitle track is decoded (the
        # file's video and audio aren't used by the filter, so ffmpeg never decodes them)
        cmd = ["nice", "-n", "15", "ffmpeg", "-v", "info", "-nostats", "-t", str(dur + 2), "-f", "lavfi", "-i", canvas,
               "-i", str(path),
               "-filter_complex", f"{flt},format=gray,mpdecimate=hi=256:lo=128:frac=0.05,showinfo",
               "-fps_mode", "vfr", str(d / "f%06d.pgm")]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=max(600, dur))
        times = [float(m) for m in re.findall(r"pts_time:([\d.]+)", r.stderr)]
        frames = sorted(d.glob("f*.pgm"))
        ev = []
        for k, (f, t) in enumerate(zip(frames, times)):
            img = _pgm_read(f)
            f.unlink()
            if img.max() < 100:
                continue                                         # blank: a line just ended
            rows = np.where((img > 128).any(axis=1))[0]
            cols = np.where((img > 128).any(axis=0))[0]
            if len(rows) < 4:
                continue
            crop = img[max(0, rows[0] - 6):rows[-1] + 7, max(0, cols[0] - 6):cols[-1] + 7]
            end = times[k + 1] if k + 1 < len(times) else t + 3
            ev.append([t, min(end, t + 10), crop])
        return ev
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _ocr_crops(crops):
    """Read many subtitle pictures with ONE Tesseract run: stacked into a page, words mapped back by position."""
    import numpy as np
    if not crops:
        return []
    out = [""] * len(crops)
    for b0 in range(0, len(crops), 40):
        batch = crops[b0:b0 + 40]
        tiles = []
        for c in batch:
            t = 255 - c                                          # dark text on white, as OCR likes it
            ink = (c > 128).any(axis=1)                          # how many text lines: runs of inked rows
            lines = max(1, int(np.sum(ink[1:] & ~ink[:-1])) + int(ink[0]))
            f = max(1, min(4, round(48 / max(1, c.shape[0] / lines))))   # every line ~48 px tall, whatever the disc
            if f > 1:
                t = np.repeat(np.repeat(t, f, axis=0), f, axis=1)
            tiles.append(t)
        W = max(t.shape[1] for t in tiles) + 20
        rows, spans, y = [], [], 0
        for t in tiles:
            pad = np.full((t.shape[0] + 30, W), 255, np.uint8)
            pad[15:15 + t.shape[0], 10:10 + t.shape[1]] = t
            rows.append(pad); spans.append((y, y + pad.shape[0])); y += pad.shape[0]
        page = SUBOCR_DIR / f"page-{uuid.uuid4().hex[:8]}.pgm"
        _pgm_write(page, np.vstack(rows))
        try:
            tsv = subprocess.run(["tesseract", str(page), "stdout", "--psm", "6", "-l", "eng", "tsv"],
                                 capture_output=True, text=True, timeout=300).stdout
        finally:
            page.unlink(missing_ok=True)
        words = {}
        for line in tsv.splitlines()[1:]:
            c = line.split("\t")
            if len(c) < 12 or c[0] != "5" or not c[11].strip() or float(c[10]) < 30:
                continue
            mid = int(c[7]) + int(c[9]) // 2
            k = next((i for i, (a, b) in enumerate(spans) if a <= mid < b), None)
            if k is not None:
                words.setdefault(k, []).append((int(c[2]), int(c[3]), int(c[4]), int(c[5]), c[11]))   # reading order
        for k, ws in words.items():
            out[b0 + k] = " ".join(w[-1] for w in sorted(ws))
    return out


def _sane(text):
    """Does OCR output look like real dialogue (not garbage)?"""
    toks = re.findall(r"\S+", text)
    good = [t for t in toks if re.fullmatch(r"[A-Za-z][A-Za-z'’\-]*[.,!?]*", t)]
    return len(toks) >= 8 and len(good) >= 0.6 * len(toks)


def embedded_lines(path, t0=0.0, t1=None, render=None):
    """The file's own subtitle lines [{s, e, t}] between t0 and t1 - None when it has no usable track."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (str(path), st.st_size, st.st_mtime)
    with _sublock:
        ent = _subcache.get(key)
    if ent is None:
        trk = sub_track(path)
        ent = {"kind": None}
        if trk and trk["kind"] == "text":
            try:
                srt = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", f"0:s:{trk['n']}", "-f", "srt", "-"],
                                     capture_output=True, text=True, timeout=300).stdout
                ent = {"kind": "text", "lines": srt_parse(srt)}
            except Exception as e:
                jlog("subtitles: couldn't read the text track", path, repr(e))
        elif trk and shutil.which("tesseract"):
            dur = probe(str(path))["duration"] or 0
            try:
                ent = {"kind": "bitmap", "events": _sub_events(path, trk, dur, render), "ocr": {}}
            except Exception as e:
                jlog("subtitles: couldn't draw the picture track", path, repr(e))
        with _sublock:
            _subcache[key] = ent
            while len(_subcache) > 6:
                _subcache.pop(next(iter(_subcache)))
    if not ent["kind"]:
        return None
    t1 = float("inf") if t1 is None else t1
    if ent["kind"] == "text":
        return [l for l in ent["lines"] if l["e"] >= t0 and l["s"] <= t1]
    idx = [i for i, e in enumerate(ent["events"]) if e[1] >= t0 and e[0] <= t1]
    todo = [i for i in idx if i not in ent["ocr"]]
    if todo:
        for i, txt in zip(todo, _ocr_crops([ent["events"][i][2] for i in todo])):
            ent["ocr"][i] = txt
    return [{"s": ent["events"][i][0], "e": ent["events"][i][1], "t": ent["ocr"][i]} for i in idx if ent["ocr"][i]]


_own_subs_q = []


def queue_own_subs(path, show_dir_name, season, episode):
    """A confirmed episode with no saved reference subtitle: save its own (embedded) subtitles as the reference."""
    m = FOLDER_RE.match(show_dir_name)
    show = clean_name(m.group("name") if m else show_dir_name)
    # cheap check here (this runs for every confirmed episode); the thorough one happens when it's processed
    if not (SUB_CACHE / show / f"{show} - S{int(season):02d}E{int(episode):02d}.srt").exists() and len(_own_subs_q) < 500:
        _own_subs_q.append((str(path), show, int(season), int(episode)))


def _listen_whole(path):
    """Whole-episode transcript with timings (for an episode with no subtitles anywhere)."""
    model = whisper_model()
    wav = HLS_ROOT / f"whole-{uuid.uuid4().hex[:8]}.wav"
    HLS_ROOT.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(["nice", "-n", "15", "ffmpeg", "-v", "error", "-y", "-i", str(path), "-map", "0:a:0", "-ac", "1", "-ar",
                        "16000", "-c:a", "pcm_s16le", str(wav)], check=True, timeout=1800)
        segs, _ = model.transcribe(_wav_samples(wav), language="en", beam_size=1, vad_filter=True, condition_on_previous_text=False)
        return [{"s": x.start, "e": x.end, "t": x.text.strip()} for x in segs if x.text.strip()]
    finally:
        wav.unlink(missing_ok=True)


def own_subs_watch():
    """Works through the queue in the background, one episode at a time (never blocks the app's main loop)."""
    if not _own_subs_q or VERIFY["running"] or any(t["state"] == "running" and t["kind"] == "ownsubs" for t in TASKS.values()):
        return
    for _ in range(20):                       # skip ones that have a reference by now (cheap look-ups only)
        if not _own_subs_q:
            return
        path, show, se, ep = _own_subs_q[0]
        if find_cached_sub(show, se, ep) or not os.path.exists(path):
            _own_subs_q.pop(0)
            continue
        break
    else:
        return
    path, show, se, ep = _own_subs_q.pop(0)

    def job(task):
        task["msg"] = "reading its own subtitles"
        lines = embedded_lines(path)
        src = "its own subtitles"
        if not lines or not _sane(" ".join(l["t"] for l in lines)):
            task["msg"] = "no subtitle track – listening to the whole episode once"
            lines, src = _listen_whole(path), "a full listen"
        if not lines or len(lines) < 20:
            task["msg"] = "couldn't get enough dialogue from it"
            return
        def ts(t):
            return f"{int(t // 3600):02d}:{int(t % 3600 // 60):02d}:{int(t % 60):02d},{int(t * 1000) % 1000:03d}"
        d = SUB_CACHE / show
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{show} - S{se:02d}E{ep:02d}.srt"
        if find_cached_sub(show, se, ep):
            return                              # one turned up meanwhile
        f.write_text("\n".join(f"{i}\n{ts(l['s'])} --> {ts(l['e'])}\n{l['t']}\n" for i, l in enumerate(lines, 1)))
        chown_tree(d)
        task["msg"] = f"saved ({len(lines)} lines, from {src})"
        tidy_note(f"{show} S{se:02d}E{ep:02d}: no subtitles online – saved a reference from {src}")
    start_task("ownsubs", f"{show} S{se:02d}E{ep:02d} – making a reference subtitle", job)


def subtitle_bits(path, duration, spots, length):
    """What transcribe_bits would hear, read from the file's own subtitles instead (None = listen)."""
    if not duration:
        return None
    first = embedded_lines(path, 0, 0)
    if first is None:
        return None
    win = max(length, 60)                       # reading is cheap: take more than the 30 s it would listen to
    bits = [" ".join(l["t"] for l in embedded_lines(path, duration * f, duration * f + win) or []) for f in spots]
    return bits if _sane(" ".join(bits)) else None


def transcribe_bits(path, duration, spots=(0.22, 0.48, 0.74), length=30):
    """Text heard in a few 30 s bits of the file - read from its own subtitles when it has them."""
    try:
        sb = subtitle_bits(path, duration, spots, length)
    except Exception as e:
        jlog("subtitles: falling back to listening", path, repr(e))
        sb = None
    if sb is not None:
        jlog("verify: read the file's own subtitles", Path(path).name)
        return sb
    model = whisper_model()
    out = []
    for frac in spots:
        start = max(0, duration * frac)
        wav = HLS_ROOT / f"verify-{uuid.uuid4().hex[:8]}.wav"
        HLS_ROOT.mkdir(parents=True, exist_ok=True)
        try:
            subprocess.run(["nice", "-n", "15", "ffmpeg", "-v", "error", "-y", "-ss", str(start), "-t", str(length), "-i", str(path),
                            "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)], check=True, timeout=180)
            # hand Whisper the samples ourselves: its own decoder (PyAV) changed its API and breaks on newer versions
            segs, _ = model.transcribe(_wav_samples(wav), language="en", beam_size=1, vad_filter=True, condition_on_previous_text=False)
            out.append(" ".join(x.text for x in segs))
        except subprocess.CalledProcessError as e:
            jlog("verify: ffmpeg couldn't cut the audio", path, e)
            VERIFY["last_error"] = f"ffmpeg couldn't read the audio ({e.returncode})"
            out.append("")
        except Exception as e:
            jlog("verify transcribe failed", path, repr(e))
            VERIFY["last_error"] = f"speech-to-text failed: {e}"
            out.append("")
        finally:
            wav.unlink(missing_ok=True)
    return out


def score_bits(bits, refs):
    """refs: {episode: set(trigrams)} -> {episode: share of heard trigrams found in that episode's subtitles}"""
    heard = [_trigrams(_words(b)) for b in bits]
    total = sum(len(h) for h in heard) or 1
    return {ep: sum(len(h & tri) for h in heard) / total for ep, tri in refs.items()}, total


def _tag(key, season):
    se, n = key
    return f"E{n:02d}" if se == season else f"S{se:02d}E{n:02d}"


def judge_episode(scores, label_keys, heard_n, season=None):
    """scores: {(season, episode): share}. label_keys: the (season, episode)s the file is named as."""
    if heard_n < 12:
        return "unsure", None, ("couldn't listen: " + VERIFY["last_error"]) if VERIFY.get("last_error") else "hardly any speech in the bits it listened to"
    if not scores:
        return "unsure", None, "no subtitles to compare with"
    season = season if season is not None else label_keys[0][0]
    best = max(scores, key=scores.get)
    bs = scores.get(best, 0)
    ls = max((scores.get(e, 0) for e in label_keys), default=0)
    if best in label_keys or (ls >= 0.18 and ls >= bs - 0.04):
        return ("ok" if ls >= 0.1 else "unsure"), best, f"{round(ls * 100)}% of the words heard match its subtitles"
    if bs >= 0.15 and bs >= ls + 0.08:
        return "wrong", best, f"sounds like {_tag(best, season)} ({round(bs * 100)}% match) – its own label only {round(ls * 100)}%"
    return "unsure", best, f"no clear match (label {round(ls * 100)}%, best {_tag(best, season)} {round(bs * 100)}%)"


class ShowRefs:
    """Reference subtitles for one show, keyed (season, episode). Fresh mode re-downloads each one once."""

    def __init__(self, name, year, meta, labelled, task, fresh=False):
        self.name, self.year, self.tmdb_id = name, year, meta.get("id")
        self.all_seasons = sorted(k for k, v in (meta.get("seasons") or {}).items() if v)
        self.labelled, self.task, self.fresh = labelled, task, fresh
        self.tri, self.eps, self.fresh_done = {}, {}, set()

    def season_eps(self, se):
        if se not in self.eps:
            try:
                self.eps[se] = [e["episode_number"] for e in tmdb(f"/tv/{self.tmdb_id}/season/{se}").get("episodes", [])] if self.tmdb_id else []
            except Exception:
                self.eps[se] = []
            self.eps[se] = sorted(set(self.eps[se]) | {n for (s2, n) in self.labelled if s2 == se})
        return self.eps[se]

    def _download(self, se, n, rank=0):
        if not self.tmdb_id or VERIFY.get("quota_hit"):
            return None
        try:
            time.sleep(1.2)
            src, _ = opensubs_fetch(self.tmdb_id, self.name, se, n, dir_name=clean_name(self.name), rank=rank)
            return src
        except urllib.error.HTTPError as e:
            fatal, msg = _os_error(e)
            VERIFY["subs_error"] = f"couldn't get subtitles: {msg}"
            if fatal:
                VERIFY["quota_hit"] = True   # stop downloading for this run; carry on with what's saved
            jlog("verify subs", self.name, se, n, msg)
        except Exception as e:
            jlog("verify subs", self.name, se, n, repr(e))
        return None

    @staticmethod
    def _read(src):
        try:
            return _trigrams(_words(" ".join(x["t"] for x in srt_parse(Path(src).read_text("utf-8", "replace")))))
        except OSError:
            return None

    def get(self, se, n, download=True):
        key = (se, n)
        if key in self.tri:
            return self.tri[key]
        src = None
        if download and self.fresh and key not in self.fresh_done:
            self.fresh_done.add(key)
            src = self._download(se, n)
            if src:
                self.fresh_ok = getattr(self, "fresh_ok", 0) + 1
        src = src or find_cached_sub(self.name, se, n)
        if not src and download:
            src = self._download(se, n)
        if not src and key in self.labelled:   # last resort: the subtitle Jellyfin saved next to that episode
            f = self.labelled[key]
            side = sorted(f.parent.glob(glob.escape(f.stem) + "*.srt"))
            src = side[0] if side else None
        self.tri[key] = self._read(src) if src else None
        self.task["msg"] = f"{self.name}: subtitles for {sum(1 for v in self.tri.values() if v)} episode(s)"
        return self.tri[key]

    def season(self, se):
        out = {(se, n): t for n in self.season_eps(se) if (t := self.get(se, n))}
        if self.tmdb_id and not VERIFY.get("quota_hit") and se not in getattr(self, "deduped", set()):
            self.deduped = getattr(self, "deduped", set()) | {se}
            tris = {n: t for (_, n), t in out.items()}
            fixed = fix_duplicate_subs(self.tmdb_id, self.name, se, tris, clean_name(self.name))
            for n in fixed:
                self.tri[(se, n)] = out[(se, n)] = tris[n]
            if fixed:
                self.task["msg"] = f"{self.name} S{se:02d}: replaced copied subtitles for E{', E'.join(map(str, fixed))}"
        return out

    def everything(self):
        out = {}
        for se in sorted(set(self.all_seasons) | {s2 for s2, _ in self.labelled}):
            out.update(self.season(se))
        return out

    def try_other_subtitle(self, se, n):
        """The saved subtitle for an episode can itself be wrong – fetch the next-best one and keep it if it fits."""
        src = self._download(se, n, rank=1)
        return (src, self._read(src)) if src else (None, None)


def _chapters(path):
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "chapter=start_time", "-of", "csv=p=0", str(path)],
                             capture_output=True, text=True, timeout=60).stdout
        return [float(x) for x in out.split() if x.strip()]
    except Exception:
        return []


def two_parter_cut(f, se, a, b, dur, show_name):
    """Where part 1 ends: estimated from part 1's subtitles (its last line) and part 2's (its length, counted back
    from the end), snapped to the nearest chapter mark. None when no chapter is close enough."""
    s1, s2 = find_cached_sub(show_name, se, a), find_cached_sub(show_name, se, b)
    if not s1 or not s2:
        return None
    try:
        l1 = srt_parse(Path(s1).read_text("utf-8", "replace"))
        l2 = srt_parse(Path(s2).read_text("utf-8", "replace"))
    except OSError:
        return None
    if not l1 or not l2:
        return None
    est1 = l1[-1]["e"] + 30                 # part 1's last line, plus a little for its end credits
    est2 = dur - (l2[-1]["e"] - l2[0]["s"]) - 60   # where part 2's dialogue would have to start, minus its opening
    est = (est1 + est2) / 2 if abs(est1 - est2) < 240 else est1
    chaps = [c for c in _chapters(f) if 0.3 * dur < c < 0.7 * dur]
    near = [c for c in chaps if abs(c - est) <= 240]
    if not near:
        jlog("two-parter", f.name, f"no chapter near {round(est)}s (chapters {[round(c) for c in chaps]}) – keeping it whole")
        return None
    return min(near, key=lambda c: abs(c - est))


def split_unmatched(path, show, year, season):
    """A two-part episode the matcher couldn't name (each half sounds like a different episode): find which two
    episodes it holds, cut it at the chapter between them and send both to Tdarr under their names."""
    src = safe_under(path, UNMATCHED, DONE_TV)
    se = int(season)
    show = clean_name(show)
    show_dir = f"{show} ({year})" if year else show

    def job(task):
        task["msg"] = "listening to both halves"
        meta = _tv_meta(show, year) or {}
        refs = ShowRefs(show, year, meta, {}, task)
        sref = refs.season(se)
        if not sref:
            raise RuntimeError("no subtitles for that season to compare with")
        dur = probe(str(src))["duration"] or 0
        bits = transcribe_bits(src, dur, spots=(0.12, 0.32, 0.62, 0.84))
        s1, n1 = score_bits(bits[:2], sref)
        s2, n2 = score_bits(bits[2:], sref)
        if n1 < 12 or n2 < 12:
            raise RuntimeError("couldn't hear enough dialogue in it")
        b1, b2 = max(s1, key=s1.get), max(s2, key=s2.get)
        if b1 == b2:
            raise RuntimeError(f"both halves sound like E{b1[1]:02d} – it's one long episode, name it with 🔍")
        if abs(b1[1] - b2[1]) != 1 or min(s1[b1], s2[b2]) < 0.12:
            raise RuntimeError(f"halves sound like E{b1[1]:02d} and E{b2[1]:02d} ({round(s1[b1]*100)}%/{round(s2[b2]*100)}%) – not a clear two-parter")
        a, b = sorted([b1[1], b2[1]])
        cut = two_parter_cut(src, se, a, b, dur, show)
        if cut is None:
            raise RuntimeError(f"it's E{a:02d} + E{b:02d}, but there's no chapter mark where part 1 ends – name it as one with 🔍")
        stage = STAGING / uuid.uuid4().hex[:8]
        stage.mkdir(parents=True, exist_ok=True)
        parts = []
        for n, (start, length) in ((a, (0, cut)), (b, (cut, dur - cut))):
            task["msg"] = f"cutting E{n:02d}"
            out = stage / f"{show} S{se:02d}E{n:02d}.mkv"
            r = subprocess.run(["nice", "-n", "15", "ffmpeg", "-v", "error", "-y", "-ss", str(start), "-i", str(src), "-map", "0",
                                "-c", "copy", "-t", str(length), "-map_chapters", "-1", str(out)], capture_output=True, timeout=3600)
            if r.returncode != 0:
                shutil.rmtree(stage, ignore_errors=True)
                raise RuntimeError("ffmpeg couldn't cut it: " + r.stderr.decode("utf-8", "replace")[-200:])
            parts.append((n, out))
        final_dir = READY / show_dir / f"Season {se:02d}"
        final_dir.mkdir(parents=True, exist_ok=True)
        sent = []
        for n, out in parts:
            final = final_dir / out.name
            have = (TVSHOWS / show_dir / f"Season {se:02d}").glob(f"*S{se:02d}E{n:02d}*")
            if final.exists() or any(have):
                keep = src.parent / f"{out.stem} (from two-parter, already have it).mkv"
                os.rename(out, keep)
                sent.append(f"E{n:02d} already in Jellyfin – left in Unmatched")
            else:
                land(out, final)
                sent.append(f"E{n:02d} → Tdarr")
        chown_tree(READY / show_dir)
        shutil.rmtree(stage, ignore_errors=True)
        move_to_trash([str(src)])
        record("organised", f"{show_dir} S{se:02d}E{a:02d} + E{b:02d}", f"two-parter {src.name} split at {hms_s(cut)}")
        task["msg"] = f"split at {hms_s(cut)}: " + ", ".join(sent)
        jlog("TWO-PARTER", src, task["msg"])
    return start_task("split", f"two-parter {src.name}", job)


def chapter_starts(path):
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "chapter=start_time", "-of", "default=nw=1:nk=1",
                              str(path)], capture_output=True, text=True, timeout=120).stdout.split()
        return sorted(float(x) for x in out if float(x) > 0)
    except Exception:
        return []


def _have_eps(show, se):
    """Episode numbers of one season already in Jellyfin or waiting in Tdarr's queue."""
    want, have = letters(show)[:10], set()
    for root in (TVSHOWS, READY):
        if not root.exists():
            continue
        for d in root.iterdir():
            if d.is_dir() and letters(d.name).startswith(want):
                for v in d.rglob("*"):
                    m = EP_RE.search(v.name)
                    if m and int(m.group(1)) == int(se) and v.suffix.lower() in VIDEO_EXT and "/_trash/" not in str(v):
                        a = int(m.group(2)); b = int(m.group(3)) if m.group(3) else a
                        have.update(range(a, b + 1))
    return have


def transcribe_words(path, start, length=25):
    """[(time in the file, word)] in one window - from the file's own subtitles (exact timings) when it has them,
    else heard with Whisper's word timings."""
    try:
        lines = embedded_lines(path, start, start + length)
    except Exception:
        lines = None
    if lines is not None and _sane(" ".join(l["t"] for l in embedded_lines(path, 0, start + 600) or [])):
        out = []
        for l in lines:
            lw = _words(l["t"])
            for k, w in enumerate(lw):
                out.append((l["s"] + (l["e"] - l["s"]) * k / max(1, len(lw)), w))
        return out
    model = whisper_model()
    wav = HLS_ROOT / f"cut-{uuid.uuid4().hex[:8]}.wav"
    HLS_ROOT.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(["nice", "-n", "15", "ffmpeg", "-v", "error", "-y", "-ss", str(start), "-t", str(length), "-i", str(path),
                        "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)], check=True, timeout=180)
        segs, _ = model.transcribe(_wav_samples(wav), language="en", beam_size=1, vad_filter=True,
                                   condition_on_previous_text=False, word_timestamps=True)
        out = []
        for sg in segs:
            for w in (sg.words or []):
                for ww in _words(w.word):
                    out.append((start + w.start, ww))
        return out
    except Exception as e:
        jlog("cut: couldn't listen", path, start, repr(e))
        return []
    finally:
        wav.unlink(missing_ok=True)


_SUB_JUNK = re.compile(r"subtitle|synced|sync by|corrected by|opensubtitles|www\.|\.com|\.org|addic7ed|caption", re.I)


def _sub_index(show, se, eps):
    """For each episode: its dialogue as (time, word), and a trigram -> [(episode, time)] index over all of them."""
    words, idx, span = {}, {}, {}
    for n in eps:
        f = find_cached_sub(show, se, n)
        if not f:
            continue
        try:
            lines = [l for l in srt_parse(Path(f).read_text("utf-8", "replace")) if not _SUB_JUNK.search(l["t"])]
        except OSError:
            continue
        if len(lines) < 20:
            continue
        ws = []
        for l in lines:
            lw = _words(l["t"])
            for k, w in enumerate(lw):
                ws.append((l["s"] + (l["e"] - l["s"]) * k / max(1, len(lw)), w))
        words[n] = ws
        span[n] = (lines[0]["s"], lines[-1]["e"])
        for k in range(len(ws) - 2):
            idx.setdefault(" ".join(w for _, w in ws[k:k + 3]), []).append((n, ws[k][0]))
    return words, idx, span


def find_episodes_in_playall(src, show, year, se, task):
    """Where each episode sits inside a play-all, worked out from dialogue: windows are heard every 75 s, every
    phrase is looked up in the episodes' subtitles, and per episode a line is fitted (play-all time = start +
    rate x subtitle time; rate 1, or the PAL/NTSC speed-up). Returns {episode: {start, rate, first, last, windows, resid}}."""
    meta = _tv_meta(show, year) or {}
    refs = ShowRefs(show, year, meta, {}, task)
    eps = refs.season_eps(se)
    for n in eps:
        refs.get(se, n)              # downloads any subtitles not saved yet
    words, idx, span = _sub_index(show, se, eps)
    if len(words) < max(2, 0.6 * len(eps)):
        raise RuntimeError(f"only have subtitles for {len(words)} of {len(eps)} episodes of season {se} – can't line them up")
    dur = probe(str(src))["duration"] or 0
    starts = [t for t in range(5, int(dur) - 10, 75)]
    hits = {}         # episode -> [(play time, subtitle time, window)]
    for i, w0 in enumerate(starts):
        task["progress"] = int(70 * i / max(1, len(starts)))
        task["msg"] = f"listening through the play-all ({hms_s(w0)} of {hms_s(dur)})"
        heard = transcribe_words(src, w0)
        votes = {}
        for k in range(len(heard) - 2):
            key = " ".join(w for _, w in heard[k:k + 3])
            for n, ts in idx.get(key, [])[:20]:
                off = heard[k][0] - ts
                votes.setdefault((n, round(off / 4)), []).append((heard[k][0], ts))
        if not votes:
            continue
        ranked = sorted(votes.items(), key=lambda kv: -len(kv[1]))
        (n, _), pairs = ranked[0]
        rival = next((len(v) for (m, _), v in ranked[1:] if m != n), 0)
        if len(pairs) >= 4 and len(pairs) >= 2 * rival:
            hits.setdefault(n, []).extend((a, b, w0) for a, b in pairs)
    found = {}
    for n, pairs in hits.items():
        wins = sorted({w for _, _, w in pairs})
        if len(wins) < 2 or wins[-1] - wins[0] < 60:
            continue
        best = None
        for rate in (1.0, 25 / 23.976, 23.976 / 25):
            offs = sorted(a - rate * b for a, b, _ in pairs)
            med = offs[len(offs) // 2]
            resid = sorted(abs(o - med) for o in offs)[len(offs) // 2]
            if best is None or resid < best[2]:
                best = (rate, med, resid)
        rate, start, resid = best
        if resid > 2.5:
            continue
        f, l = span[n]
        found[n] = {"start": start, "rate": rate, "first": start + rate * f, "last": start + rate * l,
                    "windows": len(wins), "resid": round(resid, 2)}
    return found, dur, eps


def _boundary(chaps, lo, hi, want):
    """Where one episode hands over to the next: inside the dialogue gap [lo, hi], at a chapter mark if one sits
    within 15 s of where the next episode's own timeline starts (want), else at that point itself.
    (A chapter at the end credits is NOT taken - that's what made the old cuts start with the last episode's credits.)"""
    near = [c for c in chaps if lo <= c <= hi and abs(c - want) <= 15]
    if near:
        return min(near, key=lambda c: abs(c - want))
    return min(max(want, lo), hi)


def cut_playall_checked(path, show, year, season, auto=False):
    """✂ Cut the episodes you don't have yet out of a play-all - only where the dialogue proves the cut is right:
    every line of the episode inside its piece, none of its neighbours' lines, a cut between the two, and the
    piece then heard again and matched to that episode. Pieces are named '<show> SxxEyy - from play-all' and go
    to Tdarr. The play-all itself stays in Unmatched, with a note of what was cut and what wasn't."""
    src = safe_under(path, UNMATCHED, DONE_TV)
    se = int(season)
    show = clean_name(show)
    show_dir = f"{show} ({year})" if year else show
    note = src.parent / ".playall-cut.json"
    with _verify_lock:
        if VERIFY["running"]:
            raise RuntimeError("an episode check is running – try again when it's done")
        VERIFY["running"] = True

    def job(task):
        try:
            found, dur, eps = find_episodes_in_playall(src, show, year, se, task)
            have = _have_eps(show, se)
            order = sorted(found, key=lambda n: found[n]["start"])
            chaps = chapter_starts(src)
            lens = sorted(found[n]["last"] - found[n]["first"] for n in order)
            typical = lens[len(lens) // 2] if lens else 0
            cut, unsure, skipped = [], [], []
            for i, n in enumerate(order):
                x = found[n]
                prev_end = found[order[i - 1]]["last"] if i else 0.0
                nxt = found[order[i + 1]] if i + 1 < len(order) else None
                tag = f"E{n:02d}"
                if n in have:
                    skipped.append(f"{tag}: already have it")
                    continue
                # where it starts: a chapter between the previous episode's last line and this one's first line,
                # nearest to where this episode's own timeline begins; no chapter there = the dialogue gap itself
                lo, hi = prev_end + 1, x["first"] - 0.5
                if hi <= lo:
                    unsure.append(f"{tag}: no gap between it and the episode before")
                    continue
                a = _boundary(chaps, lo, hi, x["start"])
                if nxt:
                    lo2, hi2 = x["last"] + 0.5, nxt["first"] - 1
                    if hi2 <= lo2:
                        unsure.append(f"{tag}: no gap between it and the next episode")
                        continue
                    b = _boundary(chaps, lo2, hi2, nxt["start"])
                elif i == len(order) - 1 and x["last"] < dur - 2:
                    b = dur
                else:
                    unsure.append(f"{tag}: can't tell where it ends")
                    continue
                if typical and not (0.8 * typical <= b - a <= 1.6 * typical + 120):
                    unsure.append(f"{tag}: piece would be {hms_s(b - a)} – doesn't look like one episode")
                    continue
                cut.append((n, a, b))
            # cut, then listen to each piece again before it's named
            stage = STAGING / uuid.uuid4().hex[:8]
            stage.mkdir(parents=True, exist_ok=True)
            refs = ShowRefs(show, year, _tv_meta(show, year) or {}, {}, task).season(se)
            final_dir = READY / show_dir / f"Season {se:02d}"
            done = []
            for k, (n, a, b) in enumerate(cut):
                task["progress"] = 75 + int(25 * k / max(1, len(cut)))
                task["msg"] = f"cutting and checking E{n:02d}"
                out = stage / f"{show} S{se:02d}E{n:02d} - from play-all.mkv"
                r = subprocess.run(["nice", "-n", "15", "ffmpeg", "-v", "error", "-y", "-ss", str(a), "-i", str(src), "-map", "0",
                                    "-c", "copy", "-t", str(b - a), "-map_chapters", "-1", str(out)], capture_output=True, timeout=3600)
                if r.returncode != 0 or not out.exists():
                    unsure.append(f"E{n:02d}: ffmpeg couldn't cut it")
                    continue
                d2 = probe(str(out))["duration"] or 0
                sc, heard_n = score_bits(transcribe_bits(out, d2, spots=(0.03, 0.5, 0.9), length=25), refs)
                best = max(sc, key=sc.get) if sc else None
                runner = sorted(sc.values())[-2] if len(sc) > 1 else 0
                if heard_n < 12 or best != (se, n) or sc[best] < 0.15 or sc[best] < runner + 0.05:
                    out.unlink(missing_ok=True)
                    unsure.append(f"E{n:02d}: the cut piece didn't check out when heard again")
                    continue
                final_dir.mkdir(parents=True, exist_ok=True)
                dst = final_dir / out.name
                if dst.exists():
                    out.unlink(missing_ok=True)
                    skipped.append(f"E{n:02d}: already waiting in Tdarr's queue")
                    continue
                land(out, dst)
                done.append({"episode": n, "from": hms_s(a), "to": hms_s(b), "match": round(sc[best] * 100)})
            shutil.rmtree(stage, ignore_errors=True)
            if done:
                chown_tree(READY / show_dir)
            missing_here = [n for n in eps if n not in found and n not in have]
            res = {"t": now(), "file": src.name, "cut": done, "unsure": unsure, "skipped": skipped,
                   "not_found": missing_here if len(found) else [], "found": sorted(found)}
            note.write_text(json.dumps(res))
            (src.parent / ".cutme.json").unlink(missing_ok=True)
            msg = (f"cut out and checked {', '.join('E%02d' % d['episode'] for d in done) or 'nothing'}"
                   + (f"; not sure about {len(unsure)}" if unsure else "") + " – the play-all stays in Unmatched")
            task["msg"] = msg
            record("organised", f"{show_dir} S{se:02d}: play-all", msg)
            if done or unsure:
                notify("info", f"✂ {show} S{se:02d} play-all: {msg}")
            _shows["t"] = 0
        except Exception as e:
            note.write_text(json.dumps({"t": now(), "file": src.name, "error": str(e), "cut": [], "unsure": [], "skipped": []}))
            (src.parent / ".cutme.json").unlink(missing_ok=True)      # don't retry by itself; the ✂ button can
            raise
        finally:
            VERIFY["running"] = False
    return start_task("split", f"{src.name} – cutting checked episodes", job)


# ------------------------------------------------------------------ ✂ cut by hand: you pick where each episode is
def playall_info(path, show, year, season):
    """What the cut-by-hand page needs: length, chapter marks, TMDb's episodes for the season and which ones you
    already have (in Jellyfin or waiting in Tdarr's queue)."""
    src = safe_under(path, UNMATCHED, DONE_TV)
    se = int(season)
    eps = []
    meta = _tv_meta(clean_name(show), year) or {}
    if meta.get("id"):
        try:
            r = tmdb(f"/tv/{meta['id']}/season/{se}")
            eps = [{"episode": e["episode_number"], "name": e.get("name"), "runtime": e.get("runtime")}
                   for e in r.get("episodes", [])]
        except Exception as e:
            jlog("cut by hand: TMDb season lookup failed", show, se, repr(e))
    return {"duration": probe(str(src))["duration"] or 0, "chapters": chapter_starts(src),
            "have": sorted(_have_eps(clean_name(show), se)), "episodes": eps}


def cut_playall_manual(path, show, year, season, pieces):
    """✂ Cut by hand: cut each piece you marked (start/end in seconds) out of the play-all with a straight copy - no
    re-encode, so it takes seconds - and send it to Tdarr as '<show> SxxEyy - from play-all'. The play-all stays."""
    src = safe_under(path, UNMATCHED, DONE_TV)
    se = int(season)
    show = clean_name(show)
    if not show:
        raise ValueError("the show's name is needed")
    show_dir = f"{show} ({year})" if year else show
    dur = probe(str(src))["duration"] or 0
    if not isinstance(pieces, list) or not 1 <= len(pieces) <= 40:
        raise ValueError("mark between 1 and 40 pieces")
    have, plan, used = _have_eps(show, se), [], set()
    for k, x in enumerate(pieces, 1):
        try:
            a, b, n = float(x["start"]), float(x["end"]), int(x["episode"])
            n2 = int(x["to"]) if x.get("to") not in (None, "", 0, "0") else n
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"piece {k}: needs an episode, a start and an end")
        if not 1 <= n <= n2 <= 999 or n2 - n > 3:
            raise ValueError(f"piece {k}: episode number isn't right")
        if not (0 <= a < b <= dur + 1):
            raise ValueError(f"piece {k}: the end has to be after the start, inside the play-all ({hms_s(dur)})")
        if b - a < 30:
            raise ValueError(f"piece {k}: only {b - a:.0f} s long – that's not an episode")
        nums = set(range(n, n2 + 1))
        if nums & used:
            raise ValueError(f"piece {k}: E{n:02d} is marked twice")
        if nums & have:
            raise ValueError(f"piece {k}: E{min(nums & have):02d} is already in your library or Tdarr's queue – "
                             "remove that copy first if this one is the better one")
        used |= nums
        tag = f"E{n:02d}" + (f"-E{n2:02d}" if n2 != n else "")
        plan.append((tag, a, min(b, dur)))

    def job(task):
        stage = STAGING / uuid.uuid4().hex[:8]
        stage.mkdir(parents=True, exist_ok=True)
        final_dir = READY / show_dir / f"Season {se:02d}"
        done, failed = [], []
        try:
            for k, (tag, a, b) in enumerate(plan):
                task["progress"] = int(100 * k / len(plan))
                task["msg"] = f"cutting {tag}"
                out = stage / f"{show} S{se:02d}{tag} - from play-all.mkv"
                r = subprocess.run(["nice", "-n", "15", "ffmpeg", "-v", "error", "-y", "-ss", f"{a:.3f}", "-i", str(src),
                                    "-map", "0", "-c", "copy", "-t", f"{b - a:.3f}", "-map_chapters", "-1", str(out)],
                                   capture_output=True, text=True, timeout=3600)
                got = probe(str(out))["duration"] if out.exists() else 0
                if r.returncode != 0 or not got or abs(got - (b - a)) > 10:
                    out.unlink(missing_ok=True)
                    failed.append(f"{tag}: ffmpeg couldn't cut it ({(r.stderr or '').strip()[:120] or 'wrong length'})")
                    continue
                final_dir.mkdir(parents=True, exist_ok=True)
                dst = final_dir / out.name
                if dst.exists():
                    out.unlink(missing_ok=True)
                    failed.append(f"{tag}: already waiting in Tdarr's queue")
                    continue
                land(out, dst)
                done.append({"episode": tag, "from": hms_s(a), "to": hms_s(b)})
            if done:
                chown_tree(READY / show_dir)
            note = src.parent / ".playall-manual.json"
            try:
                old = json.loads(note.read_text()) if note.exists() else []
            except Exception:
                old = []
            note.write_text(json.dumps(old + [{"t": now(), "file": src.name, "cut": done, "failed": failed}]))
            msg = f"cut by hand: {', '.join(d['episode'] for d in done) or 'nothing'}" + (f"; {len(failed)} failed" if failed else "")
            record("organised", f"{show_dir} S{se:02d}: play-all", msg)
            task["msg"] = msg + " – sent to Tdarr, the play-all stays in Unmatched"
            _shows["t"] = 0
            if failed and not done:
                raise RuntimeError("; ".join(failed))
        finally:
            shutil.rmtree(stage, ignore_errors=True)
    return start_task("split", f"{src.name} – cutting {len(plan)} piece(s) by hand", job)


def season_status(show, year, se):
    """Which episodes of a season (per TMDb, aired ones) are NOT in your Jellyfin library yet, and which ones there
    the episode check flagged as mislabelled. Episodes still in Tdarr's queue don't count - not 'in the library' yet."""
    meta = _tv_meta(show, year) or {}
    if not meta.get("id"):
        return None
    try:
        sd = tmdb(f"/tv/{meta['id']}/season/{int(se)}")
    except Exception:
        return None
    today = time.strftime("%Y-%m-%d")
    eps = [e["episode_number"] for e in sd.get("episodes", []) if (e.get("air_date") or "0") <= today]
    want, have = letters(show)[:10], set()
    dirs = [d for d in TVSHOWS.iterdir() if d.is_dir() and letters(d.name).startswith(want)] if TVSHOWS.exists() else []
    for d in dirs:
        for v in d.rglob("*"):
            m = EP_RE.search(v.name)
            if m and int(m.group(1)) == int(se) and v.suffix.lower() in VIDEO_EXT and "/_trash/" not in str(v):
                a = int(m.group(2)); b = int(m.group(3)) if m.group(3) else a
                have.update(range(a, b + 1))
    wrong = []
    try:
        con = verify_db()
        for d in dirs:
            wrong += [r[0] for r in con.execute("SELECT episode FROM verify WHERE show=? AND season=? AND verdict='wrong'", (d.name, int(se)))]
        con.close()
    except Exception:
        pass
    return {"episodes": eps, "missing": [n for n in eps if n not in have], "wrong": wrong}


_pa_busy = {}    # show letters -> last time something of that show was still on its way through the pipeline


def show_in_pipeline(show):
    """Is anything of this show still being ripped, waiting for the organiser, being matched or waiting for Tdarr?"""
    want = letters(show)[:10]
    if not want:
        return False
    for root in (RAW, DONE_TV, WORK, READY):
        if not root.exists():
            continue
        try:
            for d in root.iterdir():
                if letters(d.name).startswith(want):
                    _pa_busy[want] = now()
                    return True
        except OSError:
            pass
    return False


def playall_state(d):
    """A play-all in Unmatched only needs you once the disc it came from is fully through the pipeline AND its season
    is still missing an episode (or one is flagged mislabelled). Returns None if d isn't a play-all, else
    {"needs_you": bool, "why": str}."""
    notes = [d / n for n in (".playall.json", ".playall-cut.json", ".cutme.json") if (d / n).exists()]
    if not notes and not d.name.lower().endswith("(play all)"):
        return None
    if (d / ".cutme.json").exists():
        return {"needs_you": False, "why": "waiting for the app to listen through it and cut out what's missing"}
    try:
        keep = json.loads((d / ".playall.json").read_text()).get("keep")
    except Exception:
        keep = None
    show = (keep or {}).get("show") or parse_folder_guess(d.name).get("show") or d.name
    if show_in_pipeline(show):
        return {"needs_you": False, "why": "the rest of this disc is still on its way through the pipeline"}
    if not keep or keep.get("checked", 0) < _pa_busy.get(letters(show)[:10], 0):
        return {"needs_you": False, "why": "disc done – checking the season against your library (within the hour)"}
    miss, wrong = keep.get("missing") or [], keep.get("wrong") or []
    if not miss and not wrong:
        return {"needs_you": False, "why": "season complete – it goes to the trash on the next check"}
    bits = ([f"E{', E'.join(f'{n:02d}' for n in miss[:8])}{' …' if len(miss) > 8 else ''} still missing"] if miss else []) + \
           ([f"{len(wrong)} episode(s) flagged mislabelled"] if wrong else [])
    return {"needs_you": True, "why": f"disc fully processed, season {keep.get('season')}: " + " · ".join(bits)}


def playall_keep_watch():
    """Play-alls stay in Unmatched (so you can cut an episode out of one later) until their whole season is in your
    library with nothing flagged as mislabelled - then they go to the trash (restorable there for your trash days)."""
    if not UNMATCHED.exists() or any(t["state"] == "running" and t["kind"] == "split" for t in TASKS.values()):
        return
    for d in [x for x in UNMATCHED.iterdir() if x.is_dir()]:
        notes = [d / n for n in (".playall.json", ".playall-cut.json") if (d / n).exists()]
        if not notes and not d.name.lower().endswith("(play all)"):
            continue
        if (d / ".cutme.json").exists():
            continue                                  # the cutter hasn't had it yet
        info = {}
        for n in notes:
            try:
                info.update(json.loads(n.read_text()))
            except Exception:
                pass
        g = parse_folder_guess(info.get("show_dir") or d.name)
        se = info.get("season") or g.get("season")
        if not se:
            continue
        if show_in_pipeline(g["show"]):
            continue                                  # rest of the disc still coming: judge it when that's done
        st = season_status(g["show"], g["year"], se)
        if not st or not st["episodes"]:
            continue
        keep = {"show": g["show"], "season": int(se), "missing": st["missing"], "wrong": st["wrong"], "checked": now()}
        try:
            (d / ".playall.json").write_text(json.dumps({**info, "keep": keep}))
        except OSError:
            pass
        pst = playall_state(d) or {}
        notify_once(f"playall:{d.name}", f"📼 {g['show']} – {pst.get('why', '')}. The play-all in Unmatched may have it – "
                    f"open Unmatched in the app", active=bool(pst.get("needs_you")))
        if st["missing"] or st["wrong"]:
            continue
        moved, errs = move_to_trash([str(d)])
        if moved:
            tidy_note(f"{g['show']} season {se} is complete in your library – binned its play-all ({d.name}); "
                      f"it can be restored from Cleanup → Trash for {setting('trash_days')} days")
            record("trashed", f"{d.name}: play-all", f"season {se} complete in the library")


def playall_cut_watch():
    """The organiser leaves a .cutme.json next to a play-all that holds episodes the disc didn't have on their own."""
    if VERIFY["running"] or not UNMATCHED.exists() or any(t["state"] == "running" and t["kind"] == "split" for t in TASKS.values()):
        return
    for req in UNMATCHED.glob("*/.cutme.json"):
        try:
            r = json.loads(req.read_text())
            pa = req.parent / r["file"]
            if not pa.exists():
                req.unlink(missing_ok=True)
                continue
            g = parse_folder_guess(r.get("show_dir") or req.parent.name)
            cut_playall_checked(str(pa), g["show"], g["year"], r.get("season", g["season"]), auto=True)
            return
        except Exception as e:
            jlog("play-all cut request failed", req, repr(e))
            req.rename(req.with_name(".cutme.failed.json"))


def split_playall(path, show, year, season):
    """A disc whose episodes only come as one long play-all title: cut it into episodes at its chapter marks
    (how many from TMDb's episode length) and send the parts to the matcher, which names them by their dialogue."""
    src = safe_under(path, UNMATCHED, DONE_TV)
    se = int(season)
    show = clean_name(show)

    def job(task):
        task["msg"] = "working out the episodes"
        dur = probe(str(src))["duration"] or 0
        meta = _tv_meta(show, year) or {}
        if not meta.get("id"):
            raise RuntimeError(f"couldn't find {show} on TMDb")
        rts = sorted(e.get("runtime") or 0 for e in tmdb(f"/tv/{meta['id']}/season/{se}").get("episodes", []))
        rts = [r for r in rts if r > 0]
        if not rts:
            raise RuntimeError("TMDb doesn't list episode lengths for that season")
        ep = rts[len(rts) // 2] * 60
        n = round(dur / ep)
        if n < 2:
            raise RuntimeError(f"it's {hms_s(dur)} long and the episodes run ~{ep // 60:.0f} min – that's one episode, name it instead")
        chaps = chapter_starts(src)
        cuts, last = [], 0.0
        for k in range(1, n):
            want = k * dur / n
            near = [c for c in chaps if abs(c - want) <= 0.15 * (dur / n) and c > last + 0.5 * (dur / n)]
            if not near:
                raise RuntimeError(f"no chapter mark near {hms_s(want)} where episode {k} should end – can't cut it safely")
            last = min(near, key=lambda c: abs(c - want))
            cuts.append(last)
        bounds = [0.0] + cuts + [dur]
        name = f"{show} S{se:02d}" + (f" ({year})" if year else "")
        target = DONE_TV / name
        if target.exists():
            target = DONE_TV / f"{name} {time.strftime('%H%M%S')}"
        stage = STAGING / uuid.uuid4().hex[:8] / target.name
        stage.mkdir(parents=True, exist_ok=True)
        for i in range(n):
            task["msg"] = f"cutting episode {i + 1} of {n}"
            task["progress"] = int(90 * i / n)
            out = stage / f"part_{i + 1:02d}.mkv"
            r = subprocess.run(["nice", "-n", "15", "ffmpeg", "-v", "error", "-y", "-ss", str(bounds[i]), "-i", str(src), "-map", "0",
                                "-c", "copy", "-t", str(bounds[i + 1] - bounds[i]), "-map_chapters", "-1", str(out)],
                               capture_output=True, timeout=3600)
            if r.returncode != 0:
                shutil.rmtree(stage.parent, ignore_errors=True)
                raise RuntimeError("ffmpeg couldn't cut it: " + r.stderr.decode("utf-8", "replace")[-200:])
        chown_tree(stage)
        os.rename(stage, target)              # lands in the matcher's inbox in one go
        shutil.rmtree(stage.parent, ignore_errors=True)
        move_to_trash([str(src)])
        remove_if_empty(src.parent)
        record("organised", f"{name}: play-all cut into {n} episodes",
               f"{src.name} cut at " + ", ".join(hms_s(c) for c in cuts))
        task["msg"] = f"cut into {n} episodes at " + ", ".join(hms_s(c) for c in cuts) + " – the matcher names them next"
        jlog("PLAY-ALL SPLIT", src, task["msg"])
    return start_task("split", f"play-all {src.name}", job)


def split_two_parter(f, se, a, b, dur, show_name, show_dir):
    """Cut a two-part episode into its two episodes at the chapter where part 1 ends.
    Part 1's end is estimated from its subtitles (last line) and from part 2's length (its subtitles, counted back
    from the end); the cut goes on the chapter mark closest to that. No suitable chapter = don't cut."""
    cut = two_parter_cut(f, se, a, b, dur, show_name)
    if cut is None:
        return None
    tag = EP_RE.search(f.name).group(0)
    outs = []
    for n, (start, length) in ((a, (0, cut)), (b, (cut, dur - cut))):
        dst = f.with_name(f.name.replace(tag, f"S{se:02d}E{n:02d}", 1))
        if dst.exists() and dst != f:
            return None
        tmp = dst.with_name("." + dst.name + ".part")
        cmd = ["nice", "-n", "15", "ffmpeg", "-v", "error", "-y", "-ss", str(start), "-i", str(f), "-map", "0", "-c", "copy",
               "-t", str(length), "-map_chapters", "-1", "-f", "matroska", str(tmp)]
        r = subprocess.run(cmd, capture_output=True, timeout=3600)
        if r.returncode != 0 or not tmp.exists():
            tmp.unlink(missing_ok=True)
            for _, t2 in outs:
                t2.unlink(missing_ok=True)
            jlog("two-parter cut failed", f.name, r.stderr[-300:])
            return None
        outs.append((dst, tmp))
    # the original (and its subtitles, which cover both parts) go to the library trash first - part 1 may reuse its name
    group = [f] + [g for g in f.parent.iterdir() if g != f and g.name.startswith(f.stem + ".")]
    moved, errs = move_to_trash([str(g) for g in group])
    if f.exists():
        for _, tmp in outs:
            tmp.unlink(missing_ok=True)
        jlog("two-parter: couldn't move the original to trash", f.name, errs)
        return None
    for dst, tmp in outs:
        os.rename(tmp, dst)
    chown_tree(f.parent)
    record("renamed", f"{show_dir.name}/{f.parent.name}/{outs[0][0].name} + {outs[1][0].name}",
           f"split two-part episode {f.name} at {hms_s(cut)}")
    _jf["pending"] = True
    con = verify_db()
    con.execute("DELETE FROM verify WHERE path=?", (str(f),))
    for (dst, _), n in zip(outs, (a, b)):
        _save_verify(con, dst, show_dir.name, se, [(se, n)], "ok", (se, n), 1, 1,
                     f"split from the two-part {tag} at {hms_s(cut)}")
    con.commit()
    con.close()
    return outs[0][0], (se, [(se, a)], "ok", (se, a), 1, 1, f"split from the two-part {tag} at {hms_s(cut)}", {})


def hms_s(t):
    t = int(t)
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}"


def check_double(f, se, label, dur, refs, labelled, show_dir):
    """Listen to each half separately. If the halves are two neighbouring episodes and the file is named as one
    of them, rename it to the multi-episode form Jellyfin understands (S08E23-E24). Returns (path, result row)."""
    season_refs = refs.season(se)
    if not season_refs:
        return None
    bits = transcribe_bits(f, dur, spots=(0.12, 0.32, 0.62, 0.84))
    jlog("verify (long)", f.name, "heard:", " | ".join(x[:50] for x in bits))
    s1, n1 = score_bits(bits[:2], season_refs)
    s2, n2 = score_bits(bits[2:], season_refs)
    if n1 < 12 or n2 < 12 or not s1 or not s2:
        return None
    b1, b2 = max(s1, key=s1.get), max(s2, key=s2.get)
    if b1 == b2 or abs(b1[1] - b2[1]) != 1 or s1[b1] < 0.15 or s2[b2] < 0.15:
        return None              # not two neighbouring episodes – judge it the normal way
    lo, hi = sorted([b1, b2])
    pair = [lo, hi]
    if label[0] not in pair:
        return f, (se, label, "wrong", lo, 0, s1[b1], f"holds two episodes, E{lo[1]:02d} and E{hi[1]:02d} – not E{label[0][1]:02d}", s1)
    other = next((k for k in pair if k != label[0]), None)
    if other in labelled and labelled[other] != f:
        return f, (se, label, "unsure", other, s1[b1], s2[b2],
                   f"holds E{lo[1]:02d} and E{hi[1]:02d}, but E{other[1]:02d} is also its own file – one of them is a duplicate", s1)
    if str(f) in {_tdarr_to_local(b) for b in busy_paths()}:
        return None
    if setting("split_two_parters"):
        res = split_two_parter(f, se, lo[1], hi[1], dur, refs.name, show_dir)
        if res:
            return res
    tag = EP_RE.search(f.name).group(0)
    new_tag = f"S{se:02d}E{lo[1]:02d}-E{hi[1]:02d}"
    moves = [(g, g.with_name(g.name.replace(tag, new_tag, 1))) for g in f.parent.iterdir() if g.name.startswith(f.stem)]
    if any(b.exists() for _, b in moves):
        return None
    for a2, b2_ in moves:
        os.rename(a2, b2_)
    new_f = next(b2_ for a2, b2_ in moves if a2 == f)
    record("renamed", f"{show_dir.name}/{f.parent.name}/{new_f.name}", f"was {f.name} – two-part episode")
    _jf["pending"] = True
    return new_f, (se, pair, "ok", label[0], min(s1[b1], s2[b2]), max(s1[b1], s2[b2]),
                   f"two-part episode – first half is E{lo[1]:02d}, second half E{hi[1]:02d}; renamed to {new_tag}", {})


def _save_verify(con, f, show, se, label, verdict, best, ls, bs, detail):
    if verdict == "ok" and len(label) == 1:
        queue_own_subs(f, show, se, label[0][1])
    con.execute("INSERT OR REPLACE INTO verify(path, show, season, episode, verdict, best, best_season, score, best_score, detail, ts, mtime) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (str(f), show, se, "-".join(str(n) for _, n in label), verdict, best[1] if best else None,
                 best[0] if best else None, ls, bs, detail, now(), f.stat().st_mtime))


def verify_show(show_dir, task, only_new=False, idx=0, n_shows=1, full=False):
    m = FOLDER_RE.match(show_dir.name)
    name, year = (m.group("name"), m.group("year")) if m else (show_dir.name, "")
    meta = _tv_meta(name, year) or {}
    files = []
    for f in show_dir.rglob("*"):
        if f.suffix.lower() not in VIDEO_EXT or "/_trash/" in str(f):
            continue
        if any(_is_extras_dir(p) for p in f.relative_to(show_dir).parts[:-1]):
            continue
        if EP_RE.search(f.name):
            files.append(f)
    files.sort(key=lambda f: (_ep_of(f), f.name))
    labelled = {}
    for f in files:
        e = EP_RE.search(f.name)
        a = int(e.group(2)); b = int(e.group(3)) if e.group(3) else a
        for n in range(a, max(a, b) + 1):
            labelled.setdefault((int(e.group(1)), n), f)
    con = verify_db()
    # "done" = settled answers. Unsure results caused by a failure (couldn't listen / no subtitles) or older than a
    # week get another go, so the nightly run keeps working through the whole library by itself.
    done = {r[0]: r[1] for r in con.execute(
        "SELECT path, mtime FROM verify WHERE verdict!='unsure' OR (ts > ? AND detail NOT LIKE 'couldn%' AND detail NOT LIKE 'no subtitles%' AND detail NOT LIKE 'moved automatically%')",
        (now() - 7 * 86400,))}
    confirmed = {r[0]: r[1] for r in con.execute("SELECT path, mtime FROM verify WHERE verdict='ok'")}
    con.close()
    refs = ShowRefs(name, year, meta, labelled, task, fresh=full)
    lens_cache = {}

    def season_len(se):
        """Typical episode length in this season (median of the files, in seconds)."""
        if se not in lens_cache:
            ds = sorted(d for g in files if _ep_of(g)[0] == se and (d := probe(str(g))["duration"] or 0) > 0)
            lens_cache[se] = ds[len(ds) // 2] if len(ds) >= 3 else 0
        return lens_cache[se]
    counts = {"ok": 0, "wrong": 0, "unsure": 0, "why": {}, "kept": 0}
    results = {}
    for k, f in enumerate(files, 1):
        is_green = confirmed.get(str(f)) == f.stat().st_mtime
        if is_green and not full:
            counts["kept"] += 1      # confirmed stays confirmed until the file changes
            continue
        if not full and only_new and done.get(str(f)) == f.stat().st_mtime:
            continue
        task["progress"] = int(100 * (idx + k / max(1, len(files))) / n_shows)
        task["msg"] = f"listening to {f.name}"
        e = EP_RE.search(f.name)
        se = int(e.group(1)); a = int(e.group(2)); b = int(e.group(3)) if e.group(3) else a
        label = [(se, n) for n in range(a, max(a, b) + 1)]
        VERIFY["last_error"] = None
        dur = probe(str(f))["duration"] or 0
        med = season_len(se)
        if med and dur > 2.8 * med:
            # a play-all named as an episode: several episodes in one file, so listening can't settle it
            key = "play-all (not checked)"
            counts["why"][key] = counts["why"].get(key, 0) + 1
            jlog("verify: skipping play-all", f.name, f"({dur / 60:.0f} min vs ~{med / 60:.0f} min episodes)")
            continue
        if (not is_green or full) and len(label) == 1 and med and dur >= 1.6 * med:
            # twice as long as its season's episodes: maybe a two-part episode ripped as one title (e.g. S08E23 + E24)
            res = check_double(f, se, label, dur, refs, labelled, show_dir)
            if res:
                new_f, row = res
                results[new_f] = row
                if new_f != f:
                    labelled.update({k2: new_f for k2 in row[1]})
                continue
        bits = transcribe_bits(f, dur)
        jlog("verify", f.name, "heard:", " | ".join(x[:60] for x in bits))
        if is_green:
            # full re-scan of a confirmed episode: just make sure it still matches the subtitles already saved for it
            own = {k2: t for k2 in label if (t := refs.get(*k2, download=False))}
            sc, heard_n = score_bits(bits, own)
            ls = max(sc.values(), default=0)
            if heard_n < 12 or not own or ls >= 0.1:
                verdict, best, detail = "ok", label[0], f"still confirmed ({round(ls * 100)}% match)" if own and heard_n >= 12 else "still confirmed"
            else:
                verdict, best, detail = "unsure", label[0], f"was confirmed, but only {round(ls * 100)}% matches its saved subtitles now"
            results[f] = (se, label, verdict, best, ls, ls, detail, sc)
        else:
            season_refs = refs.season(se)
            if not season_refs:
                d = VERIFY.get("subs_error") or "no subtitles found for this season"
                results[f] = (se, label, "unsure", None, 0, 0, d, {})
            else:
                sc, heard_n = score_bits(bits, season_refs)
                verdict, best, detail = judge_episode(sc, label, heard_n, se)
                ls = max((sc.get(x, 0) for x in label), default=0)
                if verdict != "ok" and heard_n >= 12 and ls < 0.15:
                    # 1) maybe the subtitle saved for its own number is the wrong one
                    src, alt = refs.try_other_subtitle(*label[0])
                    if alt:
                        alt_sc, _ = score_bits(bits, {label[0]: alt})
                        if alt_sc[label[0]] >= max(0.18, sc.get(best, 0) - 0.04):
                            shutil.copyfile(src, SUB_CACHE / clean_name(name) / f"{clean_name(name)} - S{se:02d}E{label[0][1]:02d}.srt")
                            refs.tri[label[0]] = alt
                            sc[label[0]] = alt_sc[label[0]]
                            verdict, best, detail = "ok", label[0], f"{round(alt_sc[label[0]] * 100)}% match (the first subtitle for it was for another episode)"
                if verdict != "ok" and heard_n >= 12 and (full or verdict == "wrong" or ls < 0.1):
                    # 2) maybe it belongs to another season: compare with every episode of the show
                    task["msg"] = f"{f.name}: comparing with every season"
                    sc, _ = score_bits(bits, refs.everything())
                    verdict, best, detail = judge_episode(sc, label, heard_n, se)
                ls = max((sc.get(x, 0) for x in label), default=0)
                results[f] = (se, label, verdict, best, ls, sc.get(best, 0) if best else 0, detail, sc)
    # sanity pass: "sounds like E07" while the file named E07 clearly is E07 = a duplicate or a bad subtitle, not a swap
    for f, (se, label, verdict, best, ls, bs, detail, sc) in list(results.items()):
        if verdict != "wrong" or not best:
            continue
        other = labelled.get(best)
        if other and other != f:
            o = results.get(other)
            o_green = confirmed.get(str(other)) == other.stat().st_mtime
            if (o and o[2] == "ok" and o[4] >= bs * 0.8) or (not o and o_green):
                results[f] = (se, label, "unsure", best, ls, bs,
                              f"sounds like {_tag(best, se)}, but {_tag(best, se)} matches its own subtitles too – a duplicate, or a bad subtitle for {_tag(label[0], se)}", sc)
    con = verify_db()
    for f, (se, label, verdict, best, ls, bs, detail, sc) in results.items():
        counts[verdict] += 1
        if verdict == "unsure":
            key = re.sub(r"\(.*?\)|\d+%|S\d+E\d+|E\d+", "", detail).strip()
            counts["why"][key] = counts["why"].get(key, 0) + 1
        _save_verify(con, f, show_dir.name, se, label, verdict, best, ls, bs, detail)
    con.commit()
    con.close()
    return counts


def changes_db():
    con = hist_db()
    con.execute("""CREATE TABLE IF NOT EXISTS changes(id INTEGER PRIMARY KEY AUTOINCREMENT, run TEXT, ts REAL, show TEXT,
                   note TEXT, pairs TEXT, reverted REAL)""")
    return con


def journal_change(run, show, note, pairs):
    """Remember every rename (old path → new path) so it can be undone later."""
    if not pairs:
        return
    con = changes_db()
    con.execute("INSERT INTO changes(run, ts, show, note, pairs) VALUES(?,?,?,?,?)", (run, now(), show, note, json.dumps(pairs)))
    con.commit()
    con.close()


def changes_list(limit=300):
    con = changes_db()
    rows = con.execute("SELECT id, run, ts, show, note, pairs, reverted FROM changes ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    con.close()
    return [{"id": i, "run": r, "ts": t, "show": sh, "note": n, "files": len(json.loads(p)), "reverted": rv} for i, r, t, sh, n, p, rv in rows]


def revert_changes(ids):
    """Undo renames, newest first. Everything is parked under temporary names before going back, so swaps and
    loops undo cleanly. A file that has moved on since (or whose old name is taken) is reported and left alone."""
    con = changes_db()
    rows = [con.execute("SELECT id, pairs, reverted FROM changes WHERE id=?", (int(i),)).fetchone() for i in ids]
    rows = sorted([r for r in rows if r and not r[2]], key=lambda r: -r[0])
    done, problems = [], []
    for cid, pairs, _ in rows:
        pairs = [(Path(a), Path(b)) for a, b in json.loads(pairs)]
        missing = [b.name for a, b in pairs if not b.exists()]
        if missing:
            problems.append(f"#{cid}: {', '.join(missing[:3])} isn't where it was put any more")
            continue
        parked = []
        for a, b in pairs:
            t = b.with_name(".undo-" + b.name)
            os.rename(b, t)
            parked.append((t, a))
        clash = [a.name for _, a in parked if a.exists()]
        if clash:
            for t, a in parked:          # put everything back as it was
                os.rename(t, Path(str(t).replace(".undo-", "", 1)))
            problems.append(f"#{cid}: {', '.join(clash[:3])} exists again – undo the later change first")
            continue
        for t, a in parked:
            a.parent.mkdir(parents=True, exist_ok=True)
            os.rename(t, a)
        con.execute("UPDATE changes SET reverted=? WHERE id=?", (now(), cid))
        for a, b in pairs:      # same database file: use the same connection (a second one would wait on our lock)
            con.execute("DELETE FROM verify WHERE path IN (?, ?)", (str(a), str(b)))
        con.commit()
        for a, b in pairs:
            if b.parent != a.parent:
                try:
                    b.parent.rmdir()        # an emptied season folder
                except OSError:
                    pass
        done.append(cid)
    con.commit()
    con.close()
    for cid in done:
        record("renamed", f"undid change #{cid}", "")
    _jf["pending"] = True
    _shows["t"] = 0
    return {"undone": done, "problems": problems}


def revert_run(run):
    con = changes_db()
    ids = [r[0] for r in con.execute("SELECT id FROM changes WHERE run=? AND reverted IS NULL", (run,))]
    con.close()
    return revert_changes(ids)


AUTOFIX = {"state": None}
AUTOFIX_FILE = Path("/mnt/scratch/pipeline-app/autofix.json")


def _autofix_conf(ls, bs):
    """How clearly the best match beats the file's own label (0..1)."""
    return (bs - ls) / bs if bs > 0 else 0.0


def autofix_moves(run, task, threshold=0.75):
    """Apply every 'wrong' result whose best match is a clear winner. Same-season fixes for one folder are applied
    together (so loops like 15→16→17→15 land right); each file is moved at most once per run."""
    con = verify_db()
    rows = con.execute("SELECT path, season, best, best_season, score, best_score FROM verify WHERE verdict='wrong'").fetchall()
    con.close()
    by_folder, cross, moved, skipped = {}, [], [], []
    for path, se, best, bse, ls, bs in rows:
        p = Path(path)
        if not p.exists() or not best or bs < 0.15:
            continue
        conf = _autofix_conf(ls or 0, bs or 0)
        if conf < threshold:
            skipped.append(f"{p.name}: only {round(conf * 100)}% sure")
            continue
        if bse is not None and bse != se:
            cross.append((p, bse, best))
        else:
            by_folder.setdefault(p.parent, {})[str(p)] = (best, bs)
    for folder, plan in by_folder.items():
        # two files wanting the same number: keep the stronger claim, leave the other for you
        want = {}
        for path, (ep, bs) in plan.items():
            if ep not in want or bs > want[ep][1]:
                want[ep] = (path, bs)
        final = {path: ep for ep, (path, _) in want.items()}
        for path in set(plan) - set(final):
            skipped.append(f"{Path(path).name}: another file has the stronger claim on E{plan[path][0]:02d}")
        try:
            task["msg"] = f"renumbering {folder.parent.name} / {folder.name}"
            res = renumber_episodes(final, journal=run)
            moved += [f"{folder.parent.name}: {r['from']} → {r['to']}" for r in res]
            _mark_recheck([folder / r["to"] for r in res])
        except Exception as e:
            skipped.append(f"{folder.parent.name}/{folder.name}: {e}")
    for p, bse, best in cross:
        try:
            r = move_to_season(p, bse, best, journal=run)
            moved.append(f"{p.parent.parent.name}: {p.name} → Season {bse:02d}")
            _mark_recheck([Path(r["path"])])
        except Exception as e:
            skipped.append(f"{p.name}: {e}")
    return moved, skipped


def _mark_recheck(paths):
    con = verify_db()
    for p in paths:
        con.execute("UPDATE verify SET verdict='unsure', detail='moved automatically – second check pending' WHERE path=?", (str(p),))
    con.commit()
    con.close()


def autofix_start(threshold=0.75):
    """Tonight's job: full re-scan → apply clear fixes → check again (the second check never moves anything)."""
    with _verify_lock:
        if VERIFY["running"]:
            raise RuntimeError("an episode check is already running")
        VERIFY["running"] = True
        VERIFY["last_error"] = VERIFY["subs_error"] = None
        VERIFY["quota_hit"] = False
    run = time.strftime("autofix-%Y%m%d-%H%M")
    dirs = [d for d in sorted(TVSHOWS.iterdir()) if d.is_dir() and not d.name.startswith((".", "_"))] if TVSHOWS.exists() else []

    def job(task):
        try:
            whisper_model()
            AUTOFIX.update(state={"run": run, "phase": "first check", "started": now()})
            for i, d in enumerate(dirs):
                task["progress"] = int(60 * i / max(1, len(dirs)))
                verify_show(d, task, False, 0, 1, True)
            AUTOFIX["state"]["phase"] = "fixing"
            moved, skipped = autofix_moves(run, task, threshold)
            AUTOFIX["state"].update(phase="second check", moved=len(moved))
            for i, d in enumerate(dirs):
                task["progress"] = 60 + int(40 * i / max(1, len(dirs)))
                verify_show(d, task, True, 0, 1, False)     # re-checks what moved; never moves anything itself
            con = verify_db()
            still = con.execute("SELECT COUNT(*) FROM verify WHERE verdict='wrong'").fetchone()[0]
            con.close()
            task["msg"] = f"moved {len(moved)} file(s), left {len(skipped)} for you; after the second check {still} still look wrong"
            AUTOFIX["state"].update(phase="done", finished=now(), moved_list=moved[:300], skipped_list=skipped[:300], still_wrong=still)
            AUTOFIX_FILE.write_text(json.dumps(AUTOFIX["state"]))
            record("verified", "TV library – overnight auto-fix", task["msg"])
            notify("info", f"🌙 Overnight episode fix: {task['msg']}. Every change can be undone in Library → Shows → Changes.")
            _shows["t"] = 0
        finally:
            VERIFY["running"] = False
    VERIFY["task"] = start_task("verify", "overnight auto-fix – all shows", job)
    return VERIFY["task"]


def resort_show(show, fresh_subs=False):
    """🔀 Re-sort a whole show from scratch: ignore every file's current season/episode, listen to each one, compare
    it with the subtitles of EVERY episode of the show, and put each file where it clearly belongs. Files it can't
    place confidently stay where they are – unless a placed file needs their spot; then they go to the show's
    'Unsorted' folder (hidden from Jellyfin) for you. Nothing moves until every file has been listened to, and the
    whole re-sort is one entry in 🧾 Changes, so one Undo puts everything back."""
    sd = _show_dir(show)
    m = FOLDER_RE.match(sd.name)
    name, year = (m.group("name"), m.group("year")) if m else (sd.name, "")
    meta = _tv_meta(name, year) or {}
    if not meta.get("id"):
        raise ValueError(f"couldn't find {name} on TMDb")
    with _verify_lock:
        if VERIFY["running"]:
            raise RuntimeError("an episode check is running – try again when it's done")
        VERIFY["running"] = True
        VERIFY["last_error"] = VERIFY["subs_error"] = None
        VERIFY["quota_hit"] = False
    run = time.strftime("resort-%Y%m%d-%H%M")

    def job(task):
        try:
            whisper_model()
            files = []
            for f in sd.rglob("*"):
                if f.suffix.lower() not in VIDEO_EXT or "/_trash/" in str(f) or not EP_RE.search(f.name):
                    continue
                if any(_is_extras_dir(x) or x == "Unsorted" for x in f.relative_to(sd).parts[:-1]):
                    continue
                files.append(f)
            files.sort(key=lambda f: (_ep_of(f), f.name))
            if not files:
                raise ValueError("no episode files in that show")
            task["msg"] = "downloading brand-new subtitles for every episode" if fresh_subs else "getting subtitles for every episode"
            refs = ShowRefs(name, year, meta, {}, task, fresh=fresh_subs)
            allref = refs.everything()
            subs_note = ""
            if fresh_subs:
                got = getattr(refs, "fresh_ok", 0)
                subs_note = f" · {got} of {len(refs.fresh_done)} subtitles freshly downloaded" + (
                    " (OpenSubtitles' daily limit hit – the rest were the saved ones)" if VERIFY.get("quota_hit") else "")
                jlog("re-sort", name, subs_note)
            expected = sum(len(refs.season_eps(se)) for se in refs.all_seasons)
            if len(allref) < 0.7 * expected:
                raise RuntimeError(f"only have subtitles for {len(allref)} of {expected} episodes"
                                   + (f" ({VERIFY['subs_error']})" if VERIFY.get("subs_error") else "")
                                   + " – nothing was moved. The subtitle download limit resets daily; run it again then.")
            lens = sorted(d for f in files if (d := probe(str(f))["duration"] or 0) > 0)
            med = lens[len(lens) // 2] if lens else 0
            claims, skipped = {}, []
            for i, f in enumerate(files):
                task["progress"] = int(85 * i / len(files))
                task["msg"] = f"listening to {i + 1} of {len(files)}: {f.name}"
                e = EP_RE.search(f.name)
                dur = probe(str(f))["duration"] or 0
                if e.group(3) or (med and dur >= 1.6 * med):
                    skipped.append(f"{f.name}: holds more than one episode – left as it is")
                    continue
                bits = transcribe_bits(f, dur)
                sc, heard_n = score_bits(bits, allref)
                ranked = sorted(sc.items(), key=lambda kv: -kv[1])
                if heard_n < 12 or not ranked:
                    skipped.append(f"{f.name}: hardly any speech heard")
                    continue
                (best, bs), sec = ranked[0], (ranked[1][1] if len(ranked) > 1 else 0)
                if bs < 0.15 or bs < sec + 0.05:
                    skipped.append(f"{f.name}: no clear match (best {_tag(best, None)} {round(bs * 100)}%)")
                    continue
                if best not in claims or bs > claims[best][1]:
                    if best in claims:
                        skipped.append(f"{claims[best][0].name}: sounds like {_tag(best, None)}, but another file matches it better – a duplicate?")
                    claims[best] = (f, bs)
                else:
                    skipped.append(f"{f.name}: sounds like {_tag(best, None)}, but another file matches it better – a duplicate?")
            # where every file is now, and where the placed ones go
            slot = {f: _ep_of(f) for f in files}
            placed = {f: tgt for tgt, (f, _) in claims.items()}
            movers = {f: t for f, t in placed.items() if slot[f] != t or f.parent.name != f"Season {t[0]:02d}"}
            stay = [f for f in placed if f not in movers]
            busy = {_tdarr_to_local(b) for b in busy_paths()}
            for f in [f for f in movers if str(f) in busy]:
                skipped.append(f"{f.name}: Tdarr is working on it – left as it is")
                movers.pop(f)
            leaving = set(movers)
            blockers = [g for g in files if g not in placed and slot[g] in set(movers.values())]
            for g in blockers:
                leaving.add(g)
            unsorted = sd / "Unsorted"

            def plan_for(f):
                tag = EP_RE.search(f.name).group(0)
                if f in movers:
                    se, ep = movers[f]
                    dest, new = sd / f"Season {se:02d}", f"S{se:02d}E{ep:02d}"
                else:
                    se, ep = slot[f]
                    dest, new = unsorted, f"was {se}x{ep:02d}"
                return [(a, dest / a.name.replace(tag, new, 1)) for a in f.parent.iterdir() if a.name.startswith(f.stem)]
            steps = {f: plan_for(f) for f in leaving}
            targets = [b for st in steps.values() for _, b in st]
            moving_now = {a for st in steps.values() for a, _ in st}
            clash = [b.name for b in targets if b.exists() and b not in moving_now]
            if len(set(targets)) != len(targets) or clash:
                raise RuntimeError("two files would end up with the same name" + (f" ({', '.join(clash[:3])})" if clash else "")
                                   + " – nothing was moved")
            task["msg"] = f"moving {len(movers)} file(s)"
            task["progress"] = 90
            parked = []
            for f, st in steps.items():          # 1) all out of the way, 2) all to their new place
                for a, b in st:
                    t = a.with_name(".resort-" + a.name)
                    os.rename(a, t)
                    parked.append((t, b))
            for t, b in parked:
                b.parent.mkdir(parents=True, exist_ok=True)
                os.rename(t, b)
            if blockers:
                (unsorted / ".ignore").touch()   # Jellyfin skips this folder
            chown_tree(sd)
            for d in sorted({a.parent for st in steps.values() for a, _ in st}, reverse=True):
                remove_if_empty(d)
            journal_change(run, sd.name, f"re-sorted the whole show: {len(movers)} moved, {len(blockers)} to Unsorted",
                           [(str(a), str(b)) for st in steps.values() for a, b in st])
            con = verify_db()
            for f in leaving:
                con.execute("DELETE FROM verify WHERE path=?", (str(f),))
            for f, (se, ep) in placed.items():
                newp = next(b for a, b in steps[f] if a == f) if f in steps else f
                _save_verify(con, newp, sd.name, se, [(se, ep)], "ok", (se, ep), claims[(se, ep)][1], claims[(se, ep)][1],
                             f"re-sorted: {round(claims[(se, ep)][1] * 100)}% of the words heard match its subtitles")
            con.commit()
            con.close()
            _jf["pending"] = True
            _shows["t"] = 0
            task["msg"] = (f"{name}: {len(movers)} moved, {len(stay)} were already right, {len(skipped)} left for you"
                           + (f", {len(blockers)} parked in 'Unsorted'" if blockers else "") + " – one Undo in 🧾 Changes reverses it" + subs_note)
            RESORT[sd.name] = {"finished": now(), "msg": task["msg"], "left": skipped[:300],
                               "unsorted": [next(b for a, b in steps[g] if a == g).name for g in blockers]}
            record("renamed", f"{sd.name}: re-sorted", task["msg"])
            notify("info", f"🔀 {task['msg']}")
        finally:
            VERIFY["running"] = False
    VERIFY["task"] = start_task("verify", f"re-sort {name} from scratch", job)
    return VERIFY["task"]


RESORT = {}


def maybe_autofix_tonight():
    """One-off: run the auto-fix once, early on 7 Dec 2026, if it hasn't been run yet."""
    if VERIFY["running"] or AUTOFIX_FILE.exists() or AUTOFIX.get("started"):
        return
    lt = time.localtime()
    if time.strftime("%Y-%m-%d", lt) != "2026-12-07" or lt.tm_hour >= 9:
        return
    AUTOFIX["started"] = True
    try:
        autofix_start()
    except Exception as e:
        jlog("autofix", e)


def verify_start(show=None, only_new=False, quiet=False, full=False):
    with _verify_lock:
        if VERIFY["running"]:
            raise RuntimeError("an episode check is already running")
        VERIFY["running"] = True
        VERIFY["last_error"] = VERIFY["subs_error"] = None
        VERIFY["quota_hit"] = False
    dirs = [d for d in sorted(TVSHOWS.iterdir()) if d.is_dir() and not d.name.startswith((".", "_"))] if TVSHOWS.exists() else []
    if show:
        dirs = [d for d in dirs if d.name == show]
        if not dirs:
            VERIFY["running"] = False
            raise FileNotFoundError("show not found in TV Shows")

    def job(task):
        try:
            whisper_model()     # fail early (and loudly) if the image doesn't have it yet
            tot = {"ok": 0, "wrong": 0, "unsure": 0}
            why, kept_n = {}, [0]
            for i, d in enumerate(dirs):
                c = verify_show(d, task, only_new, i, len(dirs), full)
                for k2 in tot:
                    tot[k2] += c[k2]
                kept_n[0] += c["kept"]
                for k2, v in c["why"].items():
                    why[k2] = why.get(k2, 0) + v
            checked = sum(tot.values())
            task["msg"] = f"{checked} checked: {tot['ok']} right, {tot['wrong']} look mislabelled, {tot['unsure']} unsure"
            if why:
                top = max(why, key=why.get)
                task["msg"] += f" (mostly: {top})"
            if kept_n[0]:
                task["msg"] += f"; {kept_n[0]} already confirmed, skipped"
            if VERIFY.get("quota_hit"):
                task["msg"] += "; OpenSubtitles' daily limit ran out part-way – the rest used saved subtitles, tonight's run continues"
            if checked:
                record("verified", show or "TV library", task["msg"])
            if tot["wrong"]:
                notify("error", f"🔎 Episode check: {tot['wrong']} episode(s) look mislabelled. Open Library → Shows to fix them.")
            elif checked and not quiet:
                notify("info", f"🔎 Episode check done – {task['msg']}.")
            _shows["t"] = 0
        finally:
            VERIFY["running"] = False
            _verify_next()
    VERIFY["task"] = start_task("verify", f"episode {'re-scan' if full else 'check'} – {show or 'all shows'}", job)
    return VERIFY["task"]


def verify_request(show=None, only_new=False, full=False):
    """The 🔎 buttons: start now, or queue behind the running check (same show/kind isn't queued twice)."""
    with _verify_lock:
        if VERIFY["running"]:
            item = {"show": show, "only_new": only_new, "full": full}
            if item not in VERIFY_Q:
                VERIFY_Q.append(item)
            return {"queued": VERIFY_Q.index(item) + 1, "queue": len(VERIFY_Q)}
    return {"task": verify_start(show, only_new, full=full)}


def _verify_next():
    """Called as a check ends: start the next queued one, if any."""
    while VERIFY_Q:
        nxt = VERIFY_Q.pop(0)
        try:
            verify_start(nxt["show"], nxt["only_new"], full=nxt["full"])
            return
        except Exception as e:
            jlog("queued episode check couldn't start", nxt, repr(e))


def verify_results():
    con = verify_db()
    rows = con.execute("SELECT path, show, season, episode, verdict, best, score, best_score, detail, ts, best_season FROM verify").fetchall()
    con.close()
    out = {}
    for p, show, se, ep, verdict, best, sc, bsc, detail, ts, bse in rows:
        if not os.path.exists(p):
            continue
        out.setdefault(show, []).append({"path": p, "season": se, "episode": ep, "verdict": verdict, "best": best,
                                         "best_season": bse if bse is not None else se,
                                         "score": sc, "best_score": bsc, "detail": detail, "ts": ts})
    return {"running": VERIFY["running"], "task": VERIFY["task"], "shows": out,
            "queue": [("full re-scan – " if q["full"] else "") + (q["show"] or "all shows") for q in VERIFY_Q],
            "last_run": max((r[9] for r in rows), default=None), "nightly": bool(setting("verify_nightly")),
            "hour": int(setting("verify_hour") or 3)}


def _ep_rename(path, season, new_ep):
    """(old, new) names for an episode file and its side files (subtitles, nfo, thumbs) under a new episode number."""
    p = Path(path)
    tag = EP_RE.search(p.name).group(0)
    new_tag = f"S{int(season):02d}E{int(new_ep):02d}"
    return [(f, f.with_name(f.name.replace(tag, new_tag, 1))) for f in p.parent.iterdir() if f.name.startswith(p.stem)]


def _ep_of(p):
    m = EP_RE.search(Path(p).name)
    return (int(m.group(1)), int(m.group(2))) if m else (None, None)


def renumber_episodes(plan, journal=None):
    """plan: {episode file: new episode number}, all in one season folder. Applies every rename at once
    (via temporary names), so chains like 15→16, 16→17, 17→15 come out right. A file that isn't in the plan
    but sits on a number the plan needs takes the one number the plan frees up."""
    plan = {safe_under(k, TVSHOWS): int(v) for k, v in plan.items()}
    plan = {k: v for k, v in plan.items() if _ep_of(k)[1] != v}
    if not plan:
        return []
    folders = {k.parent for k in plan}
    if len(folders) != 1:
        raise ValueError("renumber one season at a time")
    folder = folders.pop()
    season = _ep_of(next(iter(plan)))[0]
    if len(set(plan.values())) != len(plan):
        raise ValueError("two files would get the same episode number")
    vids = {f: _ep_of(f)[1] for f in folder.iterdir() if f.is_file() and f.suffix.lower() in VIDEO_EXT and _ep_of(f)[1]}
    final = {f: vids[f] for f in vids}
    final.update(plan)
    freed = sorted(set(vids[f] for f in plan) - set(plan.values()))
    blockers = [f for f in vids if f not in plan and vids[f] in plan.values()]
    if len(blockers) > len(freed):
        raise ValueError("those numbers are taken by other episodes – rename them too")
    for f, n in zip(blockers, freed):     # the old 'swap': it takes the number that was given up
        final[f] = n
    nums = [n for n in final.values()]
    if len(nums) != len(set(nums)):
        raise ValueError("this would leave two files with the same number")
    movers = [f for f in final if final[f] != vids[f]]
    busy = {_tdarr_to_local(b) for b in busy_paths()}
    if any(str(f) in busy for f in movers):
        raise PermissionError("one of these is in use by Tdarr right now – try again after the encode")
    steps = {f: _ep_rename(f, season, final[f]) for f in movers}
    # 1) everything out of the way under temporary names, 2) everything to its final name
    parked = []
    for f in movers:
        for a, b in steps[f]:
            t = a.with_name(".renum-" + b.name)
            os.rename(a, t)
            parked.append((t, b))
    for t, b in parked:
        if b.exists():
            raise FileExistsError(f"{b.name} appeared while renaming – check the folder")
        os.rename(t, b)
    journal_change(journal or "manual", folder.parent.name,
                   "renumbered " + ", ".join(f"E{vids[f]:02d}→E{final[f]:02d}" for f in movers),
                   [(str(a), str(b)) for f in movers for a, b in steps[f]])
    # results carry over: what was confirmed / suggested stays attached to the right file
    con = verify_db()
    out = []
    old_rows = {f: con.execute("SELECT verdict, best, detail FROM verify WHERE path=?", (str(f),)).fetchone() for f in movers}
    for f in movers:
        con.execute("DELETE FROM verify WHERE path=?", (str(f),))
    for f in movers:
        new_path = next(b for a, b in steps[f] if a == f)
        row = old_rows[f]
        if f in plan:
            verdict, best, detail = "ok", final[f], "renumbered by you"
        elif row:
            verdict, best, detail = row
            if verdict == "ok":
                verdict, detail = "unsure", f"moved from E{vids[f]:02d} to make room – check it"
            elif verdict == "wrong" and best == final[f]:
                verdict, detail = "ok", "now matches what the check heard"
        else:
            verdict = None
        if verdict:
            con.execute("INSERT OR REPLACE INTO verify(path, show, season, episode, verdict, best, score, best_score, detail, ts, mtime) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (str(new_path), folder.parent.name, season, str(final[f]), verdict, best, 1, 1, detail, now(),
                         new_path.stat().st_mtime))
        out.append({"from": f.name, "to": new_path.name, "planned": f in plan})
    con.commit()
    con.close()
    for r in out:
        record("renamed", f"{folder.parent.name}/{folder.name}/{r['to']}", f"was {r['from']}")
    _jf["pending"] = True
    _shows["t"] = 0
    return out


def move_to_season(p, season, ep, journal=None):
    """Move an episode (with its side files) to another season folder under its right number."""
    show_dir = p.parent.parent
    dest = show_dir / f"Season {int(season):02d}"
    tag = EP_RE.search(p.name).group(0)
    new_tag = f"S{int(season):02d}E{int(ep):02d}"
    if any(EP_RE.search(f.name) and EP_RE.search(f.name).group(0).upper() == new_tag and f.suffix.lower() in VIDEO_EXT
           for f in (dest.iterdir() if dest.exists() else [])):
        raise FileExistsError(f"{new_tag} already exists – review that one first (it may be the duplicate)")
    if str(p) in {_tdarr_to_local(b) for b in busy_paths()}:
        raise PermissionError("in use by Tdarr right now")
    dest.mkdir(exist_ok=True)
    chown_tree(dest)
    moves = [(f, dest / f.name.replace(tag, new_tag, 1)) for f in p.parent.iterdir() if f.name.startswith(p.stem)]
    for a, b in moves:
        os.rename(a, b)
    new_path = next(b for a, b in moves if a == p)
    journal_change(journal or "manual", show_dir.name, f"moved {p.parent.name}/{tag} → {dest.name}/{new_tag}",
                   [(str(a), str(b)) for a, b in moves])
    con = verify_db()
    con.execute("DELETE FROM verify WHERE path=?", (str(p),))
    _save_verify(con, new_path, show_dir.name, int(season), [(int(season), int(ep))], "ok", (int(season), int(ep)), 1, 1, "moved here by you")
    con.commit()
    con.close()
    record("renamed", f"{show_dir.name}/{dest.name}/{new_path.name}", f"was {p.parent.name}/{p.name}")
    _jf["pending"] = True
    _shows["t"] = 0
    return {"ok": True, "path": str(new_path), "swapped": None}


def verify_fix(path, new_ep, season=None):
    """Give one library episode its right number (the file on that number takes this one's old number)."""
    p = safe_under(path, TVSHOWS)
    if not p.is_file() or not EP_RE.search(p.name):
        raise ValueError("not an episode file")
    if season not in (None, "") and int(season) != _ep_of(p)[0]:
        return move_to_season(p, season, new_ep)
    if _ep_of(p)[1] == int(new_ep):
        verify_mark_ok(str(p))
        return {"ok": True, "path": str(p), "swapped": None, "same": True}
    res = renumber_episodes({str(p): new_ep})
    me = next(r for r in res if r["planned"])
    other = next((r for r in res if not r["planned"]), None)
    return {"ok": True, "path": str(p.with_name(me["to"])), "swapped": other["from"] if other else None, "changes": res}


def delete_episode(path, redo=True, why=""):
    """Bin a bad library episode (with its subtitles etc.) – kept in the library's _trash for a while –
    and put it on the redo list so the disc gets ripped again."""
    p = safe_under(path, TVSHOWS)
    if not p.is_file() or p.suffix.lower() not in VIDEO_EXT:
        raise ValueError("not a video file")
    if str(p) in {_tdarr_to_local(b) for b in busy_paths()}:
        raise PermissionError("in use by Tdarr right now")
    group = [p] + [f for f in p.parent.iterdir() if f != p and f.name.startswith(p.stem + ".")]
    size = sum(_size(g) for g in group)
    moved, errors = move_to_trash([str(g) for g in group])
    if errors and not moved:
        raise RuntimeError("; ".join(errors))
    con = verify_db()
    con.execute("DELETE FROM verify WHERE path=?", (str(p),))
    con.commit()
    con.close()
    show, season = p.parent.parent.name, p.parent.name
    record("trashed", f"TV Shows/{show}/{season}/{p.name}",
           json.dumps({"kind": "bad episode", "why": why or "deleted by you", "files": [g.name for g in group]}), round(size / 1e9, 2), None)
    if redo:
        m = EP_RE.search(p.name)
        redo_update({"action": "add", "title": f"{FOLDER_RE.match(show)['name'] if FOLDER_RE.match(show) else show} "
                                                f"{m.group(0).upper() if m else p.stem}",
                     "note": f"bad episode deleted{': ' + why if why else ''} – re-rip it"})
    _jf["pending"] = True
    _shows["t"] = 0
    return {"ok": True, "moved": moved, "errors": errors}


def verify_fix_season(season_dir):
    """Apply every 'sounds like E..' suggestion in one season folder together."""
    d = safe_under(season_dir, TVSHOWS)
    con = verify_db()
    rows = con.execute("SELECT path, best FROM verify WHERE verdict='wrong' AND (best_season IS NULL OR best_season=season) AND path LIKE ?",
                       (str(d) + "/%",)).fetchall()
    con.close()
    plan = {p: b for p, b in rows if os.path.exists(p) and Path(p).parent == d and b}
    if not plan:
        raise ValueError("nothing to fix in that season")
    return {"ok": True, "changes": renumber_episodes(plan)}


# ------------------------------------------------------------------ suggested fixes for one show
SEASON_DIR_RE = re.compile(r"^season\s*0*(\d+)$", re.I)


def _show_dir(show):
    d = safe_under(TVSHOWS / show, TVSHOWS)
    if not d.is_dir() or d.parent != TVSHOWS.resolve():
        raise FileNotFoundError("show folder not found")
    return d


def _ep_files(folder, recurse=True):
    it = folder.rglob("*") if recurse else folder.iterdir()
    out = []
    for f in it:
        if not f.is_file() or f.suffix.lower() not in VIDEO_EXT or "/_trash/" in str(f) or f.name.startswith("."):
            continue
        if any(_is_extras_dir(x) for x in f.relative_to(folder).parts[:-1]):
            continue
        if EP_RE.search(f.name):
            out.append(f)
    return out


def _name_prefix(fname):
    """'Futurama S07E01.mp4' -> 'Futurama'; 'Bones (2005) - S04E16 - Title.mkv' -> 'Bones'"""
    m = EP_RE.search(fname)
    pre = fname[:m.start()] if m else ""
    pre = re.sub(r"\(\d{4}\)", "", pre)
    return re.sub(r"[\s._\-]+$", "", pre).strip(" ._-")


def _group_of(p):
    """A video and its side files (subtitles, nfo, thumbnails) - they move together."""
    return [p] + sorted(f for f in p.parent.iterdir() if f != p and f.is_file() and f.name.startswith(p.stem + "."))


def _verify_repath(pairs):
    """Keep the episode-check results attached to files/folders that moved."""
    con = verify_db()
    for a, b in pairs:
        a, b = str(a), str(b)
        con.execute("UPDATE OR REPLACE verify SET path=? WHERE path=?", (b, a))
        con.execute("UPDATE OR REPLACE verify SET path=? || substr(path, ?) WHERE path LIKE ?", (b, len(a) + 1, a + "/%"))
    con.commit()
    con.close()


def show_suggestions(show):
    """Everything worth fixing in one show, as a list you can tick and apply:
    folders Jellyfin won't read as seasons, episodes in the wrong season folder, files from another show,
    episodes the check heard as a different one, numbers past the season's end - plus what's still unchecked."""
    sd = _show_dir(show)
    m = FOLDER_RE.match(sd.name)
    name = m.group("name") if m else sd.name
    busy = {_tdarr_to_local(b) for b in busy_paths()}
    out = []
    files = _ep_files(sd)
    # 1) season folders Jellyfin won't recognise ("Volume 08", "Disc 2", ...)
    for d in sorted(x for x in sd.iterdir() if x.is_dir() and not x.name.startswith((".", "_")) and not _is_extras_dir(x.name)):
        if SEASON_DIR_RE.match(d.name) or d.name.lower() == "specials":
            continue
        seasons = [_ep_of(f)[0] for f in _ep_files(d)]
        if not seasons:
            continue
        n = max(set(seasons), key=seasons.count)
        if seasons.count(n) != len(seasons):
            out.append({"id": f"info:{d.name}", "kind": "info", "title": f"“{d.name}” mixes seasons",
                        "detail": "its files are named for several seasons – sort it out in Files or by hand"})
            continue
        target = sd / f"Season {n:02d}"
        out.append({"id": f"folder:{d.name}", "kind": "folder", "pick": True,
                    "title": f"Rename folder “{d.name}” → “{target.name}”" if not target.exists() else f"Move “{d.name}” into “{target.name}”",
                    "detail": f"Jellyfin only reads folders called “Season NN” – its {len(seasons)} episode(s) are all S{n:02d}"})
    # 2) episodes sitting in another season's folder, and files that belong to a different show
    shows = {letters(FOLDER_RE.match(x.name).group("name") if FOLDER_RE.match(x.name) else x.name): x
             for x in TVSHOWS.iterdir() if x.is_dir() and not x.name.startswith((".", "_"))}
    me = letters(name)
    for f in files:
        rel = str(f.relative_to(sd))
        if str(f) in busy:
            continue
        pre = letters(_name_prefix(f.name))
        if pre and not (pre.startswith(me) or me.startswith(pre)):
            other = shows.get(pre) or next((v for k, v in shows.items() if k.startswith(pre) or pre.startswith(k)), None)
            se, ep = _ep_of(f)
            if other is None or other == sd:
                out.append({"id": f"info:{rel}", "kind": "info", "title": f"{f.name} looks like another show",
                            "detail": f"it's named “{_name_prefix(f.name)}”, which isn't in your TV library – move or delete it by hand"})
                continue
            twin = next((g for g in _ep_files(other) if _ep_of(g) == (se, ep)), None)
            if twin and twin.stat().st_size == f.stat().st_size:
                out.append({"id": f"other:{rel}", "kind": "dupe", "pick": True,
                            "title": f"Delete {rel} – it's a stray copy",
                            "detail": f"identical to {other.name}/{twin.parent.name}/{twin.name} (same size) – goes to the library trash"})
            elif twin:
                out.append({"id": f"info:{rel}", "kind": "info", "title": f"{f.name} belongs to {other.name}",
                            "detail": f"but {other.name} already has S{se:02d}E{ep:02d} (a different file) – review both by hand"})
            else:
                out.append({"id": f"other:{rel}", "kind": "other", "pick": True,
                            "title": f"Move {f.name} to {other.name}",
                            "detail": f"it's named for {other.name}, not {name} → {other.name}/Season {se:02d}"})
            continue
        par = SEASON_DIR_RE.match(f.parent.name)
        se = _ep_of(f)[0]
        if par and f.parent.parent == sd and int(par.group(1)) != se:
            out.append({"id": f"place:{rel}", "kind": "place", "pick": False,
                        "title": f"Move {f.name} → Season {se:02d}",
                        "detail": f"it's named S{se:02d} but sits in {f.parent.name} – Jellyfin goes by the folder. "
                                  f"If the folder is the right one, rename the file instead"})
    # 3) what the episode check heard
    con = verify_db()
    rows = con.execute("SELECT path, season, best, best_season, score, best_score, detail, verdict FROM verify WHERE path LIKE ?",
                       (str(sd) + "/%",)).fetchall()
    con.close()
    checked = {r[0] for r in rows}
    for path, se, best, bse, ls, bs, detail, verdict in rows:
        p = Path(path)
        if verdict != "wrong" or not best or not p.exists() or str(p) in busy:
            continue
        bse = bse if bse is not None else se
        conf = _autofix_conf(ls or 0, bs or 0)
        tag = f"S{bse:02d}E{best:02d}"
        out.append({"id": f"ep:{p.relative_to(sd)}", "path": str(p), "kind": "rename" if bse == se else "season", "pick": conf >= 0.75 and (bs or 0) >= 0.15,
                    "conf": round(conf * 100), "title": f"{p.name} → {tag}",
                    "detail": f"{detail} · {round(conf * 100)}% sure"})
    # 4) numbers past the season's end (bonus features named as episodes)
    sh = next((x for x in show_checklist() if letters(x["name"]) == me), None)
    for s in (sh or {}).get("seasons", []):
        for e in s.get("extra", []):
            if e.get("path") and Path(e["path"]).is_relative_to(sd):
                out.append({"id": f"extra:{Path(e['path']).relative_to(sd)}", "kind": "extra", "pick": False,
                            "title": f"Move S{s['season']:02d}E{e['episode']:02d} to Extras", "detail": e["why"]})
        if s.get("missing"):
            miss = ", ".join(f"E{n:02d}" for n in s["missing"][:12]) + (" …" if len(s["missing"]) > 12 else "")
            out.append({"id": f"info:missing{s['season']}", "kind": "info", "title": f"Season {s['season']} is missing {miss}",
                        "detail": "apply the fixes above first – a renamed episode often fills a gap. What's left needs ripping"})
    unchecked = [f for f in files if str(f) not in checked]
    if unchecked:
        out.append({"id": "check", "kind": "check", "pick": not VERIFY["running"],
                    "title": f"Listen to the {len(unchecked)} episode(s) not checked yet",
                    "detail": "runs the episode check on this show (in the background); new suggestions show up here when it's done"})
    order = {"folder": 0, "dupe": 1, "other": 1, "place": 2, "rename": 3, "season": 3, "extra": 4, "check": 5, "info": 6}
    out.sort(key=lambda x: (order.get(x["kind"], 9), x["title"]))
    return {"show": sd.name, "suggestions": out, "running": VERIFY["running"]}


def _move_files(pairs, run, show, note):
    for a, b in pairs:
        if b.exists():
            raise FileExistsError(f"{b.name} already exists in {b.parent.name}")
    for a, b in pairs:
        b.parent.mkdir(parents=True, exist_ok=True)
        os.rename(a, b)
    chown_tree(pairs[0][1].parent) if pairs else None
    journal_change(run, show, note, [(str(a), str(b)) for a, b in pairs])
    _verify_repath(pairs)


def fix_all_wrong(show=None):
    """✨ Fix all: every episode the check heard as a different one gets renamed (or moved to its season), show by
    show, through the same loop-safe path as 💡 Suggested fixes. Everything lands in 🧾 Changes with Undo."""
    con = verify_db()
    paths = [r[0] for r in con.execute("SELECT path FROM verify WHERE verdict='wrong'")]
    con.close()
    shows = []
    for pth in paths:
        try:
            sh = Path(pth).relative_to(TVSHOWS).parts[0]
        except ValueError:
            continue
        if Path(pth).exists() and sh not in shows and (not show or letters(sh) == letters(show)):
            shows.append(sh)
    if not shows:
        raise ValueError("nothing marked as mislabelled right now")

    def job(task):
        done, problems = [], []
        for i, sh in enumerate(shows):
            task["msg"] = f"fixing {sh}"
            task["progress"] = int(100 * i / len(shows))
            ids = [x["id"] for x in show_suggestions(sh)["suggestions"] if x["kind"] in ("rename", "season")]
            if not ids:
                continue
            r = apply_suggestions(sh, ids)
            done += r.get("done", [])
            problems += [f"{sh}: {x}" for x in r.get("problems", [])]
        task["msg"] = f"renamed {len(done)} episode(s)" + (f"; {len(problems)} couldn't be done: " + "; ".join(problems[:5]) if problems else "") \
                      + " – undo any of it in 🧾 Changes"
        if problems:
            notify("error", "✨ Fix all: " + task["msg"])
    return start_task("fixall", "fix all mislabelled episodes" + (f" in {show}" if show else ""), job)


def apply_suggestions(show, ids):
    """Apply the ticked suggestions: folders first, then strays, then episode renames (loops renamed together),
    then extras, then (if asked) start the check. Every rename goes in 🧾 Changes with Undo."""
    sd = _show_dir(show)
    ids = set(ids)
    run = f"fix-{int(now())}"
    done, problems = [], []

    def current(kinds):
        return {x["id"]: x for x in show_suggestions(sd.name)["suggestions"] if x["id"] in ids and x["kind"] in kinds}
    for sid in current({"folder"}):
        d = sd / sid.split(":", 1)[1]
        try:
            n = max(set(s := [_ep_of(f)[0] for f in _ep_files(d)]), key=s.count)
            target = sd / f"Season {n:02d}"
            if not target.exists():
                _move_files([(d, target)], run, sd.name, f"folder {d.name} → {target.name}")
            else:
                pairs = [(g, target / g.name) for f in _ep_files(d, recurse=False) for g in _group_of(f)]
                _move_files(pairs, run, sd.name, f"{d.name} → {target.name}")
                try:
                    d.rmdir()
                except OSError:
                    pass
            done.append(f"{d.name} → {target.name}")
        except Exception as e:
            problems.append(f"{d.name}: {e}")
    for sid, x in current({"other", "dupe", "place"}).items():
        f = sd / sid.split(":", 1)[1]
        try:
            se, ep = _ep_of(f)
            if x["kind"] == "dupe":
                moved, errs = move_to_trash([str(g) for g in _group_of(f)])
                if errs:
                    raise RuntimeError("; ".join(errs))
                con = verify_db(); con.execute("DELETE FROM verify WHERE path=?", (str(f),)); con.commit(); con.close()
                record("trashed", f"TV Shows/{sd.name}/{f.relative_to(sd)}", json.dumps({"kind": "stray duplicate", "why": x["detail"]}),
                       round(f.stat().st_size / 1e9, 2) if f.exists() else None, None)
                done.append(f"deleted stray {f.name}")
            elif x["kind"] == "other":
                pre = letters(_name_prefix(f.name))
                other = next(v for v in TVSHOWS.iterdir() if v.is_dir() and (
                    (k := letters(FOLDER_RE.match(v.name).group("name") if FOLDER_RE.match(v.name) else v.name)) == pre or k.startswith(pre) or pre.startswith(k)) and v != sd)
                dest = other / f"Season {se:02d}"
                _move_files([(g, dest / g.name) for g in _group_of(f)], run, other.name, f"{f.name} moved in from {sd.name}")
                done.append(f"{f.name} → {other.name}")
            else:
                dest = sd / f"Season {se:02d}"
                _move_files([(g, dest / g.name) for g in _group_of(f)], run, sd.name, f"{f.parent.name}/{f.name} → {dest.name}")
                done.append(f"{f.name} → {dest.name}")
        except Exception as e:
            problems.append(f"{f.name}: {e}")
    eps = current({"rename", "season"})
    con = verify_db()
    rows = {r[0]: r for r in con.execute("SELECT path, season, best, best_season, best_score FROM verify WHERE verdict='wrong' AND path LIKE ?",
                                         (str(sd) + "/%",))}
    con.close()
    by_folder, cross = {}, []
    for sid in eps:
        p = sd / sid.split(":", 1)[1]
        r = rows.get(str(p))
        if not r:
            continue
        _, se, best, bse, bs = r
        bse = bse if bse is not None else se
        if bse == se:
            by_folder.setdefault(p.parent, {})[str(p)] = (best, bs or 0)
        else:
            cross.append((p, bse, best))
    for folder, plan in by_folder.items():
        want = {}
        for path, (ep, bs) in plan.items():
            if ep not in want or bs > want[ep][1]:
                want[ep] = (path, bs)
        final = {path: ep for ep, (path, _) in want.items()}
        for path in set(plan) - set(final):
            problems.append(f"{Path(path).name}: another file has a stronger claim on E{plan[path][0]:02d}")
        try:
            res = renumber_episodes(final, journal=run)
            done += [f"{r['from']} → {r['to']}" for r in res]
        except Exception as e:
            problems.append(f"{folder.name}: {e}")
    for p, bse, best in cross:
        try:
            move_to_season(p, bse, best, journal=run)
            done.append(f"{p.name} → S{bse:02d}E{best:02d}")
        except Exception as e:
            problems.append(f"{p.name}: {e}")
    for sid in current({"extra"}):
        p = sd / sid.split(":", 1)[1]
        try:
            library_to_extra(str(p), "extras", f"Bonus {EP_RE.search(p.name).group(0).upper()}")
            done.append(f"{p.name} → Extras")
        except Exception as e:
            problems.append(f"{p.name}: {e}")
    started = None
    if "check" in ids:
        try:
            started = verify_start(sd.name)
        except Exception as e:
            problems.append(f"episode check: {e}")
    _shows["t"] = 0
    _jf["pending"] = True
    return {"ok": True, "done": done, "problems": problems, "run": run, "task": started}


def verify_mark_ok(path):
    """You listened and it's right: stop flagging it (until the file changes)."""
    p = safe_under(path, TVSHOWS)
    e = EP_RE.search(p.name)
    if not e:
        raise ValueError("not an episode file")
    a = int(e.group(2)); b = int(e.group(3)) if e.group(3) else a
    con = verify_db()
    con.execute("INSERT OR REPLACE INTO verify(path, show, season, episode, verdict, best, score, best_score, detail, ts, mtime) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (str(p), p.parent.parent.name, int(e.group(1)), "-".join(map(str, range(a, max(a, b) + 1))), "ok", a, 1, 1,
                 "checked by you", now(), p.stat().st_mtime))
    con.commit()
    con.close()
    if a == b:
        queue_own_subs(p, p.parent.parent.name, int(e.group(1)), a)
    return {"ok": True}


# ------------------------------------------------------------------ two-parters TMDb counts as one episode
# Parks and Recreation S06: TMDb has 'London' as ONE 44-min episode, the disc had it as two 22-min titles, so the season
# has one file too many and every episode after it is numbered one too high. Spot that: line the season's files up
# against TMDb's list in order (one file per episode, two consecutive files for a double-length one) - only when the
# whole season fits by length - then check both halves against the double's subtitles. You confirm with one button.
TWOPARTS_FILE = Path("/mnt/scratch/pipeline-app/twoparts.json")
_tp_lock = threading.Lock()


def _tp_load():
    try:
        return json.loads(TWOPARTS_FILE.read_text())
    except Exception:
        return {}


def _tp_save(d):
    TWOPARTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = TWOPARTS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d))
    os.replace(tmp, TWOPARTS_FILE)


def _season_files(sd):
    """Single-episode video files of one season folder, in episode order: [(number, path, seconds)]."""
    out = []
    for f in sd.iterdir() if sd.is_dir() else []:
        m = EP_RE.search(f.name)
        if not m or f.suffix.lower() not in VIDEO_EXT or f.name.startswith("."):
            continue
        if m.group(3):
            return None                       # a multi-episode file in the season: not this case
        out.append((int(m.group(2)), f, _dur_cached(str(f)) or 0))
    out.sort(key=lambda x: x[0])
    if len({n for n, _, _ in out}) != len(out):
        return None                           # two files with the same number - sort that out first
    return out


def twopart_plan(files, eps):
    """files [(n, path, secs)], eps [(n, runtime_min, name)] -> plan or None. Every file and every episode must line
    up: one file per normal episode (length fits), two consecutive files for a double-length episode (their
    lengths add up to it). The plan with the fewest joins wins; none if no join is needed."""
    if len(files) <= len(eps) or not eps:
        return None
    rts = sorted(r for _, r, _ in eps if r)
    typ = (rts[len(rts) // 2] * 60) if rts else sorted(d for _, _, d in files)[len(files) // 2]
    if not typ or any(d <= 0 for _, _, d in files):
        return None
    def exp(e):
        return (e[1] or 0) * 60 or typ
    def double(e):
        return e[1] and e[1] * 60 >= 1.6 * typ
    def one(f, e):
        return 0.6 * exp(e) <= f[2] <= 1.5 * exp(e)
    def two(a, b, e):
        tot = a[2] + b[2]
        return double(e) and all(0.4 * typ <= x[2] <= 1.7 * typ for x in (a, b)) and 0.75 * exp(e) <= tot <= 1.3 * exp(e)
    from functools import lru_cache
    @lru_cache(None)
    def go(i, j):
        if i == len(files) and j == len(eps):
            return ()
        if i >= len(files) or j >= len(eps):
            return None
        best = None
        if one(files[i], eps[j]):
            r = go(i + 1, j + 1)
            if r is not None:
                best = ((i, None, j),) + r
        if i + 1 < len(files) and two(files[i], files[i + 1], eps[j]):
            r = go(i + 2, j + 1)
            if r is not None and (best is None or sum(1 for x in r if x[1] is not None) + 1 < sum(1 for x in best if x[1] is not None)):
                best = ((i, i + 1, j),) + r
        return best
    steps = go(0, 0)
    if not steps or not any(b is not None for _, b, _ in steps):
        return None
    joins, moves = [], []
    for a, b, j in steps:
        n, rt, name = eps[j]
        if b is not None:
            joins.append({"a": str(files[a][1]), "b": str(files[b][1]), "a_secs": files[a][2], "b_secs": files[b][2],
                          "episode": n, "name": name, "runtime": rt})
        elif files[a][0] != n:
            moves.append({"path": str(files[a][1]), "from": files[a][0], "to": n})
    return {"joins": joins, "moves": moves, "files_n": len(files), "eps_n": len(eps)}


def twopart_check(show, year, meta, se, plan, task):
    """Both halves of each join must clearly match the double episode's subtitles."""
    refs = ShowRefs(show, year, meta, {}, task).season(se)
    allok = True
    for jn in plan["joins"]:
        key = (se, jn["episode"])
        if key not in refs:
            jn["check"] = "no subtitles for that episode – check it by eye"
            allok = False
            continue
        for part in ("a", "b"):
            secs = jn[f"{part}_secs"]
            sc, heard = score_bits(transcribe_bits(jn[part], secs), refs)
            ranked = sorted(sc.items(), key=lambda kv: -kv[1])
            best, bs = ranked[0] if ranked else (None, 0)
            sec = ranked[1][1] if len(ranked) > 1 else 0
            jn[f"{part}_match"] = round(sc.get(key, 0) * 100)
            jn[f"{part}_best"] = _tag(best, None) if best else None
            jn[f"{part}_ok"] = bool(heard >= 12 and best == key and bs >= 0.15 and bs >= sec + 0.05)
            allok &= jn[f"{part}_ok"]
    plan["confirmed"] = allok
    return plan


def twopart_scan(only_show=None, task=None):
    """Look through TV Shows (or one show) for seasons that fit the pattern; results go on the Shows page."""
    task = {} if task is None else task
    found = _tp_load()
    dirs = [d for d in sorted(TVSHOWS.iterdir()) if d.is_dir() and not d.name.startswith((".", "_"))] if TVSHOWS.exists() else []
    if only_show:
        dirs = [d for d in dirs if d.name == only_show]
    for k, d in enumerate(dirs):
        task["progress"] = int(100 * k / max(1, len(dirs)))
        m = FOLDER_RE.match(d.name)
        name, year = (m.group("name"), m.group("year")) if m else (d.name, "")
        meta = None
        for sd in sorted(x for x in d.iterdir() if x.is_dir() and re.fullmatch(r"Season \d+", x.name)):
            se = int(sd.name.split()[1])
            key = f"{d.name}|{se}"
            files = _season_files(sd)
            if not files:
                found.pop(key, None)
                continue
            sig = [[str(f), round(secs)] for _, f, secs in files]
            old = found.get(key)
            if old and old.get("sig") == sig and (old.get("plan") or now() - old.get("found", 0) < 30 * 86400):
                continue                       # nothing changed since it was last looked at (a 'no' is re-asked monthly)
            if meta is None:
                meta = _tv_meta(name, year) or {}
            if not meta.get("id"):
                break
            try:
                today = time.strftime("%Y-%m-%d")
                eps = [(e["episode_number"], e.get("runtime"), e.get("name")) for e in tmdb(f"/tv/{meta['id']}/season/{se}").get("episodes", [])
                       if (e.get("air_date") or "0") <= today]
            except Exception:
                continue
            plan = twopart_plan(files, eps)
            if not plan:
                found[key] = {"sig": sig, "found": now()}      # remembered, so TMDb isn't asked again every night
                continue
            task["msg"] = f"{d.name} season {se}: checking the two halves against the subtitles"
            try:
                twopart_check(name, year, meta, se, plan, task)
            except Exception as e:
                plan["confirmed"] = False
                plan["check_error"] = str(e)
            found[key] = {"show": d.name, "season": se, "dir": str(sd), "plan": plan, "sig": sig, "found": now(), "ignored": False}
    with _tp_lock:
        _tp_save(found)
    task["msg"] = f"{len(twopart_list(found))} season(s) with a two-parter to join"
    return found


def twopart_list(found=None):
    out = []
    for k, v in (found if found is not None else _tp_load()).items():
        if v.get("plan") and not v.get("ignored"):
            out.append({**v, "key": k, "sig": None})
    return sorted(out, key=lambda v: (v["show"], v["season"]))


def twopart_ignore(key):
    with _tp_lock:
        d = _tp_load()
        if key in d:
            d[key]["ignored"] = True
            _tp_save(d)
    return {"ok": True}


def twopart_join(key):
    """Join each two-part pair into one file, renumber the rest of the season - as ONE change (one Undo)."""
    ent = _tp_load().get(key)
    if not ent:
        raise ValueError("that suggestion isn't there any more – look again")
    plan, se = ent["plan"], int(ent["season"])
    sd = Path(ent["dir"])
    files = _season_files(sd)
    if not files or [[str(f), round(secs)] for _, f, secs in files] != ent["sig"]:
        raise RuntimeError("the season's files changed since this was worked out – press 🧩 Look for two-parters again")
    busy = {_tdarr_to_local(b) for b in busy_paths()}
    if any(str(f) in busy for _, f, _ in files):
        raise RuntimeError("Tdarr is working on a file in that season – try again when it's done")

    def job(task):
        stamp = time.strftime("%Y%m%d-%H%M%S") + " two-parter"
        root, area = trash_root_for(sd)
        tdir = root / stamp / sd.relative_to(area)
        tdir.mkdir(parents=True, exist_ok=True)
        if os.stat(tdir).st_dev != os.stat(sd).st_dev:
            raise RuntimeError("the trash is on a different disk from this show – nothing was changed")
        pairs = []
        def extras_of(f):     # its subtitles, Jellyfin's thumbnail and trickplay folder, .nfo ...
            return [g for g in sd.iterdir() if g != f and g.name.startswith((f.stem + ".", f.stem + "-"))]
        def retag(name, n):
            return re.sub(r"S\d{1,2}E\d{1,3}", f"S{se:02d}E{n:02d}", name, count=1, flags=re.I)
        # 1) the joined files, made first as hidden files in the season folder (Jellyfin skips dot-files)
        made = []
        for k, jn in enumerate(plan["joins"]):
            a, b = Path(jn["a"]), Path(jn["b"])
            task["msg"] = f"joining {a.name} + {b.name}"
            task["progress"] = int(60 * k / max(1, len(plan["joins"])))
            out = sd / (".joining-" + retag(a.name, jn["episode"]))
            lst = tdir / f".join-{k}.txt"
            lst.write_text(f"file '{a}'\nfile '{b}'\n")
            r = subprocess.run(["nice", "-n", "10", "ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
                                "-map", "0", "-c", "copy"] + (["-movflags", "+faststart"] if a.suffix.lower() in (".mp4", ".m4v") else [])
                               + [str(out)], capture_output=True, text=True, timeout=3600)
            lst.unlink(missing_ok=True)
            got = _dur_cached(str(out)) if out.exists() else 0
            if r.returncode or abs(got - (jn["a_secs"] + jn["b_secs"])) > 5:
                for m_ in made + [out]:
                    Path(m_).unlink(missing_ok=True)
                raise RuntimeError(f"joining {a.name} + {b.name} didn't come out right – nothing was changed")
            made.append((out, sd / retag(a.name, jn["episode"])))
        # 2) the halves (and their subtitles etc.) to the trash; Jellyfin's own folders are hidden in place
        for jn in plan["joins"]:
            for half in (Path(jn["a"]), Path(jn["b"])):
                for g in [half] + extras_of(half):
                    if g.is_dir():
                        h = g.with_name(".old-" + g.name)
                        os.rename(g, h); pairs.append((str(g), str(h)))
                    else:
                        dst = tdir / g.name
                        os.rename(g, dst); pairs.append((str(g), str(dst)))
        # 3) everything after a join moves down, lowest number first (its new number is free by then)
        for mv in sorted(plan["moves"], key=lambda x: x["to"]):
            f = Path(mv["path"])
            for g in [f] + extras_of(f):
                new = g.with_name(retag(g.name, mv["to"]))
                if new.exists():
                    raise RuntimeError(f"{new.name} is in the way – stopped partway; use Undo in 🧾 Changes")
                os.rename(g, new); pairs.append((str(g), str(new)))
        # 4) the joined episodes into place
        for out, final in made:
            os.rename(out, final); pairs.append((str(tdir / ("joined " + final.name)), str(final)))   # Undo bins it
        chown_tree(sd)
        n_j = len(plan["joins"])
        journal_change(time.strftime("twopart-%Y%m%d-%H%M"), ent["show"],
                       f"season {se}: joined {n_j} two-part episode(s), renumbered {len(plan['moves'])}", pairs)
        con = verify_db()
        con.execute("DELETE FROM verify WHERE show=? AND season=?", (ent["show"], se))
        con.commit()
        con.close()
        with _tp_lock:
            d = _tp_load()
            d.pop(key, None)
            _tp_save(d)
        _jf["pending"] = True
        _shows["t"] = 0
        task["msg"] = f"{ent['show']} season {se}: joined {n_j}, renumbered {len(plan['moves'])} – one Undo in 🧾 Changes"
        record("renamed", f"{ent['show']} S{se:02d}: two-parter joined", task["msg"])
    return start_task("twopart", f"{ent['show']} season {se} – joining two-parters", job)


_tp_day = {"d": None}


def maybe_twopart_nightly():
    """Once a night, an hour after the episode check starts (and only when no check is running)."""
    if not setting("verify_nightly") or VERIFY["running"]:
        return
    lt = time.localtime()
    if lt.tm_hour < (int(setting("verify_hour") or 3) + 1) % 24 or _tp_day["d"] == lt.tm_yday:
        return
    if any(t["state"] == "running" and t["kind"] == "twopart" for t in TASKS.values()):
        return
    _tp_day["d"] = lt.tm_yday
    start_task("twopart", "looking for two-part episodes split in two", lambda task: twopart_scan(task=task))


_verify_day = {"d": None}


def maybe_verify_nightly():
    """Each night, check episodes that arrived since the last check (only the new ones)."""
    if not setting("verify_nightly") or VERIFY["running"]:
        return
    lt = time.localtime()
    if lt.tm_hour != int(setting("verify_hour") or 3) or _verify_day["d"] == lt.tm_yday:
        return
    _verify_day["d"] = lt.tm_yday
    try:
        verify_start(only_new=True, quiet=True)
    except Exception as e:
        jlog("nightly verify", e)


# ------------------------------------------------------------------ failed rips not redone yet
# Every ARM job that failed in the last 60 days and hasn't had a successful rip of the same disc since (same disc =
# same volume label, or same title). 'Already ripped' refusals aren't failures. Dismiss hides a disc until it fails again.
FAILED_DISMISS = Path("/mnt/scratch/pipeline-app/failed-dismissed.json")
FAILED_START = Path("/mnt/scratch/pipeline-app/failed-start.json")   # only rips after this job count (set on first run)
_fr_cache = {"t": 0, "d": []}


def _fr_dismissed():
    try:
        return json.loads(FAILED_DISMISS.read_text())
    except Exception:
        return {}


def _disc_keys(j):
    lab = "" if _no_label(j.get("label")) else letters(j.get("label"))
    tit = letters(j.get("title_manual") or j.get("title") or "")
    if tit in ("notidentified", "unknown", "none"):
        tit = ""
    return {k for k in (("L" + lab) if lab else "", ("T" + tit) if tit else "") if k}


def _job_time(j):
    import datetime as _dt
    try:
        return _dt.datetime.fromisoformat(str(j.get("start_time"))[:19]).timestamp()
    except Exception:
        return 0


def failed_rips(days=60, fresh=False):
    if not fresh and now() - _fr_cache["t"] < 60:
        return _fr_cache["d"]
    try:
        con = arm_db()
        try:
            cols = table_cols(con, "job")
            want = [c for c in ("job_id", "title", "title_manual", "year", "video_type", "status", "start_time", "label",
                                "logfile", "devpath", "disctype", "poster_url") if c in cols]
            jobs = [dict(r) for r in con.execute(f"SELECT {','.join(want)} FROM job ORDER BY job_id DESC LIMIT 500")]
        finally:
            con.close()
    except Exception as e:
        jlog("failed rips", repr(e))
        return _fr_cache["d"]
    cutoff = now() - days * 86400
    try:
        start = json.loads(FAILED_START.read_text())
    except Exception:
        # first run: everything already finished is history - only rips from here on (and ones still going) count
        live = [j["job_id"] for j in jobs if str(j.get("status") or "").lower() not in ("success", "fail", "failed", "")]
        start = {"after": (min(live) - 1) if live else max([j["job_id"] for j in jobs] or [0]), "t": now()}
        try:
            FAILED_START.parent.mkdir(parents=True, exist_ok=True)
            FAILED_START.write_text(json.dumps(start))
        except OSError:
            pass
    _fr_cache["since"] = start.get("t")
    for j in jobs:
        j["drive"] = dev_name(j.get("devpath"))
        j["st"] = str(j.get("status") or "").lower()
        j["keys"] = _disc_keys(j)
    failed = [j for j in jobs if j["st"] in ("fail", "failed") and j["job_id"] > start.get("after", 0)
              and _job_time(j) >= cutoff and j["keys"]]
    health = jobhealth_all([j["job_id"] for j in failed])
    groups = {}
    for j in failed:                                        # newest first
        later_ok = any(o["st"] == "success" and o["job_id"] > j["job_id"] and o["keys"] & j["keys"] for o in jobs)
        if later_ok:
            continue
        d = health.get(j["job_id"]) or jobhealth_note(j)
        if (d or {}).get("tag") == "Already ripped":
            continue
        g = next((g for g in groups.values() if g["keys"] & j["keys"]), None)
        if g is None:
            name = j.get("title_manual") or j.get("title")
            if _no_label(name) or letters(name or "") == "notidentified":
                name = j.get("label") or f"job #{j['job_id']}"
            g = groups[j["job_id"]] = {"key": sorted(j["keys"])[0], "keys": set(j["keys"]), "job_id": j["job_id"],
                                       "title": clean_name(str(name)), "year": j.get("year"), "type": j.get("video_type"),
                                       "label": j.get("label"), "drive": j["drive"], "when": _job_time(j),
                                       "tag": (d or {}).get("tag") or "Failed", "hint": (d or {}).get("hint"),
                                       "poster": j.get("poster_url"), "tries": 0, "drives": []}
        g["keys"] |= j["keys"]
        g["tries"] += 1
        if j["drive"] and j["drive"] not in g["drives"]:
            g["drives"].append(j["drive"])
    active = [j for j in jobs if j["st"] not in ("success", "fail", "failed", "")]
    dis = _fr_dismissed()
    out = []
    for g in groups.values():
        if any(dis.get(k, 0) >= g["job_id"] for k in g["keys"]):
            continue
        g["ripping_now"] = any(a["keys"] & g["keys"] for a in active)
        g["keys"] = sorted(g["keys"])
        out.append(g)
    out.sort(key=lambda g: -g["job_id"])
    _fr_cache.update(t=now(), d=out)
    return out


def failed_dismiss(keys, job_id):
    d = _fr_dismissed()
    for k in keys:
        d[str(k)] = max(int(job_id), int(d.get(str(k), 0)))
    FAILED_DISMISS.parent.mkdir(parents=True, exist_ok=True)
    FAILED_DISMISS.write_text(json.dumps(d))
    _fr_cache["t"] = 0
    return {"ok": True}


# ------------------------------------------------------------------ redo list (discs to rip again)
REDO_FILE = Path("/mnt/scratch/pipeline-app/redo.json")
REDO_SEED = [
    ("Friends season 1 – disc 2", "MakeMKV couldn't open it the first time (0 titles) – episodes 7 onwards"),
    ("Friends season 1 – disc 3", "first 7 titles were overwritten – re-rip for the remaining episodes"),
    ("Insomnia", "encode came out 12 min short – re-rip and re-encode"),
    ("Seinfeld season 2", "redo"),
    ("Seinfeld S03E10", "redo this episode"),
    ("Spider-Man", "disc needs exchanging"),
    ("Interstellar 4K", "drive won't load this disc – try it in another player / exchange it"),
]
_redo_lock = threading.Lock()


def redo_match(title):
    """The open redo-list item this disc is for, if any (matched on the title's letters)."""
    t = letters(re.sub(r"\(\d{4}\)", "", str(title or "")))
    if len(t) < 3:
        return None
    for it in redo_load():
        if it.get("done"):
            continue
        it_t = letters(re.sub(r"\b(4k|uhd|blu-?ray|dvd|disc \d+|season \d+|s\d+(e\d+)?)\b", "", it["title"].lower()))
        if it_t and (it_t in t or t in it_t):
            return {"id": it["id"], "title": it["title"], "note": it.get("note", "")}
    return None


def _redo_open():
    try:
        return sum(1 for x in redo_load() if not x.get("done"))
    except Exception:
        return 0


def redo_load():
    if not REDO_FILE.exists():
        items = [{"id": uuid.uuid4().hex[:8], "title": t, "note": n, "added": now(), "done": None} for t, n in REDO_SEED]
        redo_save(items)
        return items
    try:
        return json.loads(REDO_FILE.read_text())
    except Exception:
        return []


def redo_save(items):
    REDO_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = REDO_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, indent=1))
    os.replace(tmp, REDO_FILE)


def redo_update(b):
    with _redo_lock:
        items = redo_load()
        act = b.get("action")
        if act == "add":
            title = str(b.get("title", "")).strip()
            if not title:
                raise ValueError("what needs redoing?")
            items.insert(0, {"id": uuid.uuid4().hex[:8], "title": title, "note": str(b.get("note", "")).strip(),
                             "added": now(), "done": None})
        else:
            it = next((x for x in items if x["id"] == b.get("id")), None)
            if not it:
                raise ValueError("not found")
            if act == "done":
                it["done"] = None if it.get("done") else now()
            elif act == "delete":
                items.remove(it)
            elif act == "edit":
                it["title"] = str(b.get("title", it["title"])).strip() or it["title"]
                it["note"] = str(b.get("note", it["note"])).strip()
        redo_save(items)
        return items


# ------------------------------------------------------------------ Tdarr controls
# Where Tdarr's job reports can be read from the Ripper, newest wins: the P366 server's reports (a read-only share
# mounted here), then RipperNode's own logs, then the old Ripper Tdarr's folders (reports from before the move).
TDARR_REPORT_DIRS = [Path(x) for x in E("TDARR_REPORT_DIRS", "/mnt/scratch/tdarr/p366/reports:/mnt/scratch/tdarr/node-logs:"
                                           "/mnt/scratch/tdarr/server:/mnt/scratch/tdarr/logs").split(":") if x]


def tdarr_report(file):
    """Tdarr's job report for a file (why it failed), from the P366's report share or RipperNode's logs."""
    name = base_name(file)
    stem = Path(name).stem
    cands = []
    for root in TDARR_REPORT_DIRS:
        if not root.exists():
            continue
        for dp, dns, fns in os.walk(root):
            dns[:] = [d for d in dns if d not in ("node_modules", "assets", "Backups", "samples")]
            if "report" not in dp.lower() and "log" not in dp.lower():
                continue
            for fn in fns:
                p = Path(dp) / fn
                try:
                    st = p.stat()
                except OSError:
                    continue
                if st.st_size < 5_000_000 and now() - st.st_mtime < 14 * 86400:
                    cands.append((st.st_mtime, p))
    cands.sort(reverse=True)
    for _, p in cands[:400]:
        try:
            txt = p.read_text("utf-8", "replace")
        except OSError:
            continue
        if stem in txt:
            lines = txt.splitlines()
            hits = [i for i, l in enumerate(lines) if stem in l]
            if p.suffix == ".log" and len(lines) > 300:   # a shared log: just the part about this file
                lines = lines[max(0, hits[-1] - 40): hits[-1] + 160]
            important = [l for l in lines if re.search(r"error|fail|not found|no such|invalid|cannot|unable|exit code|code: [1-9]", l, re.I)]
            where = str(p).replace("/mnt/scratch/tdarr/p366/reports", "P366 Tdarr").replace("/mnt/scratch/", "Ripper SSD/")
            return {"found": where, "important": important[-25:], "lines": lines[-250:]}
    looked = [str(r) for r in TDARR_REPORT_DIRS if r.exists()]
    return {"found": None, "searched": looked,
            "hint": ("No job report mentioning this file was found. " if any("p366" in x for x in looked) else
                     "The P366's job reports aren't shared with the Ripper yet, so only RipperNode's logs were searched. ")
                    + "Open Tdarr → Status → Transcode: Error/Cancelled → Report."}


def tdarr_clear(files):
    """✕ Clear failed transcodes: forget them in Tdarr (its error list) - the files themselves aren't touched.
    For failures that don't matter any more (the file moved, a broken leftover). Tdarr re-adds a file that's
    still there on its next library scan, so a real file can't be lost track of."""
    ok, errs = 0, []
    for f in files:
        try:
            tdarr("FileJSONDB", "removeOne", {"docID": f})
            ok += 1
        except Exception as e:
            errs.append(f"{base_name(f)}: {e}")
    _tdarr_cache["t"] = 0
    return {"ok": not errs, "cleared": ok, "errors": errs}


def tdarr_requeue(files):
    ok, errs = 0, []
    for f in files:
        try:
            tdarr("FileJSONDB", "update", {"docID": f, "obj": {"TranscodeDecisionMaker": "Queued"}})
            ok += 1
        except Exception as e:
            errs.append(f"{base_name(f)}: {e}")
    _tdarr_cache["t"] = 0
    return {"ok": not errs, "requeued": ok, "errors": errs}


def tdarr_bump(f):
    tdarr("FileJSONDB", "update", {"docID": f, "obj": {"bumped": int(now() * 1000)}})
    _tdarr_cache["t"] = 0
    return {"ok": True}


def tdarr_pause(node_id, paused):
    h = {"x-api-key": TDARR_KEY} if TDARR_KEY else {}
    http_json(f"{TDARR_URL}/api/v2/update-node", "POST",
              {"data": {"nodeID": node_id, "nodeUpdates": {"nodePaused": bool(paused)}}}, h)
    _tdarr_cache["t"] = 0
    return {"ok": True}


# ------------------------------------------------------------------ 4K traffic control for Tdarr's two nodes
# Tdarr's free version can't send a file to a particular node, so the app steers it (every 10 s):
#   the P366 always runs tdarr_big_workers (2) encode workers, but never two 4K at once (~6 GB each)
#   the Ripper's node only does health checks - except while the P366 is on a 4K, when it gets 1 encode worker
#     (4K allowed) so the queue keeps moving; afterwards back to 0 (whatever it's encoding finishes)
#   so the P366's second worker doesn't pick up a second 4K, a TV/DVD file is moved ahead of the 4K (unless the
#     Ripper's node is free to take it); with nothing but 4K left, the P366 drops to 1 worker until that passes
# A setting is only changed when its target changes, so what you set by hand in between is left alone.
_TW = {"t": 0, "big": None, "small": None, "note": None, "bumped": None}


def _is4k(h):
    try:
        return float(h) >= 1600
    except (TypeError, ValueError):
        return False


def tdarr_alter_workers(node_id, want, have, kind="transcodecpu"):
    h = {"x-api-key": TDARR_KEY} if TDARR_KEY else {}
    step = "increase" if want > have else "decrease"
    for _ in range(abs(int(want) - int(have))):
        http_json(f"{TDARR_URL}/api/v2/alter-worker-limit", "POST",
                  {"data": {"nodeID": node_id, "process": step, "workerType": kind}}, h)
    _tdarr_cache["t"] = 0


def _set_workers(node, name, key, want, why):
    lim = (node.get("workerLimits") or {}).get("transcodecpu")
    if lim is None:
        if not _TW["note"]:
            _TW["note"] = f"Tdarr didn't report {name}'s worker counts, so the app can't steer them"
            tidy_note("⚠ " + _TW["note"])
        return
    if want != _TW[key]:
        _TW[key] = want
        if int(lim) != want:
            tdarr_alter_workers(node["_id"], want, int(lim))
            tidy_note(f"🎞 {name}: {want} encode worker{'s' if want != 1 else ''} – {why}")
            jlog("tdarr workers:", name, want, why)


def tdarr_worker_watch():
    if not setting("tdarr_auto_workers") or now() - _TW["t"] < 10:
        return
    _TW["t"] = now()
    _tdarr_cache["t"] = 0
    st = tdarr_status()
    if st.get("error"):
        return
    bn, sn = setting("tdarr_big_node"), setting("tdarr_small_node")
    nodes = {(n.get("nodeName") or n.get("_id")): n for n in tdarr_nodes()}
    big, small = nodes.get(bn), nodes.get(sn)
    if not big:
        return
    full = max(1, int(setting("tdarr_big_workers")))
    q = st.get("queue") or []
    head4k = [_is4k(x.get("height")) for x in q[:2]] + [False, False]
    others = [x for x in q if not _is4k(x.get("height"))]
    tv = [x for x in others if str(x.get("file") or "").startswith("/tvready/")]
    on_big = [w for w in st["workers"] if w.get("node") == bn]
    on_small = [w for w in st["workers"] if w.get("node") == sn]
    big4k = any(_is4k(w.get("height")) for w in on_big)
    want_small = 1 if (small and big4k) else 0
    small_paused = bool(small and (small.get("nodePaused") or (small.get("config") or {}).get("nodePaused")))
    ripper_free = bool(small) and want_small == 1 and not on_small and not small_paused
    big_free = len(on_big) < full
    want_big, why_big = full, "no second 4K in the way"
    hazard = ((big4k and head4k[0] and (big_free or not ripper_free))            # its next pick would be a 2nd 4K
              or (not big4k and head4k[0] and head4k[1] and full - len(on_big) >= 2))   # two free, two 4K next
    if hazard:
        if others:
            pick = (tv or others)[0]["file"]
            if pick != _TW["bumped"]:
                _TW["bumped"] = pick
                tdarr_bump(pick)
                jlog("tdarr: moved ahead of a 4K so the P366 doesn't start a second one:", pick)
        else:
            want_big, why_big = max(1, len(on_big)), "only 4K is left and it's already on one – no second 4K"
    _set_workers(big, bn, "big", want_big, why_big)
    if small:
        _set_workers(small, sn, "small", want_small,
                     "the P366 is on a 4K – the Ripper's node helps out" if want_small else "no 4K on the P366 – back to health checks only")


def base_name(p):
    return str(p).rsplit("/", 1)[-1]


# ------------------------------------------------------------------ Jellyfin
_jf = {"last_scan": 0, "pending": False, "seen_recent": None}


def jellyfin(path, method="GET", params=None, raw=False):
    url, key = setting("jellyfin_url").rstrip("/"), setting("jellyfin_api_key")
    if not url or not key:
        raise RuntimeError("Jellyfin URL / API key not set (Settings tab)")
    q = ("?" + urllib.parse.urlencode(params)) if params else ""
    req = urllib.request.Request(f"{url}{path}{q}", method=method, data=b"" if method == "POST" else None,
                                 headers={"Authorization": f'MediaBrowser Token="{key}"',  # Jellyfin 10.11+
                                          "X-Emby-Token": key, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        body = r.read()
        if raw:
            return body, r.headers.get("Content-Type", "image/jpeg")
        return json.loads(body) if body else None


def jellyfin_scan(reason=""):
    jellyfin("/Library/Refresh", "POST")
    _jf["last_scan"] = now()
    _jf["pending"] = False
    tidy_note("Jellyfin library scan started" + (f" ({reason})" if reason else ""))


def jellyfin_recent():
    r = jellyfin("/Items", params={"Recursive": "true", "SortBy": "DateCreated", "SortOrder": "Descending",
                                   "IncludeItemTypes": "Movie,Episode", "Limit": 12,
                                   "Fields": "DateCreated,ProductionYear"})
    pub = (setting("jellyfin_public_url") or setting("jellyfin_url")).rstrip("/")
    return [{"id": i["Id"], "name": i.get("Name"), "series": i.get("SeriesName"), "season": i.get("ParentIndexNumber"),
             "episode": i.get("IndexNumber"), "year": i.get("ProductionYear"), "type": i.get("Type"),
             "added": i.get("DateCreated"), "link": f"{pub}/web/#/details?id={i['Id']}"}
            for i in (r or {}).get("Items", [])]


def jellyfin_watch():
    """Ask Jellyfin to scan shortly after new encodes land."""
    if not setting("jellyfin_auto_scan") or not setting("jellyfin_api_key"):
        return
    td = _tdarr_cache.get("data") or {}
    recent = {x["file"] for x in td.get("recent", [])}
    if _jf["seen_recent"] is None:
        _jf["seen_recent"] = recent
        return
    if recent - _jf["seen_recent"]:
        _jf["pending"] = True
        _jf["seen_recent"] = recent
    if _jf["pending"] and now() - _jf["last_scan"] > 300:
        try:
            jellyfin_scan("new encodes")
        except Exception as e:
            jlog("jellyfin scan failed", e)
            _jf["pending"] = False


# ------------------------------------------------------------------ "where is it?" search
def where_is(q):
    want = letters(q)
    if len(want) < 2:
        return []
    hits = []

    def add(stage, label, path="", t=None, extra=""):
        hits.append({"stage": stage, "label": label, "path": path, "t": t, "extra": extra})
    for j in arm_jobs(60).get("jobs", []):
        if want in letters(f"{j.get('title')} {j.get('label')}"):
            add("ARM job", f"#{j['job_id']} {j.get('title')} ({j.get('year') or '?'})", "", None,
                f"{j.get('status')} · {j.get('video_type')} · {str(j.get('start_time') or '')[:16]}")
    for key, label, root in STAGES:
        for v in list_videos(root):
            if want in letters(v["rel"]):
                add(label, v["rel"], v["path"], v["mtime"])
    for r in organiser_runs(200):
        if want in letters(r["title"]):
            add("TV organiser", r["title"], "", None, f"{r['start']} · {len(r['matched'])} matched, {len(r['unmatched'])} unmatched")
    td = _tdarr_cache.get("data") or tdarr_status()
    for group, name in (("workers", "Encoding now"), ("queue", "Tdarr queue"), ("errors", "Tdarr error"), ("recent", "Tdarr finished")):
        for w in td.get(group, []):
            if want in letters(str(w.get("file"))):
                add(name, base_name(w.get("file")), str(w.get("file")), None,
                    f"{round(w['percentage'])}%" if w.get("percentage") is not None else str(w.get("status") or ""))
    for root, label in ((MOVIES, "Movies"), (TVSHOWS, "TV Shows")):
        if root.exists():
            for d in root.iterdir():
                if want in letters(d.name):
                    vids = list_videos(d)
                    add(f"In library – {label}", d.name, str(d), max([v["mtime"] for v in vids] or [d.stat().st_mtime]),
                        f"{len(vids)} video file(s)")
    for d in (RIPS / "movies", RIPS / "tv"):
        if d.exists():
            for x in d.iterdir():
                if want in letters(x.name):
                    add("Backlog source (_rips)", x.name, str(x), x.stat().st_mtime)
    return hits[:80]


# ------------------------------------------------------------------ history database (survives restarts)
HISTORY_DB = Path(E("HISTORY_DB", "/mnt/scratch/pipeline-app/history.db"))
_hist_lock = threading.Lock()


def hist_db():
    HISTORY_DB.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(HISTORY_DB, timeout=10)
    con.execute("""CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, ts REAL, kind TEXT, title TEXT,
                   detail TEXT, size_before REAL, size_after REAL)""")
    con.execute("CREATE INDEX IF NOT EXISTS ev_ts ON events(ts)")
    con.execute("""CREATE TABLE IF NOT EXISTS speed(cls TEXT PRIMARY KEY, fps REAL, n INTEGER)""")
    con.execute("""CREATE TABLE IF NOT EXISTS extras(job_id INTEGER PRIMARY KEY, title TEXT, year TEXT, folder TEXT,
                   state TEXT, created REAL, data TEXT)""")
    return con


def record(kind, title, detail="", before=None, after=None):
    with _hist_lock:
        con = hist_db()
        con.execute("INSERT INTO events(ts,kind,title,detail,size_before,size_after) VALUES(?,?,?,?,?,?)",
                    (now(), kind, title, detail, before, after))
        con.commit()
        con.close()


def history(limit=60, since=None):
    con = hist_db()
    q = "SELECT ts,kind,title,detail,size_before,size_after FROM events"
    rows = con.execute(q + (" WHERE ts>=? ORDER BY ts DESC LIMIT ?" if since else " ORDER BY ts DESC LIMIT ?"),
                       ((since, limit) if since else (limit,))).fetchall()
    con.close()
    return [dict(zip(("ts", "kind", "title", "detail", "before", "after"), r)) for r in rows]


def stats(days=7):
    since = now() - days * 86400
    con = hist_db()
    rows = con.execute("SELECT kind, COUNT(*), SUM(COALESCE(size_before,0)-COALESCE(size_after,0)) FROM events "
                       "WHERE ts>=? GROUP BY kind", (since,)).fetchall()
    per_day = con.execute("SELECT date(ts,'unixepoch','localtime') d, COUNT(*) FROM events WHERE kind='encoded' "
                          "AND ts>=? GROUP BY d ORDER BY d", (since,)).fetchall()
    total_saved = con.execute("SELECT SUM(COALESCE(size_before,0)-COALESCE(size_after,0)) FROM events "
                              "WHERE kind='encoded'").fetchone()[0] or 0
    con.close()
    by = {k: {"count": c, "saved_gb": round(sv or 0, 1)} for k, c, sv in rows}
    return {"days": days, "by_kind": by, "encodes_per_day": per_day, "total_saved_gb": round(total_saved, 1)}


# ------------------------------------------------------------------ notifications: the app is the only sender
def notify(kind, text):
    """kind: 'error' | 'ready' | 'info'. Respects the user's notification switches."""
    if kind == "error" and not setting("notify_errors"):
        return
    if kind == "ready" and not setting("notify_ready"):
        return
    if kind == "info" and not setting("notify_info"):
        return
    tg(text)


def group_key(path):
    """What a finished file belongs to, for one 'Ready' message per title."""
    p = "/" + str(path).lstrip("/")
    m = re.search(r"/([^/]+)/Season (\d+)/", p)
    if m:
        return f"tv|{m.group(1)}|{int(m.group(2))}", f"{m.group(1)} – Season {int(m.group(2))}"
    m = re.search(r"/([^/]+ \(\d{4}\))/[^/]+$", p)
    if m:
        name = m.group(1)
        fm = FOLDER_RE.match(name)
        if fm and looks_dashed(fm["name"]):
            name = f"{fm['name'].replace('-', ' ').strip()} ({fm['year']})"
        q = re.search(r" - (2160p|1080p)\.mkv$", p)
        return f"movie|{m.group(1)}", name + (f" · {q.group(1)}" if q else "")
    return f"other|{base_name(p)}", base_name(p)


_W = {"init": False, "arm": {}, "td_err": set(), "td_ok": set(), "groups": {}, "pending_src": {},
      "org_pos": 0, "dup_done": set(), "digest_day": None}


def watch_events():
    """Turn changes in ARM / organiser / Tdarr into history rows and (few) notifications."""
    first = not _W["init"]
    # --- ARM jobs
    for j in arm_jobs(10).get("jobs", []):
        jid, st = j["job_id"], (j.get("status") or "").lower()
        prev = _W["arm"].get(jid)
        _W["arm"][jid] = st
        reading = isinstance(PRECHECK.get(jid), dict) and PRECHECK[jid].get("state") == "reading"
        if reading and ("wait" not in st or (j.get("wait_until") and j["wait_until"] - now() < 45)):
            stop_precheck(f"job #{jid} is about to rip")
        if "wait" in st and j.get("active"):
            try:
                enrich_jobs([j])
                if not auto_tv_ident(j):
                    precheck_disc(j)
            except Exception as e:
                jlog("precheck failed", e)
        if first or prev == st:
            continue
        title = f"{j.get('title') or j.get('label')}" + (f" ({j['year']})" if j.get("year") else "")
        diag = None
        if st in ("fail", "failed", "success"):
            try:
                diag = jobhealth_note(j)
            except Exception as e:
                jlog("job diagnosis failed", jid, repr(e))
        if st in ("fail", "failed") and "pipeline app" not in str(j.get("errors") or ""):
            why = f"{diag['tag']} – {diag['hint']}" if diag and diag.get("tag") else str(j.get("errors") or "")
            record("rip_failed", title, why)
            notify("error", f"❌ Rip failed: {title}\n{why[:220] or 'see ARM log'}")
        elif st == "success":
            record("ripped", title, j.get("video_type") or "")
            if j.get("video_type") == "series" and setting("match_when_ripped"):
                _W.setdefault("match_soon", []).append((now(), j.get("path") or "", title))
            if setting("notify_rip_done"):
                took = f" in {j['job_length']}" if j.get("job_length") else ""
                if extras_get(jid):
                    nxt = "extras will be ready to review in the app shortly"
                elif j.get("video_type") == "series":
                    nxt = "next: matching episodes, then encoding"
                else:
                    nxt = "next: encoding in Tdarr"
                tg(f"💿 Rip done: {title}{took} – you can take the disc out.\n{nxt}")
        if "wait" in st:
            check_duplicate(j)
            try:
                quality_guard(j)
            except Exception as e:
                jlog("quality guard failed", e)
    # --- organiser log (new lines only)
    try:
        size = TVLOG.stat().st_size
    except FileNotFoundError:
        size = 0
    if first or size < _W["org_pos"]:
        _W["org_pos"] = size
    elif size > _W["org_pos"]:
        with open(TVLOG, "rb") as f:
            f.seek(_W["org_pos"])
            new = f.read().decode("utf-8", "replace").splitlines()
        _W["org_pos"] = size
        unmatched, title = 0, None
        for line in new:
            m = LOGLINE.match(line)
            if not m:
                continue
            kind, rest = m.group(2), m.group(3)
            if kind == "START":
                title = rest.split("->")[-1].split("(TMDb")[0].strip()
            elif kind == "UNMATCHED":
                unmatched += 1
            elif kind == "DONE":
                record("organised", rest, f"{unmatched} unmatched")
                if unmatched:
                    notify("error", f"⚠️ {unmatched} episode(s) of {rest} couldn't be identified – open Unmatched in the app")
                unmatched = 0
            elif kind in ("ERROR", "TIMEOUT"):
                record("organiser_error", title or "TV organiser", rest)
                notify("error", f"❌ TV organiser: {rest[:200]}")
            elif kind == "WAITING":
                notify_once("org_wait|" + rest[:80], f"⏸ TV organiser waiting: {rest[:200]}", True, setting("notify_errors"))
    # --- Tdarr
    td = tdarr_status()
    for w in td.get("workers", []):
        if w.get("file"):
            _W["pending_src"][w["file"]] = {"src": w.get("src_gb"), "out": w.get("output")}
        if w.get("fps"):
            try:
                learn_speed("4k" if "2160p" in str(w.get("output") or "") else "hd", float(w["fps"]))
            except (TypeError, ValueError):
                pass
    errs = {e["file"] for e in td.get("errors", [])}
    oks = {r["file"]: r for r in td.get("recent", [])}
    if td.get("error"):
        pass  # Tdarr unreachable – don't treat as changes
    elif first or not _W.get("td_seeded"):
        _W["td_err"], _W["td_ok"], _W["td_seeded"] = errs, set(oks), True
    else:
        for f in errs - _W["td_err"]:
            record("encode_failed", base_name(f), f)
            notify("error", f"❌ Encode failed: {base_name(f)}\nRequeue it from the Tdarr tab.")
        for f in set(oks) - _W["td_ok"]:
            info = _W["pending_src"].pop(f, {}) or {}
            out = info.get("out")
            before = info.get("src") or oks[f].get("size_gb")
            after = None
            if out:
                try:
                    after = round(os.path.getsize(Path("/mnt/media") / out) / 1e9, 2)
                except OSError:
                    pass
            record("encoded", base_name(out or f), out or f, before, after)
            key, label = group_key(out or f)
            g = _W["groups"].setdefault(key, {"label": label, "files": 0, "last": 0, "saved": 0.0, "match": key.split("|")[1]})
            g["files"] += 1
            g["last"] = now()
            if before and after:
                g["saved"] += before - after
        _W["td_err"], _W["td_ok"] = errs, set(oks)
    # one "Ready" per title once nothing more of it is queued/encoding and it's been quiet for 10 min
    busy = " ".join(str(x.get("file")) for x in td.get("queue", []) + td.get("workers", []))
    busy += " " + " ".join(str(p) for p in list_videos(READY))
    for key, g in list(_W["groups"].items()):
        still_busy = letters(g["match"])[:12] in letters(busy)
        if now() - g["last"] < 600 or (still_busy and now() - g["last"] < 6 * 3600):
            continue
        extra = f" ({g['files']} episodes)" if key.startswith("tv|") and g["files"] > 1 else ""
        saved = f" · saved {g['saved']:.1f} GB" if g["saved"] > 0.5 else ""
        notify("ready", f"✅ Ready in Jellyfin: {g['label']}{extra}{saved}")
        del _W["groups"][key]
    _W["init"] = True
    maybe_digest()


# ------------------------------------------------------------------ "you already have this" check
def library_match(title, year):
    """Find an existing Movies folder for this title (exact title, year ±1)."""
    if not MOVIES.exists():
        return None
    want = letters(re.sub(r"-+", " ", title or ""))
    for d in MOVIES.iterdir():
        m = FOLDER_RE.match(d.name)
        if d.is_dir() and m and letters(m["name"]) == want and (not year or abs(int(m["year"]) - int(year)) <= 1):
            vids = [v for v in d.iterdir() if v.is_file() and v.suffix.lower() in VIDEO_EXT]
            res = max((file_res(v) for v in vids), default=0)
            q = [f"{res}p"] if res else sorted({x.group(1) for v in vids for x in [re.search(r" - (2160p|1080p)\.mkv$", v.name)] if x})
            if not res and q:
                res = int(q[-1][:-1])
            return {"folder": d.name, "files": len(vids), "quality": q or ["older copy"], "res": res}
    return None


def res_class(w, h):
    """Nominal resolution of a video, by width first (a cropped 2.39:1 4K film is 3840x1600)."""
    if not w and not h:
        return 0
    if w >= 3000 or h >= 1600:
        return 2160
    if w >= 1700 or h >= 900:
        return 1080
    if w >= 1100 or h >= 650:
        return 720
    return 480


def file_res(path):
    """2160/1080/720/480 for a library file (0 if it can't be read). probe() caches by size+mtime."""
    try:
        v = next((x for x in probe(str(path)).get("streams", []) if x.get("codec_type") == "video"), None)
        return res_class(int(v.get("width") or 0), int(v.get("height") or 0)) if v else 0
    except Exception:
        return 0


def disc_res(j):
    """(resolution, sure) for the disc in a job: DVDs are 480p; a Blu-ray's own size comes from our title check
    (MakeMKV reports it) or a 4K/UHD hint; failing that it's taken as 1080p but not sure."""
    dt = str(j.get("disctype") or "").lower()
    if dt == "dvd":
        return 480, True
    if any(k in dt for k in ("uhd", "4k")) or re.search(r"(^|[^a-z0-9])(4k|uhd)([^a-z0-9]|$)", str(j.get("label") or ""), re.I):
        return 2160, True
    pc = PRECHECK.get(j.get("job_id")) or {}
    ts = [t for t in pc.get("titles") or [] if t.get("w")]
    if ts:
        pick = pc.get("best") or pc.get("arm_pick") or max(ts, key=lambda t: t["dur"])
        t = next((x for x in ts if x["id"] == pick.get("id")), None) or max(ts, key=lambda t: t["dur"])
        return res_class(t["w"], t["h"]), True
    if "blu" in dt:
        return 1080, False
    return 0, False


_qual_done = set()


def quality_guard(j):
    """While ARM counts down on a film you already have: compare the disc's resolution with your copy.
    Better -> note it and let it rip. Same -> the usual 'already in your library' warning. Worse -> abandon and
    eject (setting 'block_lower_quality'), so a 1080p Blu-ray never replaces a 4K copy."""
    jid = j.get("job_id")
    if jid in _qual_done or j.get("video_type") == "series" or extras_get(jid):
        return
    yr = str(j.get("year") or "")[:4]
    hit = library_match(j.get("title"), yr if yr.isdigit() else "")
    if not hit or not hit.get("res") or redo_match(j.get("title")):
        _qual_done.add(jid)
        return
    d, sure = disc_res(j)
    pc = PRECHECK.get(jid) or {}
    left = (j.get("wait_until") or 0) - now()
    if not sure and pc.get("state") == "reading" and left > 40:
        return                            # our title check is still reading the disc – decide when it's done
    _qual_done.add(jid)
    if not d:
        return
    have, title = hit["res"], f"{j.get('title')}" + (f" ({yr})" if yr else "")
    if d > have:
        tidy_note(f"ARM job #{jid}: {title} is in your library in {have}p – this disc is {d}p, an upgrade, so it rips")
        notify("info", f"⬆️ {title}: you have it in {have}p – this disc is {d}p, so it's ripping as an upgrade. "
                       f"Clear the old copy with Cleanup once the new one is in.")
    elif d == have:
        if setting("notify_duplicate"):
            tg(f"📀 Already in your library: {hit['folder']} ({have}p) – this disc is the same quality.\n"
               f"Abandon the rip in the app if you don't need another copy.")
    elif d < have:
        if not sure:
            notify("error", f"⚠️ {title}: you already have it in {have}p, and this disc looks like {d}p (not confirmed). "
                            f"Abandon it in the app if it's not an upgrade.")
            return
        if not setting("block_lower_quality"):
            notify("error", f"⚠️ {title}: you already have it in {have}p – this disc is only {d}p.")
            return
        try:
            arm_abandon(jid)
        except Exception as e:
            jlog("quality guard: couldn't abandon", jid, repr(e))
            notify("error", f"⚠️ {title}: you already have it in {have}p – this disc is only {d}p. "
                            f"Couldn't stop the rip – abandon it in the app.")
            return
        tidy_note(f"ARM job #{jid}: {title} is already in your library in {have}p – this disc is {d}p, so the rip was "
                  f"stopped and the disc ejected")
        notify("error", f"⛔ {title}: you already have it in {have}p, and this disc is {d}p – stopped the rip and ejected "
                        f"it. To rip it anyway, turn off 'Stop lower-quality copies' in Settings and put it back in.")


def check_duplicate(j):
    if j["job_id"] in _W["dup_done"] or j.get("video_type") == "series":
        return
    _W["dup_done"].add(j["job_id"])
    yr = str(j.get("year") or "")[:4]
    hit = library_match(j.get("title"), yr if yr.isdigit() else "")
    if hit and redo_match(j.get("title")):
        tidy_note(f"Re-rip from the redo list: {j.get('title')} (old copy: {hit['folder']})")
        return
    if hit and hit.get("res"):
        tidy_note(f"Already in library: {hit['folder']} ({', '.join(hit['quality'])})")
        return                            # quality_guard() tells you better/same/worse once it knows the disc
    if hit:
        j_q = "4K" if "uhd" in str(j.get("disctype") or "").lower() or "4k" in str(j.get("label") or "").lower() else ""
        tidy_note(f"Already in library: {hit['folder']} ({', '.join(hit['quality'])})")
        if setting("notify_duplicate"):
            tg(f"📀 Already in your library: {hit['folder']} ({', '.join(hit['quality'])}).\n"
               f"Abandon the rip in the app if you don't need {('a ' + j_q + ' ') if j_q else 'another '}copy.")


def enrich_jobs(jobs):
    for j in jobs:
        try:
            x = extras_get(j["job_id"])
            j["extras"] = x["state"] if x else None
            j["duplicate"] = duplicate_info(j) if j.get("active") and not x else None
            if j["duplicate"]:
                r = redo_match(j.get("title"))
                if r:                       # it's on the redo list: you know you have it, that's the point
                    j["duplicate"], j["redo"] = None, r
            j["precheck"] = PRECHECK.get(j["job_id"])
        except Exception:
            pass
    return jobs


def duplicate_info(j):
    yr = str(j.get("year") or "")[:4]
    if j.get("video_type") == "series":
        return None
    hit = library_match(j.get("title"), yr if yr.isdigit() else "")
    if hit:
        d, sure = disc_res(j)
        hit["disc"], hit["disc_sure"] = d, sure
    return hit


# ------------------------------------------------------------------ queue finish estimate
DEFAULT_FPS = {"hd": 28.0, "4k": 5.0}


def learn_speed(cls, fps):
    with _hist_lock:
        con = hist_db()
        r = con.execute("SELECT fps,n FROM speed WHERE cls=?", (cls,)).fetchone()
        if r:
            n = min(r[1] + 1, 200)
            con.execute("UPDATE speed SET fps=?, n=? WHERE cls=?", (r[0] + (fps - r[0]) / n, n, cls))
        else:
            con.execute("INSERT INTO speed VALUES(?,?,1)", (cls, fps))
        con.commit()
        con.close()


def speeds():
    con = hist_db()
    out = dict(DEFAULT_FPS)
    out.update({c: f for c, f in con.execute("SELECT cls,fps FROM speed")})
    con.close()
    return out


def _eta_secs(s):
    try:
        parts = [int(x) for x in str(s).split(":")]
        while len(parts) < 3:
            parts.insert(0, 0)
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    except Exception:
        return 0


def queue_eta(td=None):
    td = td or tdarr_status()
    sp = speeds()
    secs, unknown = 0, 0
    for w in td.get("workers", []):
        secs += _eta_secs(w.get("eta"))
    for q in td.get("queue", []):
        if not q.get("duration"):
            unknown += 1
            continue
        cls = "4k" if (q.get("height") or 0) >= 1600 else "hd"
        secs += q["duration"] * 23.976 / sp[cls]
    if unknown:  # assume an average 1080p movie for items without probe data
        secs += unknown * 7200 * 23.976 / sp["hd"]
    return {"seconds": int(secs), "finish": now() + secs if secs else None, "items": len(td.get("queue", [])) + len(td.get("workers", [])),
            "unknown": unknown, "fps": {k: round(v, 1) for k, v in sp.items()}}


# ------------------------------------------------------------------ daily digest
def maybe_digest():
    if not setting("daily_digest"):
        return
    lt = time.localtime()
    day = time.strftime("%Y-%m-%d", lt)
    if lt.tm_hour != int(setting("daily_digest_hour")) or _W["digest_day"] == day:
        return
    _W["digest_day"] = day
    since = now() - 86400
    ev = history(500, since)
    c = lambda k: sum(1 for e in ev if e["kind"] == k)
    saved = sum((e["before"] or 0) - (e["after"] or 0) for e in ev if e["kind"] == "encoded")
    un = next((x["count"] for x in stage_summary() if x["key"] == "unmatched"), 0)
    td = _tdarr_cache.get("data") or {}
    eta = queue_eta(td) if td else None
    h = health()
    lines = [f"📊 Ripper – last 24 h",
             f"• {c('ripped')} disc(s) ripped, {c('encoded')} encode(s) done" + (f", {saved:.0f} GB saved" if saved > 1 else ""),
             f"• Queue: {len(td.get('queue', []))} waiting" + (f", done ≈ {time.strftime('%a %H:%M', time.localtime(eta['finish']))}" if eta and eta.get('finish') else "")]
    problems = c("rip_failed") + c("encode_failed")
    lines.append(f"• Needs you: {un} unmatched, {problems} failure(s)" if (un or problems) else "• Nothing needs you 👍")
    if h["scratch"].get("free"):
        lines.append(f"• Scratch {h['scratch']['free']/1e9:.0f} GB free · NAS {h['nas'].get('used_pct', 0):.0f}% full")
    tg("\n".join(lines))


# ------------------------------------------------------------------ one-click update (upload a new tarball)
APP_DIR = Path(__file__).resolve().parent
APP_VERSION = (APP_DIR / "VERSION").read_text().strip() if (APP_DIR / "VERSION").exists() else "?"
UPD_DIR = Path("/mnt/scratch/pipeline-app/updates")
SELF_CONTAINER = E("SELF_CONTAINER", "pipeline")


def app_dir_is_mounted():
    try:
        for line in open("/proc/self/mountinfo"):
            if line.split()[4] == str(APP_DIR):
                return True
    except Exception:
        pass
    return False


def _safe_members(tf):
    for m in tf.getmembers():
        n = m.name
        if n.startswith("/") or ".." in Path(n).parts or not (m.isfile() or m.isdir()):
            raise ValueError(f"refusing odd entry in archive: {n}")
    return tf.getmembers()


def install_update(blob):
    import tarfile, io, py_compile
    if not app_dir_is_mounted():
        raise RuntimeError("The app folder isn't mounted from the Ripper yet – do the one-time compose change "
                           "(see README: '- ./pipeline-app/app:/app'), then uploads work.")
    UPD_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    work = UPD_DIR / f"new-{stamp}"
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tf:
        _safe_members(tf)
        tf.extractall(work)
    roots = [p for p in work.rglob("server.py") if p.parent.name == "app"]
    if not roots:
        shutil.rmtree(work, ignore_errors=True)
        raise ValueError("That isn't a pipeline-app tarball (no app/server.py inside)")
    new_app = roots[0].parent
    try:
        py_compile.compile(str(new_app / "server.py"), doraise=True)
    except py_compile.PyCompileError as e:
        shutil.rmtree(work, ignore_errors=True)
        raise ValueError(f"New version doesn't compile: {e.msg[:300]}")
    new_ver = (new_app / "VERSION").read_text().strip() if (new_app / "VERSION").exists() else "?"
    # does the container itself need rebuilding? (new system packages)
    rebuild = False
    nd, od = new_app.parent / "Dockerfile", Path("/image.Dockerfile")
    if nd.exists() and od.exists() and nd.read_bytes() != od.read_bytes():
        rebuild = True
    # keep a rollback copy of what's running now
    backup = UPD_DIR / f"rollback-{stamp}-v{APP_VERSION}"
    shutil.copytree(APP_DIR, backup)
    for old in sorted(UPD_DIR.glob("rollback-*"))[:-5]:
        shutil.rmtree(old, ignore_errors=True)
    # copy new files over the mounted folder (contents, so the bind mount stays valid)
    for src in new_app.rglob("*"):
        dst = APP_DIR / src.relative_to(new_app)
        if src.is_dir():
            dst.mkdir(parents=True, exist_ok=True)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    # also refresh the build files next to the app folder when we can see them
    for extra in ("Dockerfile", "README.md", "compose-snippet.yml"):
        if (new_app.parent / extra).exists() and (APP_DIR.parent / extra).parent.exists():
            try:
                shutil.copy2(new_app.parent / extra, APP_DIR.parent / extra)
            except OSError:
                pass
    shutil.rmtree(work, ignore_errors=True)
    record("app_update", f"v{APP_VERSION} → v{new_ver}", "rebuild needed" if rebuild else "")
    threading.Thread(target=_restart_self, daemon=True).start()
    return {"ok": True, "from": APP_VERSION, "to": new_ver, "rebuild": rebuild}


UPDATE_REQ = APP_DIR / ".update-request"
UPDATE_STATUS = APP_DIR / ".update-status.json"


def update_status():
    try:
        st = json.loads(UPDATE_STATUS.read_text())
    except Exception:
        st = None
    return {"status": st, "pending": UPDATE_REQ.exists(),
            "requested": UPDATE_REQ.stat().st_mtime if UPDATE_REQ.exists() else None}


def request_update():
    if not app_dir_is_mounted():
        raise RuntimeError("The app folder isn't mounted from the Ripper, so it can't ask for an update.")
    UPDATE_REQ.write_text(str(now()))
    return {"ok": True, "requested": now()}


def rollback_update():
    backs = sorted(UPD_DIR.glob("rollback-*"))
    if not backs:
        raise RuntimeError("No earlier version saved yet")
    b = backs[-1]
    for src in b.rglob("*"):
        dst = APP_DIR / src.relative_to(b)
        if src.is_dir():
            dst.mkdir(parents=True, exist_ok=True)
        else:
            shutil.copy2(src, dst)
    shutil.rmtree(b, ignore_errors=True)
    threading.Thread(target=_restart_self, daemon=True).start()
    return {"ok": True, "restored": b.name}


def _restart_self():
    time.sleep(1.5)  # let the HTTP response go out first
    st, body = docker("POST", f"/containers/{SELF_CONTAINER}/restart?t=5")
    if st >= 300:  # fall back: exit and let 'restart: unless-stopped' bring us back
        jlog("self restart via docker failed", st, body)
        os._exit(3)


# ------------------------------------------------------------------ nightly config backup to the NAS
BACKUP_DIR = Path(E("BACKUP_DIR", "/mnt/scratch/pipeline-app/backups"))
OLD_BACKUP_DIR = Path("/mnt/media/_backups/ripper")
HOST_HOME = Path(E("HOST_HOME", "/host/home"))
HOST_SYSTEMD = Path(E("HOST_SYSTEMD", "/host/systemd"))
BACKUP_ITEMS = [  # (source, name inside the archive)
    (HOST_HOME / "arm" / "docker-compose.yml", "arm/docker-compose.yml"),
    (HOST_HOME / "arm" / ".env", "arm/.env"),
    (HOST_HOME / "arm" / "pipeline-app", "arm/pipeline-app"),
    # Tdarr's server (database, flows, libraries) now lives in container 304 on the P366 - Proxmox backs it up nightly.
    (Path("/mnt/scratch/tdarr/node-configs"), "tdarr/node-configs"),   # RipperNode's settings + the HandBrake presets
    (HOST_HOME / "arm" / "tdarr-node" / "docker-compose.yml", "arm/tdarr-node/docker-compose.yml"),
    (HOST_HOME / "scripts", "scripts"),
    (HOST_HOME / ".config" / "ripper-telegram.env", "config/ripper-telegram.env"),
    (HOST_HOME / ".mkv-episode-matcher" / "config.json", "mkv-episode-matcher/config.json"),
    (HOST_HOME / ".local" / "bin" / "pipeline", "bin/pipeline"),
    (HOST_SYSTEMD, "systemd"),
    (Path("/mnt/scratch/arm/config"), "arm-config"),
    (Path("/mnt/media/_handbrake"), "handbrake-old-nas-copy"),  # until it's removed from the NAS
    (SETTINGS_FILE, "pipeline-app/settings.json"),
]
BACKUP_DBS = [(Path(ARM_DB), "arm/db/arm.db"), (HISTORY_DB, "pipeline-app/history.db")]
SKIP_DIRS = {"logs", "Logs", "cache", "Cache", "Backups", "backup", "node_modules", "__pycache__", "transcode_cache"}


def run_backup():
    import tarfile
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M")
    out = BACKUP_DIR / f"ripper-config-{stamp}.tar.gz"
    tmp = out.with_suffix(".part")
    tmpdir = Path("/tmp/backup-dbs")
    tmpdir.mkdir(exist_ok=True)
    included, skipped = [], []

    def flt(ti):
        parts = set(Path(ti.name).parts)
        if parts & SKIP_DIRS or ti.size > 200e6 or ti.name.endswith((".mkv", ".mp4", ".ts")):
            skipped.append(ti.name)
            return None
        return ti
    with tarfile.open(tmp, "w:gz") as tf:
        for src, arc in BACKUP_ITEMS:
            if src.exists():
                if src.is_dir() and src == HOST_SYSTEMD:
                    for f in list(src.glob("tvmatch*")) + list(src.glob("*ripper*")) + list(src.glob("*arm*")):
                        tf.add(f, f"{arc}/{f.name}", filter=flt)
                else:
                    tf.add(src, arc, filter=flt)
                included.append(arc)
        for src, arc in BACKUP_DBS:  # consistent snapshot even while in use
            if src.exists():
                snap = tmpdir / src.name
                s_con = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=10)
                d_con = sqlite3.connect(snap)
                s_con.backup(d_con)
                s_con.close(); d_con.close()
                tf.add(snap, arc)
                snap.unlink()
                included.append(arc)
    os.chmod(tmp, 0o600)  # holds secrets (.env, bot token)
    os.replace(tmp, out)
    for old in sorted(BACKUP_DIR.glob("ripper-config-*.tar.gz"))[:-int(setting("backup_keep"))]:
        old.unlink()
    size = out.stat().st_size
    missing_home = not HOST_HOME.exists()
    record("backup", out.name, f"{len(included)} items, {size/1e6:.1f} MB" + (" (home folder not mounted)" if missing_home else ""))
    return {"ok": True, "file": str(out), "size": size, "included": included, "skipped": len(skipped),
            "warn": "Ripper home folder isn't mounted into the app, so scripts/compose files were left out – see README." if missing_home else None}


def backups_list():
    if not BACKUP_DIR.exists():
        return []
    return [{"name": f.name, "size": f.stat().st_size, "mtime": f.stat().st_mtime}
            for f in sorted(BACKUP_DIR.glob("ripper-config-*.tar.gz"), reverse=True)]


_bk = {"day": None}


def maybe_backup():
    if not setting("backup_enabled"):
        return
    lt = time.localtime()
    day = time.strftime("%Y-%m-%d", lt)
    if lt.tm_hour != int(setting("backup_hour")) or _bk["day"] == day:
        return
    _bk["day"] = day
    try:
        run_backup()
    except Exception as e:
        record("backup_failed", "config backup", str(e))
        notify("error", f"❌ Nightly config backup failed: {str(e)[:200]}")


# ------------------------------------------------------------------ smarter fixer: best-guess episode
def suggest_episode(path, tmdb_id, season, show_name=""):
    """Rank the episodes that are still missing for this season by how well their runtime fits the file."""
    path = safe_under(path, UNMATCHED, DONE_TV, UNIDENT, READY)
    dur = probe(str(path))["duration"] / 60
    eps = tmdb(f"/tv/{int(tmdb_id)}/season/{int(season)}").get("episodes", [])
    have = set()
    want = letters(show_name)[:10]
    for root in (TVSHOWS, READY):
        if not root.exists():
            continue
        for d in root.iterdir():
            if d.is_dir() and want and letters(d.name).startswith(want):
                for v in d.rglob("*"):
                    m = re.search(r"S(\d+)E(\d+)", v.name, re.I)
                    if m and int(m.group(1)) == int(season):
                        have.add(int(m.group(2)))
    out = []
    for e in eps:
        n = e.get("episode_number")
        rt = e.get("runtime")
        diff = abs(rt - dur) if rt else None
        out.append({"episode": n, "name": e.get("name"), "runtime": rt, "have": n in have, "diff": diff})
    missing = [x for x in out if not x["have"]]
    missing.sort(key=lambda x: (x["diff"] is None, x["diff"] or 0))
    best = missing[0] if missing else None
    why = None
    if best:
        if len(missing) == 1:
            why = "only episode of this season you don't have yet"
        elif best["diff"] is not None and best["diff"] <= 2:
            why = f"missing, and its runtime ({best['runtime']} min) fits this file ({dur:.0f} min)"
        else:
            why = "missing episode closest in length (weak guess – check the subtitles)"
    return {"duration_min": round(dur, 1), "have": sorted(have), "missing": [x["episode"] for x in missing],
            "best": best, "why": why, "ranked": missing[:5]}


# ------------------------------------------------------------------ EXTRAS mode
EXTRA_CATS = {  # Jellyfin folder names
    "featurettes": "Featurettes", "behind the scenes": "Behind the scenes", "deleted scenes": "Deleted scenes",
    "interviews": "Interviews", "scenes": "Scenes", "shorts": "Shorts", "trailers": "Trailers", "extras": "Extras",   # Jellyfin only knows these folder names
}
DISCDB_TYPES = {"deletedscene": "deleted scenes", "trailer": "trailers", "featurette": "featurettes",
                "behindthescenes": "behind the scenes", "interview": "interviews", "short": "shorts",
                "scene": "scenes", "extra": "extras", "teaser": "trailers", "clip": "scenes"}
DISCDB_CACHE = Path("/mnt/scratch/pipeline-app/discdb")
EXTRAS_TRASH = Path("/mnt/scratch/pipeline-app/extras-trash")


def extras_get(job_id):
    con = hist_db()
    r = con.execute("SELECT job_id,title,year,folder,state,created,data FROM extras WHERE job_id=?", (int(job_id),)).fetchone()
    con.close()
    if not r:
        return None
    d = dict(zip(("job_id", "title", "year", "folder", "state", "created", "data"), r))
    d["data"] = json.loads(d["data"] or "{}")
    return d


def extras_put(x):
    with _hist_lock:
        con = hist_db()
        con.execute("INSERT OR REPLACE INTO extras VALUES(?,?,?,?,?,?,?)",
                    (x["job_id"], x["title"], x["year"], x.get("folder"), x["state"], x.get("created") or now(),
                     json.dumps(x.get("data") or {})))
        con.commit()
        con.close()


def extras_all():
    con = hist_db()
    ids = [r[0] for r in con.execute("SELECT job_id FROM extras ORDER BY created DESC LIMIT 30")]
    con.close()
    return [extras_get(i) for i in ids]


def arm_set_config(job_id, **vals):
    con = arm_db(write=True)
    try:
        ccols = {c.upper(): c for c in table_cols(con, "config")}
        sets = {ccols[k.upper()]: v for k, v in vals.items() if k.upper() in ccols}
        if sets:
            con.execute(f"UPDATE config SET {', '.join(k + '=?' for k in sets)} WHERE job_id=?", (*sets.values(), int(job_id)))
        con.commit()
    finally:
        con.close()


def arm_set_job(job_id, **vals):
    con = arm_db(write=True)
    try:
        cols = table_cols(con, "job")
        sets = {k: v for k, v in vals.items() if k in cols}
        if sets:
            con.execute(f"UPDATE job SET {', '.join(k + '=?' for k in sets)} WHERE job_id=?", (*sets.values(), int(job_id)))
        con.commit()
    finally:
        con.close()


def extras_arm(job_id):
    """Switch a waiting ARM job to 'rip everything, park it for review'."""
    j = next((x for x in arm_jobs(20)["jobs"] if x["job_id"] == int(job_id)), None)
    if not j:
        raise ValueError("job not found")
    if "wait" not in (j.get("status") or "").lower():
        raise RuntimeError("Extras mode can only be switched on while ARM is still waiting (before ripping starts)")
    if extras_get(job_id):
        return {"ok": True, "already": True}
    title = re.sub(r"-+", " ", j.get("title") or j.get("label") or "Unknown").strip()
    year = str(j.get("year") or "")[:4]
    arm_set_config(job_id, MAINFEATURE=0, MINLENGTH="30", MAXLENGTH="99999")
    # anything that's not movie/series lands in completed/unidentified, which Tdarr doesn't watch
    arm_set_job(job_id, video_type="unknown", video_type_manual="unknown")
    extras_put({"job_id": int(job_id), "title": title, "year": year, "state": "armed", "data": {"label": j.get("label")}})
    tidy_note(f"ARM job #{job_id} ({title}): EXTRAS mode – ripping every title for review")
    return {"ok": True}


def extras_disarm(job_id):
    x = extras_get(job_id)
    if not x or x["state"] != "armed":
        raise RuntimeError("not armed")
    arm_set_config(job_id, MAINFEATURE=1, MINLENGTH="360", MAXLENGTH="99999")
    arm_set_job(job_id, video_type="movie", video_type_manual="movie")
    with _hist_lock:
        con = hist_db()
        con.execute("DELETE FROM extras WHERE job_id=?", (int(job_id),))
        con.commit()
        con.close()
    return {"ok": True}


def _hms(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    parts = [float(p) for p in re.findall(r"[\d.]+", str(v))]
    sec = 0.0
    for p in parts:
        sec = sec * 60 + p
    return sec


def _ci(d, *keys):
    """case-insensitive dict lookup"""
    if not isinstance(d, dict):
        return None
    low = {k.lower(): v for k, v in d.items()}
    for k in keys:
        if k.lower() in low:
            return low[k.lower()]
    return None


def _gh(path):
    """GitHub contents API (cached a day on disk)."""
    DISCDB_CACHE.mkdir(parents=True, exist_ok=True)
    cf = DISCDB_CACHE / (hashlib.sha1(path.encode()).hexdigest() + ".json")
    if cf.exists() and now() - cf.stat().st_mtime < 86400:
        return json.loads(cf.read_text())
    url = "https://api.github.com/repos/" + E("DISCDB_REPO", "lfoust/thediscdb-data") + "/contents/" + urllib.parse.quote(path)
    data = http_json(url, headers={"Accept": "application/vnd.github+json"})
    cf.write_text(json.dumps(data))
    return data


def discdb_lookup(title, year, files):
    """Look for this movie in TheDiscDB's public data and line its titles up with ours by length.
    Returns {release, disc, matches: {filename: {name, type}}} or raises with a reason."""
    tries = [f"data/movie/{title} ({year})", f"data/movie/{clean_name(title)} ({year})"]
    folder = None
    for t in tries:
        try:
            listing = _gh(t)
            if isinstance(listing, list):
                folder = (t, listing)
                break
        except Exception:
            continue
    if not folder:
        raise LookupError(f"'{title} ({year})' isn't in TheDiscDB yet")
    best = None
    for rel in [x for x in folder[1] if x.get("type") == "dir"]:
        try:
            items = _gh(rel["path"])
        except Exception:
            continue
        for disc in [x for x in items if x.get("type") == "file" and re.match(r"disc\d+\.json$", x.get("name", ""), re.I)]:
            try:
                dj = http_json(disc["download_url"])
            except Exception:
                continue
            titles = _ci(dj, "Titles") or []
            cand = []
            for t in titles:
                item = _ci(t, "Item") or {}
                cand.append({"index": _ci(t, "Index"), "dur": _hms(_ci(t, "Duration")),
                             "name": _ci(item, "Title") or _ci(t, "Title"),
                             "type": str(_ci(item, "Type") or "").replace(" ", "").lower()})
            cand = [c for c in cand if c["dur"] and c["name"]]
            matches, score = {}, 0
            for f in files:
                m = re.search(r"_t(\d+)\.mkv$", f["name"])
                idx = int(m.group(1)) if m else None
                close = sorted(cand, key=lambda c: abs(c["dur"] - f["duration"]))
                if close and abs(close[0]["dur"] - f["duration"]) <= 3:
                    c = close[0]
                    # prefer the same title number when two have the same length
                    same = [c2 for c2 in close if abs(c2["dur"] - f["duration"]) <= 3 and c2["index"] == idx]
                    c = same[0] if same else c
                    matches[f["name"]] = {"name": c["name"], "type": c["type"]}
                    score += 1
            if not best or score > best["score"]:
                best = {"score": score, "release": rel["name"], "disc": disc["name"], "matches": matches,
                        "titles": len(cand)}
    if not best or not best["score"]:
        raise LookupError("found the movie in TheDiscDB, but no disc there has titles that line up with this rip")
    return best


_tmdb_movie = {}


def tmdb_movie_info(title, year=""):
    """Runtime (min) and the names TMDb lists for its trailers/featurettes, cached."""
    key = (letters(title), str(year)[:4])
    if key in _tmdb_movie:
        return _tmdb_movie[key]
    out = {"runtime": None, "id": None, "videos": []}
    try:
        res = tmdb("/search/movie", query=re.sub(r"-+", " ", title), **({"year": str(year)[:4]} if str(year)[:4].isdigit() else {})).get("results", [])
        if res:
            mid = res[0]["id"]
            d = tmdb(f"/movie/{mid}", append_to_response="videos")
            out = {"runtime": d.get("runtime") or None, "id": mid, "title": d.get("title"),
                   "videos": [{"name": v.get("name"), "type": v.get("type")} for v in (d.get("videos") or {}).get("results", [])
                              if v.get("type") in ("Featurette", "Behind the Scenes", "Bloopers", "Trailer", "Teaser", "Clip")][:40]}
    except Exception as e:
        out["error"] = str(e)
    _tmdb_movie[key] = out
    return out


def runtime_match(dur_s, runtime_min):
    """How well a title's length fits TMDb's runtime: True if within ~6% (min 5 min)."""
    if not runtime_min or not dur_s:
        return False
    return abs(dur_s / 60 - runtime_min) <= max(5, runtime_min * 0.06)


def looks_like_gallery(f):
    """Photo galleries/slideshows are long but tiny: far fewer MB per minute than real video."""
    mins = (f.get("duration") or 0) / 60
    return mins >= 3 and f.get("size", 0) / 1e6 / mins < 15


def extras_scan(job_id):
    """Probe every ripped file, look the disc up, and build editable suggestions."""
    x = extras_get(job_id)
    folder = Path(x["folder"]) if x.get("folder") else None
    if not folder or not folder.exists():
        raise FileNotFoundError("ripped files not found")
    files = []
    for v in sorted(folder.glob("*.mkv")):
        try:
            info = probe(str(v))
        except Exception:
            continue
        vs = next((s for s in info["streams"] if s.get("codec_type") == "video"), {})
        files.append({"name": v.name, "path": str(v), "duration": round(info["duration"], 1),
                      "size": v.stat().st_size, "height": vs.get("height")})
    lookup, why = None, None
    try:
        lookup = discdb_lookup(x["title"], x["year"], files)
    except Exception as e:
        why = str(e)
    owned = library_match(x["title"], x["year"])
    longest = max((f["duration"] for f in files), default=0)
    tm = tmdb_movie_info(x["title"], x["year"])
    rt = tm.get("runtime")
    fits = [f for f in files if runtime_match(f["duration"], rt) and not looks_like_gallery(f)]
    tmdb_main = max(fits, key=lambda f: f["size"])["name"] if fits else None   # several cuts? biggest = best quality
    seen = {}
    for i, f in enumerate(sorted(files, key=lambda f: f["name"])):
        hit = (lookup or {}).get("matches", {}).get(f["name"])
        dup = next((n for d, n in seen.items() if abs(d - f["duration"]) < 1.5), None)
        seen[f["duration"]] = f["name"]
        if hit and hit["type"] in ("mainmovie", "main", "movie"):
            cat, name, src = "main", x["title"], "TheDiscDB"
        elif hit:
            cat, name, src = DISCDB_TYPES.get(hit["type"], "extras"), hit["name"], "TheDiscDB"
        elif looks_like_gallery(f):
            cat, name, src = "skip", f"Photo gallery {i + 1}", "tiny for its length – a slideshow/photo gallery"
        elif tmdb_main and f["name"] == tmdb_main:
            cat, name, src = "main", x["title"], f"matches TMDb runtime ({rt} min)"
        elif tmdb_main and runtime_match(f["duration"], rt):
            cat, name, src = "skip", f"Other version {i + 1}", f"also ~{rt} min – another cut/language version of the movie"
        elif not tmdb_main and f["duration"] >= 3600 and f["duration"] >= longest * 0.9:
            cat, name, src = "main", x["title"], "longest title" + (f" (TMDb says {rt} min)" if rt else "")
        elif f["duration"] < 45:
            cat, name, src = "skip", f"Clip {i + 1}", "too short"
        elif f["duration"] <= 180:
            cat, name, src = "trailers", f"Trailer {i + 1}", "guess (short)"
        else:
            cat, name, src = "extras", f"Extra {i + 1} ({f['duration']/60:.0f} min)", "guess"
        if dup and cat != "main":
            cat, src = "skip", f"same length as {dup} (likely duplicate)"
        f.update({"cat": cat, "label": clean_name(name), "source": src})
    x["data"].update({"files": files, "discdb": {k: lookup[k] for k in ("release", "disc", "score", "titles")} if lookup else None,
                      "discdb_note": why, "owned": owned, "tmdb_runtime": rt,
                      "tmdb_names": [v["name"] for v in tm.get("videos", []) if v.get("name")]})
    x["state"] = "review"
    extras_put(x)
    return x


def extras_watch():
    """Notice when an armed job finishes ripping, then scan it."""
    con = hist_db()
    armed = [r[0] for r in con.execute("SELECT job_id FROM extras WHERE state IN ('armed','ripping')")]
    con.close()
    if not armed:
        return
    jobs = {j["job_id"]: j for j in arm_jobs(30)["jobs"]}
    for jid in armed:
        j = jobs.get(jid)
        x = extras_get(jid)
        if not j:
            continue
        st = (j.get("status") or "").lower()
        if st in ("fail", "failed"):
            x["state"] = "failed"
            extras_put(x)
            continue
        if st != "success":
            if x["state"] == "armed" and "wait" not in st:
                x["state"] = "ripping"
                extras_put(x)
            continue
        # find the folder ARM put the titles in
        cands = [d for d in UNIDENT.iterdir() if d.is_dir()] if UNIDENT.exists() else []
        want = letters(x["title"])
        cands = [d for d in cands if letters(d.name).startswith(want[:10])] or \
                [d for d in cands if j.get("path") and letters(Path(j["path"]).name) == letters(d.name)]
        if not cands:
            continue
        x["folder"] = str(max(cands, key=lambda d: d.stat().st_mtime))
        extras_put(x)
        try:
            x = extras_scan(jid)
            n = len([f for f in x["data"]["files"] if f["cat"] not in ("skip", "main")])
            src = "TheDiscDB" if x["data"].get("discdb") else "best guesses"
            notify("info", f"🎞 Extras ripped for {x['title']} – {n} to review ({src}). Approve them in the app.")
            if not setting("notify_info"):
                notify("ready", f"🎞 Extras for {x['title']} are ready for your review in the app ({n} found).")
        except Exception as e:
            x["state"] = "failed"
            x["data"]["error"] = str(e)
            extras_put(x)


def extras_thumb(path):
    path = safe_under(path, UNIDENT)
    d = Path("/tmp/pipeline-thumbs")
    d.mkdir(exist_ok=True)
    out = d / (hashlib.sha1(str(path).encode()).hexdigest() + ".jpg")
    if not out.exists():
        dur = probe(str(path))["duration"]
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", f"{max(1, dur * 0.3):.1f}", "-i", str(path),
                        "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "5", "-y", str(out)], timeout=60)
    return out


def extras_approve(job_id, rows, title=None, year=None):
    x = extras_get(job_id)
    if not x or x["state"] not in ("review", "failed"):
        raise RuntimeError("nothing to approve")
    if title:
        x["title"] = clean_name(title)
    if year:
        x["year"] = str(year)[:4]
    files = {f["name"]: f for f in x["data"].get("files", [])}
    plan = []
    movie_dir = None
    owned = library_match(x["title"], x["year"])
    movie_dir = MOVIES / (owned["folder"] if owned else f"{clean_name(x['title'])} ({x['year']})")
    used = set()
    for r in rows:
        f = files.get(r.get("name"))
        if not f:
            continue
        cat = r.get("cat")
        label = clean_name(r.get("label") or f["name"]) or f["name"]
        if cat == "skip":
            plan.append((f, "skip", None))
        elif cat == "main":
            if owned:
                plan.append((f, "skip", None))
            else:
                dst = DONE_MOV / movie_dir.name / f"{movie_dir.name}.mkv"
                plan.append((f, "main", dst))
        elif cat in EXTRA_CATS:
            nm = label
            k = 2
            while (cat, nm) in used or (movie_dir / cat / f"{nm}.mkv").exists():
                nm, k = f"{label} ({k})", k + 1
            used.add((cat, nm))
            plan.append((f, cat, movie_dir / cat / f"{nm}.mkv"))
    if not plan:
        raise ValueError("nothing selected")
    x["state"] = "moving"
    extras_put(x)

    def job(task):
        stamp = time.strftime("%Y%m%d-%H%M%S")
        n = len(plan)
        moved = 0
        for i, (f, cat, dst) in enumerate(plan):
            src = f["path"]
            if not os.path.exists(src):
                continue
            if cat == "skip":
                t = EXTRAS_TRASH / stamp / Path(src).name
                t.parent.mkdir(parents=True, exist_ok=True)
                os.rename(src, t)
                continue
            task["msg"] = f"{i + 1}/{n}: {dst.relative_to(dst.parents[2]) if cat != 'main' else 'main feature → Tdarr'}"
            if cat == "main":  # through staging so Tdarr never sees a half-copied file
                stage = STAGING / uuid.uuid4().hex[:8]
                stage.mkdir(parents=True, exist_ok=True)
                move_file(src, str(stage / dst.name), task, 100 * i / n, 100 / n)
                dst.parent.mkdir(parents=True, exist_ok=True)
                land(stage / dst.name, dst)
                shutil.rmtree(stage, ignore_errors=True)
                chown_tree(dst.parent)
            else:  # encode on the Ripper, then only the finished MKV goes to the NAS
                enc = EXTRAS_WORK / (uuid.uuid4().hex[:10] + ".mkv")
                encode_extra(src, enc, task, 100 * i / n, 85 / n)
                tmp = dst.with_name("." + dst.name + ".part")
                move_file(str(enc), str(tmp), task, 100 * i / n + 85 / n, 15 / n)
                os.rename(tmp, dst)
                chown_tree(movie_dir)
                t = EXTRAS_TRASH / stamp / Path(src).name  # keep the original rip a few days, on the Ripper
                t.parent.mkdir(parents=True, exist_ok=True)
                os.rename(src, t)
            moved += 1
        remove_if_empty(x["folder"])
        x["state"] = "done"
        x["data"]["result"] = f"{moved} file(s) placed in {movie_dir.name}"
        extras_put(x)
        record("extras", f"{x['title']} ({x['year']})", x["data"]["result"])
        notify("ready", f"✅ Extras added: {movie_dir.name} ({moved} files)")
        _jf["pending"] = True
        task["msg"] = x["data"]["result"]
    return start_task("extras", f"extras → {movie_dir.name}", job)


EXTRAS_WORK = Path("/mnt/scratch/pipeline-app/extras-work")


def _interlaced(path):
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=field_order",
                            "-of", "csv=p=0", path], capture_output=True, text=True, timeout=30)
        return r.stdout.strip() not in ("", "progressive", "unknown")
    except Exception:
        return False


def encode_extra(src, out, task, base=0, span=100):
    """Shrink one extra to HEVC (GPU) with stereo AAC; subtitles copied. Falls back to H.264 / CPU."""
    EXTRAS_WORK.mkdir(parents=True, exist_ok=True)
    dur = probe(src)["duration"] or 1
    inter = _interlaced(src)
    common_in = ["-map", "0:v:0", "-map", "0:a?", "-map", "0:s?", "-c:a", "aac", "-b:a", "192k", "-ac", "2",
                 "-c:s", "copy", "-max_muxing_queue_size", "4096", "-progress", "pipe:1", "-nostats"]
    attempts = []
    if vaapi_ok():
        vf = "format=nv12,hwupload" + (",deinterlace_vaapi" if inter else "")
        for codec in ("hevc_vaapi", "h264_vaapi"):
            attempts.append(["-vaapi_device", VAAPI_DEVICE, "-i", src, *common_in, "-vf", vf, "-c:v", codec,
                             "-rc_mode", "CQP", "-qp", "24" if codec == "hevc_vaapi" else "22"])
    attempts.append(["-i", src, *common_in, *(["-vf", "yadif"] if inter else []), "-c:v", "libx264",
                     "-preset", "veryfast", "-crf", "21"])
    last = ""
    for args in attempts:
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args, str(out)]
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for line in p.stdout:
            if line.startswith("out_time_ms="):
                try:
                    task["progress"] = int(base + span * min(1, int(line.split("=")[1]) / 1e6 / dur))
                except ValueError:
                    pass
        p.wait()
        last = p.stderr.read()[-300:]
        if p.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 0:
            return
        try:
            os.remove(out)
        except OSError:
            pass
    raise RuntimeError(f"couldn't encode {Path(src).name}: {last.strip()}")


# ------------------------------------------------------------------ keep everything but final encodes off the NAS
_mig = {"t": 0}


def migrate_off_nas():
    """Move leftovers of the old layout (unmatched episodes, config backups) from the NAS to the Ripper."""
    if now() - _mig["t"] < 120 or any(t["kind"] == "migrate" and t["state"] == "running" for t in TASKS.values()):
        return
    _mig["t"] = now()
    for old in [*MOVIES.glob("*/Other extras"), *TVSHOWS.glob("*/Other extras"), *TVSHOWS.glob("*/Season */Other extras")]:
        new = old.with_name("Extras")   # 'Other extras' isn't a folder name Jellyfin recognises
        try:
            if not new.exists():
                os.rename(old, new)
            else:
                for f in old.iterdir():
                    if not (new / f.name).exists():
                        os.rename(f, new / f.name)
                old.rmdir()
            _jf["pending"] = True
        except OSError as e:
            jlog("extras folder rename failed", old, e)
    if OLD_BACKUP_DIR.exists():
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        for f in OLD_BACKUP_DIR.glob("ripper-config-*.tar.gz"):
            try:
                shutil.copy2(f, BACKUP_DIR / f.name)
                f.unlink()
            except OSError:
                pass
        for d in (OLD_BACKUP_DIR, OLD_BACKUP_DIR.parent):
            for junk in d.glob(".ignore"):
                junk.unlink()
            remove_if_empty(d)
    if UNMATCHED.resolve() == OLD_UNMATCHED.resolve() or not OLD_UNMATCHED.exists():
        return
    files = [f for f in OLD_UNMATCHED.rglob("*") if f.is_file() and now() - f.stat().st_mtime > 120]
    if not files:
        return

    def job(task):
        for i, f in enumerate(files):
            if not f.exists():
                continue
            dst = UNMATCHED / f.relative_to(OLD_UNMATCHED)
            task["msg"] = f"{i + 1}/{len(files)}: {f.name}"
            tmp = dst.with_name("." + dst.name + ".part")
            move_file(str(f), str(tmp), task, 100 * i / len(files), 100 / len(files))
            os.rename(tmp, dst)
        for d in sorted((d for d in OLD_UNMATCHED.rglob("*") if d.is_dir()), key=lambda d: -len(d.parts)):
            remove_if_empty(d)
        remove_if_empty(OLD_UNMATCHED)
        task["msg"] = f"moved {len(files)} file(s) from the NAS to the Ripper"
        tidy_note(f"Moved {len(files)} unmatched file(s) off the NAS onto the Ripper")
    start_task("migrate", "unmatched episodes → Ripper", job)


def extras_discard(job_id):
    x = extras_get(job_id)
    if not x:
        raise ValueError("unknown")
    if x.get("folder") and os.path.isdir(x["folder"]):
        d = EXTRAS_TRASH / time.strftime("%Y%m%d-%H%M%S")
        d.mkdir(parents=True, exist_ok=True)
        os.rename(x["folder"], d / Path(x["folder"]).name)
    x["state"] = "discarded"
    extras_put(x)
    return {"ok": True}


def purge_extras_trash():
    if not EXTRAS_TRASH.exists():
        return
    for d in EXTRAS_TRASH.iterdir():
        if now() - d.stat().st_mtime > int(setting("trash_days")) * 86400:
            shutil.rmtree(d, ignore_errors=True)


# ------------------------------------------------------------------ background watcher
def note_version():
    try:
        f = Path("/mnt/scratch/pipeline-app/last-version")
        prev = f.read_text().strip() if f.exists() else None
        if prev != APP_VERSION:
            f.write_text(APP_VERSION)
            if prev:
                record("app_update", f"v{prev} → v{APP_VERSION}", "")
                notify("info", f"⬆️ Pipeline app updated to v{APP_VERSION}")
    except Exception as e:
        jlog("version note failed", e)


def watch_loop():
    note_version()
    last_lib = last_trash = 0
    while True:
        busy_flag()          # first, so a failing step below can't let the updater restart mid-job
        try:
            auto_mainfeature()
            if setting("tidy_arm_titles"):
                tidy_arm_titles()
            if setting("tidy_library") and now() - last_lib > 600:
                last_lib = now()
                tidy_library()
            if now() - _W.get("pa_t", 0) > 600:
                _W["pa_t"] = now()
                try:
                    playall_keep_watch()
                except Exception as e:
                    jlog("play-all check", e)
            if now() - last_trash > 3600:
                last_trash = now()
                purge_extras_trash()
                migrate_trash()
                ssd_trash_owner()
                arm_clear_placeholder_labels()
                jobhealth_backfill()
                n = empty_trash(setting("trash_days"))
                if n:
                    tidy_note(f"Emptied {n} trash folder(s) older than {setting('trash_days')} days")
            health_alerts(health())
            watch_events()
            extras_watch()
            subs_prefetch_watch()
            hold_watch()
            match_soon_watch()
            inbox_tidy()
            drive_kick()
            tv_type_guard()
            movies_tv_guard()
            stuck_info_watch()
            own_subs_watch()
            playall_cut_watch()
            if not _shows["busy"] and now() - _shows["t"] > 600:
                show_checklist_bg()      # keeps the Shows page ready to open instantly
            subs_to_library()
            check_makemkv()
            arm_device_watch()
            try:
                tdarr_worker_watch()
            except Exception as e:
                jlog("tdarr worker watch", repr(e))
            migrate_off_nas()
            maybe_backup()
            maybe_verify_nightly()
            maybe_twopart_nightly()
            maybe_autofix_tonight()
            jellyfin_watch()
        except Exception as e:
            jlog("watch loop error", repr(e))
        time.sleep(10)


# ------------------------------------------------------------------ auth
def _sig(data):
    key = hashlib.sha256(("ripper-pipeline:" + PASSWORD).encode()).digest()
    return hmac.new(key, data.encode(), hashlib.sha256).hexdigest()


def make_cookie():
    exp = str(int(now() + 30 * 86400))
    return f"{exp}.{_sig(exp)}"


def cookie_ok(cookie):
    if not PASSWORD:
        return True
    try:
        exp, sig = cookie.split(".", 1)
        return hmac.compare_digest(sig, _sig(exp)) and int(exp) > now()
    except Exception:
        return False


LOGIN_FAILS = {}


# ------------------------------------------------------------------ HTTP
class _NotJson(BaseException):
    """Raised (past 'except Exception') when a route answers with something other than JSON while being captured."""


_SWR = {}                 # "path?query" -> {"obj", "t", "used", "dirty", "busy", "done"}
_SWR_NO = set()           # paths that answer with files etc.
_SWR_LIVE = re.compile(r"/api/(status|tasks?\b|task/|arm/progress|eta|login|logout|updates?|events|log)", re.I)


def _swr_ok(path, query):
    """Pages that may be served from their last answer: JSON reads that aren't live progress or one-off actions."""
    return path not in _SWR_NO and not _SWR_LIVE.match(path) and "force=1" not in query and not path.startswith("/api/library/shows")


def _swr_capture(u, p, q):
    """Run a GET route without a browser on the other end and keep its JSON answer (None = not plain JSON)."""
    h = object.__new__(H)
    h.path = u.path + ("?" + u.query if u.query else "")
    h.headers = {}
    h.client_address = ("127.0.0.1", 0)
    h._cap = {}
    try:
        h._get_routes(u, p, q)
    except _NotJson:
        return None
    if "obj" not in h._cap:
        return None
    return h._cap["obj"], h._cap["code"]


def _swr_refresh(key, u, p, q):
    ent = _SWR.get(key)
    if not ent or ent["busy"]:
        return
    ent["busy"] = True
    ent["done"].clear()
    was_dirty = ent["dirty"]

    def run():
        try:
            cap = _swr_capture(u, p, q)
            if cap and cap[1] == 200:
                ent.update(obj=cap[0], t=now())
                if was_dirty:
                    ent["dirty"] = False
            elif cap is None:
                _SWR.pop(key, None)
        except Exception as e:
            jlog("page refresh failed", key, repr(e))
        finally:
            ent["busy"] = False
            ent["done"].set()
    threading.Thread(target=run, daemon=True, name="swr").start()


class H(BaseHTTPRequestHandler):
    server_version = "RipperPipeline/1"

    def log_message(self, fmt, *a):
        if "/api/status" not in (a[0] if a else ""):
            jlog(self.address_string(), fmt % a)

    # -- plumbing
    def send_response(self, *a, **k):
        if getattr(self, "_cap", None) is not None:
            raise _NotJson()                 # something other than send_json tried to answer: not cacheable
        return super().send_response(*a, **k)

    def send_json(self, obj, code=200):
        if getattr(self, "_cap", None) is not None:
            self._cap.update(obj=json.loads(json.dumps(obj, default=str)), code=code)
            return
        body = json.dumps(obj, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path, ctype=None, cache="no-store"):
        try:
            data = Path(path).read_bytes()
        except FileNotFoundError:
            return self.send_json({"error": "not found"}, 404)
        self.send_response(200)
        self.send_header("Content-Type", ctype or mimetypes.guess_type(str(path))[0] or "application/octet-stream")
        self.send_header("Cache-Control", cache)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        raw = self.rfile.read(n).decode()
        if "json" in (self.headers.get("Content-Type") or ""):
            return json.loads(raw)
        return {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}

    def authed(self):
        c = self.headers.get("Cookie") or ""
        m = re.search(r"rp_session=([^;]+)", c)
        return cookie_ok(m.group(1) if m else "")

    # -- routes
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        p = u.path
        if p == "/login":
            return self.send_file(STATIC / "login.html", "text/html; charset=utf-8")
        if p == "/icon-180.png":  # kept as base64 text so it lives happily in git
            png = STATIC / "icon-180.png"
            if not png.exists():
                png = Path("/tmp/icon-180.png")
                if not png.exists():
                    png.write_bytes(base64.b64decode((STATIC / "icon-180.png.b64").read_text()))
            return self.send_file(png, "image/png", "max-age=86400")
        if p in ("/manifest.json", "/icon.svg"):
            return self.send_file(STATIC / p.lstrip("/"), cache="max-age=86400")
        if p == "/api/ha":                       # Home Assistant: its own read-only token, no login cookie
            ip = self.client_address[0]
            # LAN only, straight to the Ripper: anything that came through the reverse proxy (i.e. could be from the
            # internet) is refused before the token is even looked at
            if self.headers.get("X-Forwarded-For") or self.headers.get("X-Real-IP") or not _lan_ip(ip):
                return self.send_json({"error": "only reachable on the local network"}, 403)
            fails = [t for t in HA_FAILS.get(ip, []) if now() - t < 600]
            if len(fails) >= 10:                 # 10 wrong tokens in 10 min: that address is locked out for a while
                return self.send_json({"error": "too many wrong tokens - try again later"}, 429)
            if not ha_token_ok(self.headers.get("Authorization")):
                HA_FAILS[ip] = fails + [now()]
                return self.send_json({"error": "bad or missing token"}, 401)
            HA_FAILS.pop(ip, None)
            try:
                return self.send_json(ha_summary())
            except Exception as e:
                return self.send_json({"error": str(e)}, 500)
        if not self.authed():
            if p.startswith("/api/") or p.startswith("/hls/"):
                return self.send_json({"error": "login required"}, 401)
            self.send_response(302)
            self.send_header("Location", "/login")
            self.end_headers()
            return
        if p.startswith("/api/") and _swr_ok(p, u.query):
            return self._swr(u, p, q)
        return self._get_routes(u, p, q)

    def _swr(self, u, p, q):
        """Pages open instantly: a slow page's last answer is sent at once and refreshed in the background.
        After you change something (any POST), the next load waits for fresh data (up to 15 s), so an action
        never shows you the old state."""
        key = u.path + "?" + u.query
        ent = _SWR.get(key)
        if ent:
            ent["used"] = now()
            if ent["dirty"]:
                end = now() + 15
                while ent["dirty"] and now() < end:     # a refresh already running may predate your action: go again
                    _swr_refresh(key, u, p, q)
                    ent["done"].wait(max(0.1, end - now()))
            elif now() - ent["t"] > 2:
                _swr_refresh(key, u, p, q)
            return self.send_json(ent["obj"])
        t0 = now()
        cap = _swr_capture(u, p, q)
        if cap is None:                      # not plain JSON (a file, a redirect): handle it the normal way
            _SWR_NO.add(u.path)
            return self._get_routes(u, p, q)
        obj, code = cap
        if code == 200 and now() - t0 > 0.3:
            _SWR[key] = {"obj": obj, "t": now(), "used": now(), "dirty": False, "busy": False, "done": threading.Event()}
            _SWR[key]["done"].set()
            while len(_SWR) > 150:
                _SWR.pop(min(_SWR, key=lambda k: _SWR[k]["used"]))
        return self.send_json(obj, code)

    def _get_routes(self, u, p, q):
        try:
            if p in ("/", "/index.html"):
                return self.send_file(STATIC / "index.html", "text/html; charset=utf-8")
            if p == "/api/status":
                return self.send_json(status())
            if p == "/api/arm/jobs":
                data = arm_jobs(30)
                enrich_jobs(data.get("jobs", []))
                return self.send_json(data)
            if p == "/api/history":
                return self.send_json({"events": history(int(q.get("limit", 80))), "stats": stats(int(q.get("days", 7)))})
            if p == "/api/deleted":
                return self.send_json({"items": deletion_log()})
            if p == "/api/eta":
                return self.send_json(queue_eta())
            if p == "/api/extras":
                return self.send_json({"jobs": extras_all(), "cats": EXTRA_CATS})
            if p == "/api/extras/thumb":
                return self.send_file(extras_thumb(q["path"]), "image/jpeg", "max-age=86400")
            if p == "/api/suggest":
                return self.send_json(suggest_episode(q["path"], q["tmdb"], q["season"], q.get("show", "")))
            if p == "/api/files":
                return self.send_json(browse(q.get("root", "ssd"), q.get("path", "")))
            if p == "/api/files/info":
                return self.send_json(file_info(q["path"]))
            if p == "/api/tdarr/report":
                return self.send_json(tdarr_report(q["file"]))
            if p == "/api/rip/titles":
                return self.send_json({"titles": rip_titles(), "held": sorted(HOLD_JOBS)})
            if p == "/api/failed":
                return self.send_json({"items": failed_rips(fresh=True), "since": _fr_cache.get("since")})
            if p == "/api/twoparts":
                return self.send_json(twopart_list())
            if p == "/api/library/shows":
                return self.send_json(show_checklist_bg(q.get("force") == "1"))
            if p == "/api/shows/suggest":
                return self.send_json(show_suggestions(q["show"]))
            if p == "/api/redo":
                return self.send_json(redo_load())
            if p == "/api/verify":
                return self.send_json(verify_results())
            if p == "/api/changes":
                st = AUTOFIX.get("state") or (json.loads(AUTOFIX_FILE.read_text()) if AUTOFIX_FILE.exists() else None)
                return self.send_json({"changes": changes_list(), "autofix": st})
            if p == "/api/poster":
                return self.send_json(poster_for(q.get("title", ""), q.get("year", ""), q.get("kind", "")))
            if p == "/api/update/status":
                return self.send_json(update_status())
            if p == "/api/system":
                return self.send_json({"version": APP_VERSION, "update": update_status(), "mounted": app_dir_is_mounted(),
                                       "home_mounted": HOST_HOME.exists(), "backups": backups_list()[:14],
                                       "backup_dir": str(BACKUP_DIR), "rollbacks": [b.name for b in sorted(UPD_DIR.glob("rollback-*"))] if UPD_DIR.exists() else []})
            if p == "/api/organiser":
                return self.send_json({"runs": organiser_runs(30), "inbox": tv_inbox()})
            if p == "/api/tdarr":
                _tdarr_cache["t"] = 0
                td = dict(tdarr_status())
                try:
                    td["eta"] = queue_eta(td)
                except Exception as e:
                    td["eta"] = {"error": str(e)}
                return self.send_json(td)
            if p == "/api/logs":
                which = q.get("which", "organiser")
                if which == "organiser":
                    lines = tail(TVLOG, 300)
                elif which == "matcher":
                    lines = tail(MATCHLOG if MATCHLOG.exists() else MATCHLAST, 400)
                elif which == "arm":
                    logs = sorted((f for f in ARM_LOGS.glob("*.log")), key=lambda f: f.stat().st_mtime, reverse=True)
                    name = q.get("file")
                    f = next((x for x in logs if x.name == name), logs[0] if logs else None)
                    return self.send_json({"file": f.name if f else None, "files": [x.name for x in logs[:25]],
                                           "lines": tail(f, 400) if f else []})
                elif which == "app":
                    lines = APP_LOG[-400:]
                else:
                    lines = []
                return self.send_json({"lines": lines})
            if p == "/api/unmatched":
                out = []
                if UNMATCHED.exists():
                    for d in sorted((x for x in UNMATCHED.iterdir() if x.is_dir()), key=lambda x: x.stat().st_mtime, reverse=True):
                        vids = list_videos(d)
                        if not vids:
                            continue
                        for v in vids:
                            v["duration"] = _dur_cached(v["path"])
                        g = parse_folder_guess(d.name)
                        try:
                            cutnote = json.loads((d / ".playall-cut.json").read_text())
                        except Exception:
                            cutnote = None
                        try:
                            keepnote = json.loads((d / ".playall.json").read_text()).get("keep")
                        except Exception:
                            keepnote = None
                        out.append({"folder": str(d), "name": d.name, "guess": g, "files": vids, "cut": cutnote, "keep": keepnote,
                                    "cut_queued": (d / ".cutme.json").exists(), "playall": playall_state(d),
                                    "season_complete": season_complete(g) if any((v["duration"] or 0) >= 4800 for v in vids) else None})
                return self.send_json({"folders": out})
            if p == "/api/probe":
                return self.send_json(probe(str(safe_under(q["path"], UNMATCHED, DONE_TV, UNIDENT, READY, DONE_MOV, WORK, RAW, MOVIES, TVSHOWS))))
            if p == "/api/tmdb/search":
                r = tmdb("/search/tv", query=q.get("q", ""), **({"first_air_date_year": q["year"]} if q.get("year") else {}))
                return self.send_json([{"id": s["id"], "name": s["name"], "year": (s.get("first_air_date") or "")[:4],
                                        "poster": s.get("poster_path")} for s in r.get("results", [])[:8]])
            if p == "/api/tmdb/multi":
                r = tmdb("/search/multi", query=q.get("q", ""))
                return self.send_json([{"type": "movie" if s.get("media_type") == "movie" else "series",
                                        "name": s.get("title") or s.get("name"),
                                        "year": (s.get("release_date") or s.get("first_air_date") or "")[:4]}
                                       for s in r.get("results", []) if s.get("media_type") in ("movie", "tv")][:8])
            if p == "/api/playall/info":
                return self.send_json(playall_info(q["path"], q.get("show", ""), q.get("year", ""), q.get("season", 1)))
            if p == "/api/tmdb/season":
                r = tmdb(f"/tv/{int(q['id'])}/season/{int(q['season'])}")
                return self.send_json([{"episode": e["episode_number"], "name": e.get("name"), "runtime": e.get("runtime"),
                                        "overview": e.get("overview")} for e in r.get("episodes", [])])
            if p == "/api/subs":
                return self.send_json(get_subs(q["tmdb"], q["show"], q["season"], q["episode"]))
            if p == "/api/subs/refetch":
                t, sh, se, ep = q["tmdb"], q["show"], int(q["season"]), int(q["episode"])
                others = {}
                try:
                    for e in tmdb(f"/tv/{int(t)}/season/{se}").get("episodes", []):
                        n = e["episode_number"]
                        f = find_cached_sub(sh, se, n)
                        if f and n != ep:
                            others[n] = sub_trigrams(f)
                except Exception:
                    pass
                rank = int(q.get("rank", 0))
                new = refetch_distinct(t, sh, se, ep, others, start=rank, tries=3)
                if not new:
                    raise RuntimeError("OpenSubtitles has no other subtitle for this episode that differs from the rest of the season")
                return self.send_json({"source": "OpenSubtitles (replaced)", "file": str(new),
                                       "lines": srt_parse(Path(new).read_text("utf-8", "replace"))})
            if p == "/api/tv/seasons":
                d = tmdb(f"/tv/{int(q['tmdb'])}")
                return self.send_json([{"season": x["season_number"], "episodes": x.get("episode_count") or 0}
                                       for x in d.get("seasons", []) if x.get("episode_count")])
            if p == "/api/subs/search":
                return self.send_json(search_season_subs(q["tmdb"], q["show"], q["season"], q.get("q", "")))
            if p == "/logout":
                self.send_response(302)
                self.send_header("Set-Cookie", "rp_session=; Path=/; Max-Age=0")
                self.send_header("Location", "/login")
                self.end_headers()
                return
            if p == "/api/settings":
                return self.send_json(settings_public())
            if p == "/api/cleanup":
                return self.send_json({"candidates": cleanup_with_checks(), "trash": trash_list(), "trash_days": setting("trash_days")})
            if p == "/api/search":
                return self.send_json(where_is(q.get("q", "")))
            if p == "/api/jellyfin/recent":
                return self.send_json(jellyfin_recent())
            if p == "/api/jellyfin/image":
                body, ctype = jellyfin(f"/Items/{re.sub(r'[^0-9a-fA-F-]', '', q.get('id', ''))}/Images/Primary",
                                       params={"maxHeight": 240}, raw=True)
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "max-age=86400")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if p == "/api/health":
                return self.send_json(health())
            if p == "/api/diag":
                s = matcher_secrets()
                return self.send_json({
                    "password_set": bool(PASSWORD), "tdarr_key_set": bool(TDARR_KEY), "tdarr_url": TDARR_URL,
                    "arm_db_found": os.path.exists(ARM_DB), "docker_socket": os.path.exists("/var/run/docker.sock"),
                    "drive": DRIVE, "tray": tray_status(), "drives": drive_info(), "vaapi": vaapi_ok(), "matcher_config": MATCHER_CFG.exists(),
                    "found_keys": {k: bool(v) for k, v in s.items()},
                    "paths": {str(x): x.exists() for x in (RAW, DONE_MOV, DONE_TV, WORK, READY, UNMATCHED, TVLOG, SUB_CACHE, ARM_LOGS)},
                    "sees_host_processes": any("dockerd" in " ".join(pp["cmd"]) or "systemd" in " ".join(pp["cmd"]) for pp in processes()),
                })
            if p.startswith("/hls/"):
                parts = p.split("/")
                if len(parts) == 4 and re.fullmatch(r"[0-9a-f]{10}", parts[2]) and re.fullmatch(r"index\.m3u8|seg\d{5}\.ts", parts[3]):
                    s = PLAY.get(parts[2])
                    if s:
                        s["touched"] = now()
                    ctype = "application/vnd.apple.mpegurl" if parts[3].endswith("m3u8") else "video/mp2t"
                    return self.send_file(HLS_ROOT / parts[2] / parts[3], ctype)
                return self.send_json({"error": "bad path"}, 404)
            if p.startswith("/static/"):
                f = safe_under(STATIC / p[len("/static/"):], STATIC)
                return self.send_file(f, cache="max-age=3600")
            return self.send_json({"error": "not found"}, 404)
        except PermissionError as e:
            return self.send_json({"error": str(e)}, 403)
        except Exception as e:
            jlog("GET error", p, repr(e))
            return self.send_json({"error": str(e)}, 500)

    def do_POST(self):
        p = urllib.parse.urlparse(self.path).path
        if p != "/login":
            for ent in list(_SWR.values()):
                ent["dirty"] = True
        if p == "/login":
            b = self.body()
            ip = self.headers.get("X-Forwarded-For", self.client_address[0]).split(",")[0].strip()
            fails = [t for t in LOGIN_FAILS.get(ip, []) if now() - t < 600]
            if len(fails) >= 5:
                time.sleep(1)
                self.send_response(302)
                self.send_header("Location", "/login?locked=1")
                self.end_headers()
                return
            if PASSWORD and hmac.compare_digest(str(b.get("password", "")), PASSWORD):
                LOGIN_FAILS.pop(ip, None)
                secure = "; Secure" if self.headers.get("X-Forwarded-Proto", "").lower() == "https" else ""
                self.send_response(302)
                self.send_header("Set-Cookie", f"rp_session={make_cookie()}; Path=/; Max-Age={30*86400}; HttpOnly; SameSite=Lax{secure}")
                self.send_header("Location", "/")
                self.end_headers()
            else:
                LOGIN_FAILS[ip] = fails + [now()]
                time.sleep(1.5)
                self.send_response(302)
                self.send_header("Location", "/login?bad=1")
                self.end_headers()
            return
        if not self.authed():
            return self.send_json({"error": "login required"}, 401)
        try:
            if p == "/api/update":
                n = int(self.headers.get("Content-Length") or 0)
                if not 1000 < n < 50e6:
                    return self.send_json({"error": "upload the pipeline-app .tar.gz (under 50 MB)"}, 400)
                if self.headers.get("X-Requested-With") != "pipeline":
                    return self.send_json({"error": "bad request"}, 400)
                return self.send_json(install_update(self.rfile.read(n)))
            b = self.body()
            if p == "/api/cleanup/extra":
                return self.send_json({"task": make_extra(b["id"], b.get("cat", "featurettes"))})
            if p == "/api/files/to-movie":
                return self.send_json(unidentified_to_movie(b["path"], b["title"], b["year"]))
            if p == "/api/files/rename":
                return self.send_json(rename_by_hand(b["path"], b["name"], bool(b.get("with_folder"))))
            if p == "/api/files/move":
                return self.send_json(move_by_hand(b.get("paths", []), b["root"], b.get("dest", "")))
            if p == "/api/files/mkdir":
                return self.send_json(mkdir_by_hand(b["root"], b.get("path", ""), b["name"]))
            if p == "/api/files/extra":
                return self.send_json({"task": extra_by_hand(b["path"], b.get("kind", "movie"), b.get("title", ""), b.get("year", ""),
                                                             b.get("season"), b.get("cat", "extras"), b.get("name", ""))})
            if p == "/api/redo":
                return self.send_json(redo_update(b))
            if p == "/api/verify/start":
                return self.send_json(verify_request(b.get("show") or None, bool(b.get("only_new")), full=bool(b.get("full"))))
            if p == "/api/verify/fix":
                return self.send_json(verify_fix(b["path"], b["episode"], b.get("season")))
            if p == "/api/library/delete":
                return self.send_json(delete_episode(b["path"], b.get("redo", True), b.get("why", "")))
            if p == "/api/library/to-extra":
                return self.send_json(library_to_extra(b["path"], b.get("cat", "extras"), b.get("name", "")))
            if p == "/api/organiser/run":
                return self.send_json(organiser_run_now(b.get("folder")))
            if p == "/api/organiser/hold":
                return self.send_json(organiser_hold(b["path"], bool(b.get("hold", True))))
            if p == "/api/arm/hold":
                jid = int(b["job"])
                if b.get("hold", True):
                    HOLD_JOBS[jid] = letters(b.get("title", ""))
                else:
                    HOLD_JOBS.pop(jid, None)
                return self.send_json({"ok": True, "held": sorted(HOLD_JOBS)})
            if p == "/api/changes/undo":
                return self.send_json(revert_run(b["run"]) if b.get("run") else revert_changes(b.get("ids", [])))
            if p == "/api/verify/autofix":
                return self.send_json({"task": autofix_start(float(b.get("threshold", 0.75)))})
            if p == "/api/ha/token":
                tok = secrets.token_urlsafe(32)
                save_settings({"ha_token": tok})
                return self.send_json({"token": tok})
            if p == "/api/twoparts/scan":
                return self.send_json({"task": start_task("twopart", f"{b.get('show') or 'all shows'} – looking for two-parters",
                                                          lambda task: twopart_scan(b.get("show"), task))})
            if p == "/api/twoparts/join":
                return self.send_json({"task": twopart_join(b["key"])})
            if p == "/api/twoparts/ignore":
                return self.send_json(twopart_ignore(b["key"]))
            if p == "/api/shows/refresh":
                return self.send_json(show_refresh_one(str(b.get("name", "")), str(b.get("year") or "")))
            if p == "/api/shows/resort":
                return self.send_json({"task": resort_show(b["show"], bool(b.get("fresh_subs")))})
            if p == "/api/verify/fix-all":
                return self.send_json({"task": fix_all_wrong(b.get("show"))})
            if p == "/api/shows/fix":
                return self.send_json(apply_suggestions(b["show"], b.get("ids", [])))
            if p == "/api/verify/fix-season":
                return self.send_json(verify_fix_season(b["dir"]))
            if p == "/api/verify/renumber":
                return self.send_json({"ok": True, "changes": renumber_episodes(b["plan"])})
            if p == "/api/verify/ok":
                return self.send_json(verify_mark_ok(b["path"]))
            if p == "/api/files/trash":
                return self.send_json(trash_by_hand(b.get("paths", []), b.get("note", "")))
            if p == "/api/update/check":
                return self.send_json(request_update())
            if p == "/api/update/rollback":
                return self.send_json(rollback_update())
            if p == "/api/backup/run":
                return self.send_json(run_backup())
            if p == "/api/digest/test":
                _W["digest_day"] = None
                hour = setting("daily_digest_hour")
                settings()["daily_digest_hour"] = time.localtime().tm_hour
                on = setting("daily_digest")
                settings()["daily_digest"] = True
                try:
                    maybe_digest()
                finally:
                    settings()["daily_digest_hour"], settings()["daily_digest"] = hour, on
                return self.send_json({"ok": True})
            if p == "/api/extras/arm":
                return self.send_json(extras_arm(b["job_id"]))
            if p == "/api/extras/disarm":
                return self.send_json(extras_disarm(b["job_id"]))
            if p == "/api/extras/rescan":
                return self.send_json(extras_scan(b["job_id"]))
            if p == "/api/extras/approve":
                return self.send_json({"task": extras_approve(b["job_id"], b.get("rows", []), b.get("title"), b.get("year"))})
            if p == "/api/extras/discard":
                return self.send_json(extras_discard(b["job_id"]))
            if p == "/api/play/start":
                return self.send_json(start_play(b["path"], b.get("t", 0), b.get("audio")))
            if p == "/api/play/stop":
                stop_play()
                return self.send_json({"ok": True})
            if p == "/api/assign":
                tid = assign_episode(b["path"], b["show_dir"], b["show_name"], b["season"], b["episode"])
                return self.send_json({"ok": True, "task": tid})
            if p == "/api/playall/cut":
                return self.send_json({"task": cut_playall_manual(b["path"], b.get("show", ""), b.get("year", ""),
                                                                  b.get("season", 1), b.get("pieces"))})
            if p == "/api/split/playall":
                return self.send_json({"task": cut_playall_checked(b["path"], b["show"], b.get("year", ""), b["season"])})
            if p == "/api/split/unmatched":
                return self.send_json({"task": split_unmatched(b["path"], b["show"], b.get("year", ""), b["season"])})
            if p == "/api/retry/unmatched":
                tid = retry_unmatched_folder(b["folder"], b["show"], b["season"], b.get("year", ""))
                return self.send_json({"ok": True, "task": tid})
            if p == "/api/retry/inbox":
                return self.send_json(retry_inbox_now(b["folder"]))
            if p == "/api/arm/restart":
                return self.send_json(arm_safe_restart())
            if p == "/api/arm/mainfeature":
                return self.send_json(arm_set_mainfeature(b["job_id"], bool(b["value"])))
            if p == "/api/settings":
                return self.send_json(save_settings(b))
            if p == "/api/telegram/test":
                return self.send_json({"ok": tg("🧪 Test message from the Ripper Pipeline app")})
            if p == "/api/jellyfin/scan":
                jellyfin_scan("manual")
                return self.send_json({"ok": True})
            if p == "/api/pve/test":
                _pve_refresh()
                d = _pve["d"] or {}
                if d.get("error"):
                    raise RuntimeError(d["error"])
                return self.send_json({"ok": True, "cores": d.get("cores"), "fingerprint": setting("pve_fingerprint")})
            if p == "/api/jellyfin/test":
                info = jellyfin("/System/Info")
                return self.send_json({"ok": True, "server": info.get("ServerName"), "version": info.get("Version")})
            if p == "/api/cleanup/trash":
                n, errs, blocked = trash_checked(b.get("ids", []), bool(b.get("force")))
                errs += [f"kept (check failed) – {x}" for x in blocked]
                tidy_note(f"Moved {n} item(s) to trash" + (f", {len(errs)} not moved" if errs else ""))
                if n and setting("jellyfin_auto_scan") and setting("jellyfin_api_key"):
                    _jf["pending"] = True
                return self.send_json({"ok": not errs, "moved": n, "errors": errs})
            if p == "/api/trash/empty":
                return self.send_json({"ok": True, "removed": empty_trash()})
            if p == "/api/tdarr/clear":
                return self.send_json(tdarr_clear(b.get("files", [])))
            if p == "/api/tdarr/requeue":
                return self.send_json(tdarr_requeue(b.get("files", [])))
            if p == "/api/tdarr/bump":
                return self.send_json(tdarr_bump(b["file"]))
            if p == "/api/tdarr/pause":
                return self.send_json(tdarr_pause(b["node"], b["paused"]))
            if p == "/api/failed/dismiss":
                return self.send_json(failed_dismiss(b["keys"], b["job_id"]))
            if p == "/api/arm/identify":
                return self.send_json(arm_identify(b["job_id"]))
            if p == "/api/arm/title":
                _tv_user.add(int(b["job_id"]))
                return self.send_json(arm_set_title(b["job_id"], b["title"], b.get("year", ""), b["video_type"]))
            if p == "/api/arm/start":
                return self.send_json(arm_start_now(b["job_id"]))
            if p == "/api/drive/tray":
                return self.send_json(drive_tray(str(b["drive"]), str(b["action"])))
            if p == "/api/arm/abandon":
                return self.send_json(arm_abandon(b["job_id"]))
            return self.send_json({"error": "not found"}, 404)
        except PermissionError as e:
            return self.send_json({"error": str(e)}, 403)
        except FileExistsError as e:
            return self.send_json({"error": str(e)}, 409)
        except Exception as e:
            jlog("POST error", p, repr(e))
            return self.send_json({"error": str(e)}, 500)


def main():
    if not PASSWORD:
        jlog("WARNING: APP_PASSWORD is not set - the app is open to anyone who can reach it")
    shutil.rmtree(HLS_ROOT, ignore_errors=True)
    HLS_ROOT.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=play_reaper, daemon=True).start()
    threading.Thread(target=watch_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), H)
    srv.daemon_threads = True
    jlog(f"Ripper Pipeline listening on :{PORT}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
