#!/usr/bin/env python3
"""Patch ~/scripts/tvmatch.py (safe to re-run; each part is applied once):
  1. never overwrite a file when moving episodes in or out of the work folder (adds ~1, ~2 ... instead)
  2. set aside a disc's "play all" title (over 3x the median size) in unmatched before matching
  3. after matching, never name a title as an episode when it's over 2.5x the others' length
     (catches a play-all that slipped through, e.g. a disc with only 2-3 titles)
  4. play-alls are caught by LENGTH before matching too (over 2.5x the other titles, even on a disc with
     just 2 titles, or a folder that's already a "(play all)" one) - so they never go through the matcher
Keeps a backup of the previous version as tvmatch.py.bak4 (then .bak5, ...)."""
import shutil, sys
from pathlib import Path

HELPER = '''
def safe_move(src, dst_dir):
    """Move src into dst_dir without ever replacing a file that is already there."""
    src, dst_dir = Path(src), Path(dst_dir)
    dst, n = dst_dir / src.name, 1
    while dst.exists():
        dst = dst_dir / f"{src.stem}~{n}{src.suffix}"
        n += 1
    shutil.move(str(src), dst)
    return dst


def video_seconds(f):
    """Length of a video in seconds (0 if unknown)."""
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                              "-of", "default=nw=1:nk=1", str(f)], capture_output=True, text=True, timeout=60)
        return float(out.stdout.strip() or 0)
    except Exception:
        return 0.0

'''

OLD_IN = '''    for f in folder.rglob("*.mkv"):
        shutil.move(str(f), season_dir / f.name)
'''
NEW_IN = '''    mkvs = list(folder.rglob("*.mkv"))
    sizes = sorted(p.stat().st_size for p in mkvs)
    median = sizes[len(sizes) // 2] if sizes else 0
    for f in mkvs:
        if len(mkvs) >= 3 and f.stat().st_size > 3 * median:
            aside = UNMATCHED / f"{folder.name} (play all)"
            aside.mkdir(parents=True, exist_ok=True)
            safe_move(f, aside)
            log(f"PLAYALL  {f.name} is over 3x the other titles - set aside in unmatched, not matched")
            continue
        safe_move(f, season_dir)
'''

OLD_OUT = '''    leftovers = []
    for f in sorted(season_dir.glob("*.mkv")):
'''
NEW_OUT = '''    leftovers = []
    # PLAYALL-GUARD: a title far longer than the others is a play-all/compilation, never one episode
    lens = {f: video_seconds(f) for f in season_dir.glob("*.mkv")}
    known = sorted(v for v in lens.values() if v > 0)
    typical = known[len(known) // 2] if known else 0
    if len(known) == 2:
        typical = known[0]
    for f in sorted(season_dir.glob("*.mkv")):
        if typical and lens.get(f, 0) > 2.5 * typical:
            log(f"PLAYALL  {f.name} runs {int(lens[f] // 60)} min vs ~{int(typical // 60)} min episodes - not naming it as an episode")
            leftovers.append(f)
            continue
'''


SPLIT = '''    # PLAYALL-SPLIT2: an episode that's only inside a play-all (its own title wasn't on the disc) gets cut out
    # and sent back through the organiser. Episode boundaries come from the chapters that line up with the
    # episodes that WERE ripped (in disc order); chapters that are just scene marks are skipped over.
    for pa in playalls:
        try:
            out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "chapter=start_time:format=duration",
                                  "-of", "default=nw=1:nk=1", str(pa)], capture_output=True, text=True, timeout=120).stdout.split()
            nums = [float(x) for x in out]
            total, starts = nums[-1], nums[:-1]
        except Exception:
            continue
        known = [lens[f] for f in sorted(lens, key=lambda f: f.name) if lens.get(f, 0) > 0]
        segs = playall_segments(starts, total, known)
        missing = [(a, b) for a, b, matched in (segs or []) if not matched]
        if not segs:
            log(f"PLAYALL  {pa.name}: its chapters don't line up with the ripped episodes - left in unmatched for you")
            continue
        if not missing:
            # PLAYALL-BIN: a leftover - every episode came off the disc as its own title. Into the trash (kept a few days).
            bin_dir = Path("/mnt/scratch/arm/media/_trash") / time.strftime("%Y%m%d-%H%M%S") / "play-alls"
            bin_dir.mkdir(parents=True, exist_ok=True)
            safe_move(pa, bin_dir)
            try:
                pa.parent.rmdir()
            except OSError:
                pass
            log(f"PLAYALL  {pa.name}: every episode in it was ripped on its own - moved to the trash")
            continue
        y = re.search(r"\\((\\d{4})\\)", folder.name)
        stem = re.sub(r"\\s*\\(\\d{4}\\).*$", "", folder.name).strip()
        newdir = folder.parent / (f"{stem} from play all ({y.group(1)})" if y else f"{stem} from play all")
        newdir.mkdir(exist_ok=True)
        cut = 0
        for i, (a, b) in enumerate(missing, 1):
            tmp = newdir / f".part_{i:02d}.mkv"
            r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", str(a), "-i", str(pa), "-map", "0", "-c", "copy",
                                "-t", str(b - a), "-map_chapters", "-1", str(tmp)], capture_output=True, timeout=3600)
            if r.returncode == 0 and tmp.exists():
                tmp.rename(newdir / f"part_{i:02d}.mkv")
                cut += 1
            else:
                tmp.unlink(missing_ok=True)
        log(f"PLAYALL  {cut} episode(s) only found inside {pa.name} - cut out into '{newdir.name}' for matching")
'''

