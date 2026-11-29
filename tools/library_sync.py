"""library_sync.py <practice|rig|user@host> [--dry-run] [--prune] [--no-restart]

This PC holds the MASTER music library: audio/music and the per-song data made here (cue-outs, medley
analysis, hook words, tags, light energy). The songs are not public, so they never go online; this pushes
them over the home network to a show machine whenever it is reachable.

What it does, in order:
 1. Copies tools/library_remote.py to the machine (its side of the job) and lists the machine's audio/music.
 2. Sends every song that is missing there or differs (size, or same size with a different md5), streamed
    over ssh, checked by md5, with this PC's file time kept so the analysis made here stays valid there.
 3. Songs the machine has and this PC doesn't are only REPORTED; --prune moves them to
    ~/music_removed_<date>/ on the machine (never deleted).
 4. Song data: songs it just sent take this PC's cue-out / medley / hook-word entries; every other song
    only gets what the machine is missing (so a cue or look edited on the machine is kept). Tags and light
    energy are only filled in where the machine has none. Questions are not part of this -- they sync
    through the online master copy (drivers/question_sync.py).
 5. The data merge runs with the app stopped, then the app is started again (skip with --no-restart; the
    merge then waits for the next run).
"""
import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
MUSIC = os.path.join(ROOT, "audio", "music")
AUDIO = (".mp3", ".wav", ".flac", ".m4a", ".ogg")   # Sound Forge .sfk peak files etc. stay behind
KEY = os.path.expanduser("~/.ssh/trivia_pi")
APP_DIR = "game-show-orchestrator"           # under the machine's home directory
TARGETS = {"practice": "mark@192.168.1.26", "rig": "mark@192.168.1.29"}   # rig IP moves -- pass user@host if so
SSH = ["ssh", "-i", KEY, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15"]


def b64(x):
    return base64.b64encode((x if isinstance(x, str) else json.dumps(x)).encode("utf-8")).decode("ascii")


class Machine:
    def __init__(self, host):
        self.host = host
        self.helper = f"{APP_DIR}/tools/library_remote.py"

    def run(self, cmd, stdin=None, check=True, timeout=600):
        r = subprocess.run(SSH + [self.host, cmd], stdin=stdin, capture_output=True, timeout=timeout)
        if check and r.returncode:
            raise RuntimeError(f"{cmd[:60]}: {r.stderr.decode('utf-8', 'replace').strip()}")
        return r.stdout.decode("utf-8", "replace")

    def helper_cmd(self, *args, py="python3"):
        return f"cd ~/{APP_DIR} && {py} tools/library_remote.py " + " ".join(args)

    def upload_helper(self):
        with open(os.path.join(ROOT, "tools", "library_remote.py"), "rb") as f:
            self.run(f"mkdir -p ~/{APP_DIR}/tools && cat > ~/{self.helper}.tmp && mv ~/{self.helper}.tmp ~/{self.helper}", stdin=f)

    def manifest(self):
        return json.loads(self.run(self.helper_cmd("manifest")))

    def md5s(self, names):
        return json.loads(self.run(self.helper_cmd("md5", b64(names)))) if names else {}

    def send(self, name):
        p = os.path.join(MUSIC, name)
        st = os.stat(p)
        want = md5(p)
        for attempt in range(3):
            try:
                with open(p, "rb") as f:
                    got = self.run(self.helper_cmd("recv", b64(name), str(st.st_size), str(int(st.st_mtime))), stdin=f).strip()
                if got == want:
                    return
                print(f"   md5 mismatch on {name}, retrying")
            except (RuntimeError, subprocess.TimeoutExpired) as e:
                print(f"   {name}: {e} -- retrying")
                time.sleep(3)
        raise RuntimeError(f"could not send {name}")

    def app_running(self):
        return self.run(self.helper_cmd("running")).strip() == "yes"

    def stop_app(self):
        self.run("pkill -TERM -f '[m]ain.py'; for i in $(seq 1 30); do pgrep -f '[m]ain.py' >/dev/null || exit 0; sleep 1; done; "
                 "pkill -KILL -f '[m]ain.py'; pkill -x cloudflared; exit 0", check=False)

    def start_app(self):
        # start.sh sleeps before exec-ing the app; the ssh session must stay up a few seconds (see memory notes)
        self.run(f"cd ~/{APP_DIR} && (setsid ./start.sh >/dev/null 2>&1 < /dev/null &) ; sleep 8", check=False, timeout=60)


def md5(path, _cache={}):
    st = os.stat(path)
    k = (path, st.st_size, int(st.st_mtime))
    if k not in _cache:
        h = hashlib.md5()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        _cache[k] = h.hexdigest()
    return _cache[k]


def local_manifest():
    out = {}
    for n in sorted(os.listdir(MUSIC)):
        p = os.path.join(MUSIC, n)
        if os.path.isfile(p) and not n.startswith(".") and n.lower().endswith(AUDIO):
            st = os.stat(p)
            out[n] = [st.st_size, int(st.st_mtime)]
    return out


def song_data(names, pushed):
    """Per-song data from this PC for the given files, in the shape library_remote.py apply expects."""
    os.environ.setdefault("FACTOID_AI_ENABLED", "0")
    from drivers.music_library import music_library, sanitize_track_key
    from drivers.music_metadata_engine import music_metadata_engine as mme
    from drivers import light_prefs_engine as lpe

    def load(name):
        try:
            with open(os.path.join(ROOT, name), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}
    cues, medley, hooks = load("track_cues.json"), load("medley_analysis.json"), load("hook_words.json")
    by_name = {os.path.basename(t["path"]): t for t in music_library.all_tracks()}
    songs = {}
    for n in names:
        t = by_name.get(n)
        key = sanitize_track_key(t["title"], t["artist"]) if t else None
        songs[n] = {"key": key, "cues": cues.get(n), "medley": medley.get(n), "hooks": hooks.get(n),
                    "meta": mme.get(key) if key else None, "energy": lpe.get_energy_for(key) if key else None}
    return {"pushed": sorted(pushed), "songs": songs}


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    if len(args) != 1:
        sys.exit(__doc__)
    m = Machine(TARGETS.get(args[0], args[0]))
    dry = "--dry-run" in flags
    print(f"Master library: {MUSIC}")
    m.upload_helper()
    mine, theirs = local_manifest(), m.manifest()
    print(f"this PC: {len(mine)} songs   {m.host}: {len(theirs)} songs")
    missing = [n for n in mine if n not in theirs]
    resize = [n for n in mine if n in theirs and theirs[n][0] != mine[n][0]]
    retime = [n for n in mine if n in theirs and theirs[n][0] == mine[n][0] and theirs[n][1] != mine[n][1]]
    changed = []
    if retime:                                  # same size, different time: only a real content change counts
        rm = m.md5s(retime)
        changed = [n for n in retime if rm.get(n) != md5(os.path.join(MUSIC, n))]
    extra = [n for n in theirs if n not in mine]
    todo = missing + resize + changed
    print(f"to send: {len(missing)} new, {len(resize) + len(changed)} changed;  only on {m.host}: {len(extra)}")
    for n in extra:
        print("   only there:", n)
    if dry:
        for n in todo:
            print("   would send:", n)
        return
    for i, n in enumerate(todo, 1):
        print(f"   [{i}/{len(todo)}] {n}")
        m.send(n)
    if extra and "--prune" in flags:
        print(m.run(m.helper_cmd("stash", b64(extra))))
    # song data for every master song (the machine only fills its gaps), with sent files taking ours outright
    data = song_data([n for n in mine], todo)
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
        tmp = f.name
    remote_data = f"~/{APP_DIR}/.library_sync_data.json"
    with open(tmp, "rb") as f:
        m.run(f"cat > {remote_data}", stdin=f)
    os.remove(tmp)
    was_running = m.app_running()
    if was_running and "--no-restart" in flags:
        print("App is running and --no-restart was given: song data NOT merged (run again to merge).")
        return
    if was_running:
        print("stopping the app for the data merge ...")
        m.stop_app()
    try:
        out = m.run(m.helper_cmd("apply", remote_data, py=".venv/bin/python"), timeout=900)
        print("merged:", out.strip().splitlines()[-1] if out.strip() else "(nothing)")
    finally:
        if was_running:
            print("starting the app again ...")
            m.start_app()
            print("app running:", m.app_running())


if __name__ == "__main__":
    main()
