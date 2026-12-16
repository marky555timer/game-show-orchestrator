# graphics/tv_video.py
"""Full-screen video on the rig's TV (2026-12-14, operator): the Simon intro title card.

Runs inside the TV board process (graphics/rig_view.py). The show app says, in every board datagram,
which clip should be on the TV and how far into it the show is ("tvvid": {"clip", "el", "paused"},
or nothing). This starts VLC full-screen over the board at that point, keeps it within half a
second of the show (restarting at the right spot if it drifts), and closes it when the show says
stop -- or pauses (blackout / pause), or the clip ends. The board window underneath keeps drawing;
the board's self-check is skipped while a clip covers it (busy()).

The clip is silent: the song plays from the show app as always, so sound never depends on the TV.
"""
import os
import subprocess
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLIPS = {
    "simon_intro": os.path.join(ROOT, "video", "simon_intro_tv.mp4"),
}
LEAD = 0.5           # VLC takes about this long to put its first frame up
DRIFT = 0.6          # restart if the clip is this far from where the show is
END_MARGIN = 0.4     # don't (re)start this close to the clip's end

_proc = None
_clip = None
_started_mono = 0.0  # when VLC was launched
_started_el = 0.0    # clip time it was launched at
_lengths = {}


def _length(path):
    if path not in _lengths:
        try:
            out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                  "-of", "default=nw=1:nk=1", path], capture_output=True, text=True, timeout=10)
            _lengths[path] = float(out.stdout.strip())
        except Exception:
            _lengths[path] = 0.0
    return _lengths[path]


def busy():
    return _proc is not None and _proc.poll() is None


def _stop(why):
    global _proc, _clip
    if _proc is not None:
        if _proc.poll() is None:
            _proc.terminate()
            try:
                _proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                _proc.kill()
        print(f"[TV VIDEO] {_clip} off ({why}).")
    _proc, _clip = None, None


def _start(clip, path, el):
    global _proc, _clip, _started_mono, _started_el
    at = max(0.0, el + LEAD)
    # VLC (2026-12-14): uses the Pi 5's HEVC decoder -- ~2% CPU; ffplay decoded in software at ~2.2 cores.
    cmd = ["cvlc", "-q", "--fullscreen", "--no-audio", "--no-osd", "--no-video-title-show",
           "--play-and-exit", "--no-repeat", "--no-loop"]
    if at > 0.05:
        cmd.append(f"--start-time={at:.2f}")
    cmd.append(path)
    env = dict(os.environ)
    _proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, env=env)
    _clip, _started_mono, _started_el = clip, time.monotonic(), at - LEAD
    print(f"[TV VIDEO] {clip} on at {at:.2f}s.")


def update(want):
    """Every board frame. want: the datagram's "tvvid" (None = no clip)."""
    if not want or want.get("paused"):
        if _proc is not None:
            _stop("paused" if want else "show moved on")
        return
    clip = want.get("clip")
    path = CLIPS.get(clip)
    if not path or not os.path.exists(path):
        return
    el = float(want.get("el", 0.0))
    if _proc is not None and _clip == clip:
        if _proc.poll() is not None:
            return          # finished on its own (--play-and-exit): stay off until the show stops asking
        if abs((_started_el + time.monotonic() - _started_mono) - el) > DRIFT:
            _stop("drifted")
        else:
            return
    elif _proc is not None:
        _stop("another clip")
    if el < _length(path) - END_MARGIN:
        _start(clip, path, el)


def close():
    _stop("board closing")
