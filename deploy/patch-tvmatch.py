#!/usr/bin/env python3
"""One-off patch for ~/scripts/tvmatch.py (run once, safe to re-run):
  * never overwrite a file when moving episodes in or out of the work folder (adds ~1, ~2 ... instead)
  * set aside a disc's "play all" title (over 3x the median size) in unmatched instead of matching it
Keeps a backup as tvmatch.py.bak4."""
import re, shutil, sys
from pathlib import Path

p = Path(sys.argv[1] if len(sys.argv) > 1 else Path.home() / "scripts/tvmatch.py")
s = p.read_text()
if "def safe_move(" in s:
    print("already patched"); sys.exit(0)

helper = '''
def safe_move(src, dst_dir):
    """Move src into dst_dir without ever replacing a file that is already there."""
    src, dst_dir = Path(src), Path(dst_dir)
    dst, n = dst_dir / src.name, 1
    while dst.exists():
        dst = dst_dir / f"{src.stem}~{n}{src.suffix}"
        n += 1
    shutil.move(str(src), dst)
    return dst

'''
i = s.index("\ndef ")
s = s[:i] + "\n" + helper + s[i + 1:]

old_in = '''    for f in folder.rglob("*.mkv"):
        shutil.move(str(f), season_dir / f.name)
'''
new_in = '''    mkvs = list(folder.rglob("*.mkv"))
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
assert old_in in s, "move-in loop not found"
s = s.replace(old_in, new_in)
n_back = s.count("shutil.move(str(f), folder / f.name)")
s = s.replace("shutil.move(str(f), folder / f.name)", "safe_move(f, folder)")
shutil.copy2(p, p.with_name(p.name + ".bak4"))
p.write_text(s)
compile(s, str(p), "exec")
print(f"patched: safe moves in, {n_back} put-backs made safe, play-all titles set aside")