ALGO = '''
def playall_segments(starts, end, known):
    """Split a play-all into episodes using its chapter marks.
    starts: chapter start times (s); end: total length; known: lengths of the episodes ripped as their own titles,
    in disc order. Each known episode is used once, in order. Returns [(start, end, matched)] or None."""
    known = [k for k in known if k > 0]
    if not known:
        return None
    pts = sorted({0.0, float(end), *[float(c) for c in starts if 0 < c < end]})
    s = sorted(known)
    med = s[len(s) // 2]
    lo, hi = 0.72 * med, 1.4 * med
    n, K = len(pts), len(known)

    def solve(rhythm):
        best = {(0, 0): (0.0, None)}
        for i in range(1, n):
            for j in range(i):
                L = pts[i] - pts[j]
                if not (lo <= L <= hi):
                    continue
                pen = 0.0
                if rhythm and 0 < j < n - 1:
                    mp, mn = rhythm
                    pen = abs((pts[j] - pts[j - 1]) - mp) + abs((pts[j + 1] - pts[j]) - mn)
                for k in range(K + 1):
                    cur = best.get((j, k))
                    if cur is None:
                        continue
                    opts = [((j, k), (i, k), cur[0] - pen)]                       # a missing episode
                    if k < K and abs(L - known[k]) <= 8:
                        opts.append(((j, k), (i, k + 1), cur[0] + 1000 - pen))    # the next known episode
                    for frm, to, sc in opts:
                        if to not in best or sc > best[to][0]:
                            best[to] = (sc, frm)
        ends = [(best[(n - 1, k)][0], k) for k in range(K + 1) if (n - 1, k) in best]
        if not ends:
            return None
        _, k = max(ends)
        path, st = [], (n - 1, k)
        while best[st][1] is not None:
            frm = best[st][1]
            path.append((frm[0], st[0], st[1] > frm[1]))
            st = frm
        return path[::-1]

    first = solve(None)
    if not first or not any(m for _, _, m in first):
        return None                     # nothing lines up with a ripped episode: chapters aren't usable
    gp, gn = [], []
    for j, i, m in first:
        if m:
            for b in (j, i):
                if 0 < b < n - 1:
                    gp.append(pts[b] - pts[b - 1]); gn.append(pts[b + 1] - pts[b])
    rhythm = (sorted(gp)[len(gp) // 2], sorted(gn)[len(gn) // 2]) if gp else None
    path = (solve(rhythm) if rhythm else None) or first
    return [(pts[j], pts[i], m) for j, i, m in path]

'''


HAVE = '''

LIBRARY_TV = Path("/mnt/media/TV Shows")
SKIPPED = Path("/mnt/scratch/tvmatch/skipped")
HISTORY_DB = Path("/mnt/scratch/pipeline-app/history.db")


def _covers(name, season, episode):
    """True if a file name is that episode, including two-part files like S08E23-E24."""
    m = re.search(r"S(\\d{1,2})E(\\d{1,3})(?:-?E(\\d{1,3}))?", name, re.I)
    if not m or int(m.group(1)) != season:
        return False
    a = int(m.group(2)); b = int(m.group(3)) if m.group(3) else a
    return a <= episode <= b


def library_has(show_dir, season, episode):
    """None = not in Jellyfin yet, "confirmed" = there and the episode check confirmed it, "exists" = there, unconfirmed."""
    sd = LIBRARY_TV / show_dir / f"Season {season:02d}"
    tag = f"S{season:02d}E{episode:02d}"
    found = [f for f in (sd.iterdir() if sd.is_dir() else []) if f.suffix.lower() in (".mkv", ".mp4", ".m4v") and _covers(f.name, season, episode)]  # RANGE-AWARE
    if not found:
        return None
    try:
        import sqlite3
        con = sqlite3.connect(f"file:{HISTORY_DB}?mode=ro", uri=True, timeout=10)
        ok = any(con.execute("SELECT 1 FROM verify WHERE path=? AND verdict='ok'", (str(f),)).fetchone() for f in found)
        con.close()
    except Exception:
        ok = False
    return "confirmed" if ok else "exists"

'''

