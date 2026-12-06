#!/usr/bin/env python3
"""Patch ~/scripts/tvmatch.py (safe to re-run; each part is applied once):
  1. never overwrite a file when moving episodes in or out of the work folder (adds ~1, ~2 ... instead)
  2. set aside a disc's "play all" title (over 3x the median size) in unmatched before matching
  3. after matching, never name a title as an episode when it's over 2.5x the others' length
     (catches a play-all that slipped through, e.g. a disc with only 2-3 titles)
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


SPLIT = '''    # PLAYALL-SPLIT: an episode that's only inside a play-all (its own title wasn't on the disc) gets cut out
    # by chapter and sent back through the organiser as a new folder
    for pa in playalls:
        try:
            out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "chapter=start_time,end_time", "-of", "csv=p=0", str(pa)],
                                 capture_output=True, text=True, timeout=120).stdout
            chaps = [tuple(float(x) for x in l.split(",")[:2]) for l in out.strip().splitlines() if l.count(",") >= 1]
        except Exception:
            chaps = []
        known = [v for v in lens.values() if v > 0]
        missing = [(a, b) for a, b in chaps if b - a >= 600 and not any(abs((b - a) - k) <= 8 for k in known)]
        if not chaps or not missing or len(missing) == len(chaps):
            continue          # chapters aren't one-per-episode here: leave it for a human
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


def main():
    p = Path(sys.argv[1] if len(sys.argv) > 1 else Path.home() / "scripts/tvmatch.py")
    s = orig = p.read_text()
    done = []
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
    if s == orig:
        print("already patched"); return
    if "import subprocess" not in s and "subprocess" not in s.split("\ndef ")[0]:
        s = "import subprocess\n" + s
    compile(s, str(p), "exec")
    n = 4
    while p.with_name(f"{p.name}.bak{n}").exists():
        n += 1
    shutil.copy2(p, p.with_name(f"{p.name}.bak{n}"))
    p.write_text(s)
    print(f"patched ({p.name}.bak{n} kept): " + "; ".join(done))


main()
