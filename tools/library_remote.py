"""Machine side of tools/library_sync.py -- copied to each show machine on every run, never run by hand.

The PC holds the master music library (audio/music plus the per-song data made there). This helper lets the
PC see what a machine has, stream files to it and merge song data into it. File names travel base64-encoded
so no shell ever has to quote them.

    library_remote.py manifest                      -> {name: [size, mtime]} of audio/music
    library_remote.py md5 <b64 json [names]>        -> {name: md5}
    library_remote.py recv <b64 name> <size> <mtime>   (file bytes on stdin) -> md5 of what landed
    library_remote.py stash <b64 json [names]>      -> moves those files to ~/music_removed_<date>/
    library_remote.py running                       -> "yes" if the app is running
    library_remote.py apply <song_data.json>        (app's venv python, app STOPPED) merge song data
"""
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MUSIC = os.path.join(APP, "audio", "music")
INCOMING = os.path.join(APP, "audio", ".incoming")


def b64(s):
    return base64.b64decode(s).decode("utf-8")


def md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def manifest():
    out = {}
    for n in os.listdir(MUSIC):
        p = os.path.join(MUSIC, n)
        if os.path.isfile(p) and n.lower().endswith((".mp3", ".wav", ".flac", ".m4a", ".ogg")):
            st = os.stat(p)
            out[n] = [st.st_size, int(st.st_mtime)]
    print(json.dumps(out))


def recv(name, size, mtime):
    if "/" in name or name.startswith("."):
        sys.exit("bad name")
    os.makedirs(INCOMING, exist_ok=True)
    tmp = os.path.join(INCOMING, name + ".part")
    h = hashlib.md5()
    got = 0
    with open(tmp, "wb") as f:
        for chunk in iter(lambda: sys.stdin.buffer.read(1 << 20), b""):
            f.write(chunk)
            h.update(chunk)
            got += len(chunk)
    if got != size:
        os.remove(tmp)
        sys.exit(f"short file: {got} of {size} bytes")
    os.utime(tmp, (mtime, mtime))          # keeps the PC's size:mtime signature, so its analysis stays valid
    os.replace(tmp, os.path.join(MUSIC, name))
    print(h.hexdigest())


def stash(names):
    d = os.path.expanduser(time.strftime("~/music_removed_%Y%m%d"))
    os.makedirs(d, exist_ok=True)
    for n in names:
        p = os.path.join(MUSIC, n)
        if os.path.isfile(p):
            shutil.move(p, os.path.join(d, n))
            print("moved", n, "->", d)


def running():
    r = subprocess.run(["pgrep", "-f", "[m]ain.py"], capture_output=True, text=True)
    print("yes" if r.stdout.strip() else "no")


def _write_json(path, data):
    day = time.strftime("%Y%m%d")
    bak = f"{path}.before-libsync-{day}"
    if os.path.exists(path) and not os.path.exists(bak):
        shutil.copy2(path, bak)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
    with open(tmp, encoding="utf-8") as f:
        json.load(f)                          # never replace a store with something unreadable
    os.replace(tmp, path)


def _load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _sig(path):
    st = os.stat(path)
    return f"{st.st_size}:{int(st.st_mtime)}"


def apply(data_path):
    """Merges the PC's song data. Files the PC just sent take the PC's entries outright (the audio changed);
    every other song only gets what this machine is missing, so edits made here are kept."""
    os.chdir(APP)
    sys.path.insert(0, APP)
    data = json.load(open(data_path, encoding="utf-8"))
    pushed = set(data["pushed"])
    songs = data["songs"]
    report = {}
    for store, field in (("track_cues.json", "cues"), ("medley_analysis.json", "medley"), ("hook_words.json", "hooks")):
        path = os.path.join(APP, store)
        have = _load_json(path)
        n = 0
        for name, s in songs.items():
            entry = s.get(field)
            if entry is None or not os.path.isfile(os.path.join(MUSIC, name)):
                continue
            mine = have.get(name)
            stale = (isinstance(mine, dict) and isinstance(entry, dict) and "sig" in mine
                     and mine.get("sig") != _sig(os.path.join(MUSIC, name)) and entry.get("sig") == _sig(os.path.join(MUSIC, name)))
            if name in pushed or mine is None or stale:
                if mine != entry:
                    have[name] = entry
                    n += 1
        if n:
            _write_json(path, have)
        report[store] = n
    from drivers.music_metadata_engine import music_metadata_engine as mme
    from drivers import light_prefs_engine as lpe
    tags = energy = 0
    for name, s in songs.items():
        key, meta = s.get("key"), s.get("meta")
        if not key or not os.path.isfile(os.path.join(MUSIC, name)):
            continue
        cur = mme.get(key) or {}
        if meta and not (cur.get("genre") or cur.get("decade")):
            fields = {k: meta[k] for k in ("explicit", "slow_dance", "never_charted", "decade", "genre", "energy_rank")
                      if k in meta and meta[k] not in (None, "")}
            if meta.get("date_added"):
                fields["date_added"] = meta["date_added"]
            if fields:
                mme.save(key, **fields)
                tags += 1
        if s.get("energy") and not lpe.get_energy_for(key):
            lpe.save_energy(key, s["energy"])
            energy += 1
    report["tags"], report["energy"] = tags, energy
    print(json.dumps(report))


if __name__ == "__main__":
    cmd, args = sys.argv[1], sys.argv[2:]
    if cmd == "manifest":
        manifest()
    elif cmd == "md5":
        print(json.dumps({n: md5(os.path.join(MUSIC, n)) for n in json.loads(b64(args[0]))
                          if os.path.isfile(os.path.join(MUSIC, n))}))
    elif cmd == "recv":
        recv(b64(args[0]), int(args[1]), int(args[2]))
    elif cmd == "stash":
        stash(json.loads(b64(args[0])))
    elif cmd == "running":
        running()
    elif cmd == "apply":
        apply(args[0])
    else:
        sys.exit("unknown command " + cmd)