NEW_FOUND = """    found = [f for f in (sd.iterdir() if sd.is_dir() else []) if f.suffix.lower() in (".mkv", ".mp4", ".m4v") and _covers(f.name, season, episode)]  # RANGE-AWARE"""
COVERS = HAVE[HAVE.index("def _covers("):HAVE.index("def library_has(")]

SKIP = '''        # ALREADY-HAVE: don't encode an episode Jellyfin already has
        have = library_has(show_dir, int(m.group(1)), int(m.group(2))) if m else None
        if have == "confirmed":
            skip_dir = SKIPPED / folder.name
            skip_dir.mkdir(parents=True, exist_ok=True)
            safe_move(f, skip_dir)
            log(f"SKIPPED  {target.name}: already in Jellyfin and confirmed - not encoding it again")
            continue
        if have == "exists":
            keep_dir = UNMATCHED / f"{show_dir} S{int(m.group(1)):02d} already in library"
            keep_dir.mkdir(parents=True, exist_ok=True)
            moved = safe_move(f, keep_dir)
            nice = keep_dir / f"new rip - {target.name}"
            if not nice.exists():
                moved.rename(nice)
            log(f"HAVE     {target.name}: Jellyfin already has it (not confirmed yet) - put in unmatched for you to compare")
            continue
'''


PLAYALL_LEN_HELPER = '''
def looks_playall(f, mkvs, folder):
    """PLAYALL-LEN: far longer than the other titles on the disc (or already set aside as a play-all)."""
    if folder.name.strip().lower().endswith("(play all)"):   # PLAYALL-LEN2: not the "from play all" cut-outs
        return True
    others = sorted(d for d in (video_seconds(o) for o in mkvs if o != f) if d > 0)
    if not others:
        return False
    med = others[len(others) // 2] if len(others) >= 3 else others[0]
    return video_seconds(f) > 2.5 * med

'''

RUN_ONE_PRE = '''    # RUN-ONE: the app's "Match this now" names one folder in .run-now – do just that one, straight away
    only = None
    trigger = Path("/mnt/scratch/tvmatch/.run-now")
    try:
        req = trigger.read_text().strip()
        if req.startswith("{"):
            only = json.loads(req).get("folder")
            trigger.write_text(str(time.time()))      # used up: later runs go back to doing every folder
    except Exception:
        pass
'''
RUN_ONE_IN = '''        if only and str(folder) != only:
            continue
        if only:
            (folder / ".hold").unlink(missing_ok=True)
            (folder / ".nosubs").unlink(missing_ok=True)
            if any(folder.rglob("*.mkv")):
                try:
                    process(folder, key)
                except Exception as e:
                    log(f"ERROR    '{folder.name}': {e}")
            continue
'''


KEEP = '''            # PLAYALL-KEEP: every episode came off the disc as its own title - but keep the play-all in unmatched
            # anyway, in case one of them turns out wrong: the app bins it once the whole season is in your library.
            import json as _json
            (pa.parent / ".playall.json").write_text(_json.dumps({"file": pa.name, "show_dir": show_dir,
                                                                  "season": int(season), "missing": 0}))
            log(f"PLAYALL  {pa.name}: every episode in it was ripped on its own - kept in unmatched until the season is complete")
            continue
'''


HANDOFF = '''        # PLAYALL-SPLIT3: don't cut here (chapter marks alone got it wrong - e.g. cuts at the end credits).
        # The play-all stays in unmatched; the pipeline app listens to it, lines the dialogue up with each episode's
        # subtitles and cuts out only the episodes you don't have, only where that proves the cut is right.
        import json as _json
        (pa.parent / ".cutme.json").write_text(_json.dumps({"file": pa.name, "show_dir": show_dir, "season": int(season),
                                                            "missing": len(missing)}))
        log(f"PLAYALL  {pa.name}: {len(missing)} episode(s) may only be inside it - left in unmatched; the app will cut and check them")
'''


def _add_import(s, line):
    """Add an import BELOW the '#!/usr/bin/env python3' line - that line only works as the very first line, and
    without it the timer runs the script with the shell ('import: not found')."""
    if s.startswith("#!"):
        i = s.index("\n") + 1
        return s[:i] + line + "\n" + s[i:]
    return line + "\n" + s


def _fix_shebang(s):
    """Repair what older versions of this patch did: an import added above the #! line."""
    lines = s.split("\n")
    if lines and not lines[0].startswith("#!"):
        sb = next((k for k, l in enumerate(lines[:6]) if l.startswith("#!")), None)
        if sb is not None:
            lines.insert(0, lines.pop(sb))
            return "\n".join(lines), True
    return s, False


def main():
    p = Path(sys.argv[1] if len(sys.argv) > 1 else Path.home() / "scripts/tvmatch.py")
    s = orig = p.read_text()
    done = []
    s, fixed = _fix_shebang(s)
    if fixed:
        done.append("REPAIRED: the '#!/usr/bin/env python3' line is back at the top, so the timer runs it with Python again")
    if "def safe_move(" not in s:
        i = s.index("\ndef ")
        s = s[:i] + "\n" + HELPER + s[i + 1:]
        assert OLD_IN in s, "move-in loop not found"
        s = s.replace(OLD_IN, NEW_IN)
        s = s.replace("shutil.move(str(f), folder / f.name)", "safe_move(f, folder)")
        done.append("safe moves + play-all set aside before matching")
    elif "def video_seconds(" not in s:
        i = s.index("\ndef safe_move(")
        extra = HELPER[HELPER.index("def video_seconds("):]
        s = s[:i] + "\n" + extra.rstrip() + "\n\n" + s[i + 1:]
    if "PLAYALL-GUARD" not in s:
        assert OLD_OUT in s, "match loop not found"
        s = s.replace(OLD_OUT, NEW_OUT)
        done.append("long titles can't be named as an episode")
    if "PLAYALL-SPLIT" not in s and "PLAYALL-GUARD" in s:
        a1 = "    for f in mkvs:\n        if len(mkvs) >= 3"
        a2 = "            safe_move(f, aside)\n"
        a3 = "    log(f\"DONE     {show_dir} season {season}\")"
        assert a1 in s and a2 in s and a3 in s, "split anchors not found"
        s = s.replace(a1, "    playalls = []\n" + a1, 1)
        s = s.replace(a2, "            playalls.append(safe_move(f, aside))\n", 1)
        s = s.replace(a3, SPLIT + a3, 1)
        done.append("episodes only inside a play-all get cut out and matched")
    if "def playall_segments(" not in s and "def safe_move(" in s:
        i = s.index("\ndef safe_move(")
        s = s[:i] + ALGO.rstrip() + "\n" + s[i:]
    if "PLAYALL-SPLIT" in s and "PLAYALL-SPLIT2" not in s:      # replace the first version (it cut scene chapters)
        a = s.index("    # PLAYALL-SPLIT:")
        b = s.index("    log(f\"DONE     {show_dir} season {season}\")", a)
        s = s[:a] + SPLIT + s[b:]
        done.append("play-all splitting follows the ripped episodes instead of every chapter")
    if "ALREADY-HAVE" not in s:
        anchor = "        if target and not target.exists():\n"
        assert anchor in s, "match-out anchor not found"
        s = s.replace(anchor, SKIP + anchor, 1)
        i = s.index("\ndef safe_move(")
        s = s[:i] + HAVE.rstrip() + "\n" + s[i:]
        done.append("episodes Jellyfin already has (confirmed) aren't encoded again")
    if "ALREADY-HAVE" in s and "RANGE-AWARE" not in s:
        old = "    found = [f for f in (sd.iterdir() if sd.is_dir() else []) if tag in f.name.upper() and f.suffix.lower() in (\".mkv\", \".mp4\", \".m4v\")]"
        assert old in s, "library_has line not found"
        s = s.replace(old, NEW_FOUND, 1)
        i = s.index("\ndef library_has(")
        s = s[:i] + "\n" + COVERS.rstrip() + "\n" + s[i:]
        done.append("two-part episodes (S08E23-E24) count as both when checking what Jellyfin has")
    if "# HOLD:" not in s:
        anchor = "        if not any(folder.rglob(\"*.mkv\")) or not settled(folder):\n"
        assert anchor in s, "main loop anchor not found"
        s = s.replace(anchor, "        if (folder / \".hold\").exists():\n            continue          # HOLD: you're naming these yourself in the app\n" + anchor, 1)
        done.append("folders you put on hold in the app are left alone")
    if "# RUN-ONE" not in s:
        anchor = "    for folder in sorted(p for p in INBOX.iterdir() if p.is_dir()):\n"
        assert anchor in s, "main loop header not found"
        s = s.replace(anchor, RUN_ONE_PRE + anchor + RUN_ONE_IN, 1)
        done.append("'Match this now' runs the matcher on just that folder")
    if "PLAYALL-LEN" not in s and "def safe_move(" in s:
        old = "        if len(mkvs) >= 3 and f.stat().st_size > 3 * median:\n"
        assert old in s, "play-all size check not found"
        s = s.replace(old, "        if (len(mkvs) >= 3 and f.stat().st_size > 3 * median) or looks_playall(f, mkvs, folder):  # PLAYALL-LEN\n", 1)
        old2 = '            aside = UNMATCHED / f"{folder.name} (play all)"\n'
        if old2 in s:
            s = s.replace(old2, '            aside = UNMATCHED / (folder.name if "play all" in folder.name.lower() else f"{folder.name} (play all)")\n', 1)
        s = s.replace('log(f"PLAYALL  {f.name} is over 3x the other titles - set aside in unmatched, not matched")',
                      'log(f"PLAYALL  {f.name} is a play-all (far longer than the other titles) - set aside in unmatched, not matched")')
        i = s.index("\ndef safe_move(")
        s = s[:i] + "\n" + PLAYALL_LEN_HELPER.rstrip() + "\n" + s[i:]
        done.append("play-alls are spotted by length before matching (2-title discs too), so the matcher never tries them")
    old_len = '    if "play all" in folder.name.lower():\n        return True\n    others = sorted'
    if "PLAYALL-LEN2" not in s and old_len in s:
        s = s.replace(old_len, '    if folder.name.strip().lower().endswith("(play all)"):   # PLAYALL-LEN2: not the "from play all" cut-outs\n        return True\n    others = sorted', 1)
        done.append("episodes cut out of a play-all are matched, not set aside again")
    old_nc = '            log(f"PLAYALL  {pa.name}: every episode in it was ripped on its own - nothing to cut")\n            continue\n'
    if "PLAYALL-BIN" not in s and old_nc in s:
        new_nc = ('            # PLAYALL-BIN: a leftover - every episode came off the disc as its own title. Into the trash (kept a few days).\n'
                  '            bin_dir = Path("/mnt/scratch/arm/media/_trash") / time.strftime("%Y%m%d-%H%M%S") / "play-alls"\n'
                  '            bin_dir.mkdir(parents=True, exist_ok=True)\n'
                  '            safe_move(pa, bin_dir)\n'
                  '            try:\n                pa.parent.rmdir()\n            except OSError:\n                pass\n'
                  '            log(f"PLAYALL  {pa.name}: every episode in it was ripped on its own - moved to the trash")\n'
                  '            continue\n')
        s = s.replace(old_nc, new_nc, 1)
        if "import time" not in s:
            s = _add_import(s, "import time")
        done.append("a play-all whose episodes were all ripped on their own goes to the trash")
    if "PLAYALL-BIN" in s and "PLAYALL-KEEP" not in s:
        a = s.index("            # PLAYALL-BIN:")
        b = s.index("            continue\n", a) + len("            continue\n")
        s = s[:a] + KEEP + s[b:]
        done.append("play-alls are no longer binned after the rip - they stay in unmatched until the app sees the whole season in your library")
    if "PLAYALL-SPLIT2" in s and "PLAYALL-SPLIT3" not in s:
        a = s.index("        y = re.search(", s.index("# PLAYALL-SPLIT2"))
        end_mark = "for matching\")\n"
        b = s.index(end_mark, a) + len(end_mark)
        s = s[:a] + HANDOFF + s[b:]
        nosegs = "        if not segs:\n"
        if nosegs in s:      # chapters don't fit the ripped episodes (or none were ripped): the app can still work it out by ear
            i = s.index(nosegs)
            j = s.index("            continue\n", i) + len("            continue\n")
            s = s[:i] + "        if not segs:\n            missing = [None]\n" + s[j:]
        done.append("play-alls are no longer cut here - the app cuts them, only where the dialogue proves the cut is right")
    if s == orig:
        print("already patched"); return
    if "import subprocess" not in s and "subprocess" not in s.split("\ndef ")[0]:
        s = _add_import(s, "import subprocess")
    compile(s, str(p), "exec")
    n = 4
    while p.with_name(f"{p.name}.bak{n}").exists():
        n += 1
    shutil.copy2(p, p.with_name(f"{p.name}.bak{n}"))
    p.write_text(s)
    print(f"patched ({p.name}.bak{n} kept): " + "; ".join(done))


main()
