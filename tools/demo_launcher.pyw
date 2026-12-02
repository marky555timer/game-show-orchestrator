"""Triviacade Demo (2026-12-02): the Windows laptop's desktop shortcut runs this.

Plays saved shows for a demonstration: the full game board fills the screen with a live QR code --
phones that scan it join the game for real, alongside bot teams. Each show waits at its intro (theme
looping, as for a host) until any key is pressed, then runs wheel spins -> rounds -> intermissions ->
outro by itself, then the next show waits at its intro. Esc on the board stops everything.
Spacebar: whatever comes next -- the intro moves on, an intermission ends, or the next song.

  * Runs a COPY of the program in %LOCALAPPDATA%\\TriviacadeDemo (refreshed from this project folder on
    every launch; the songs are linked, not copied), so the demo never changes the project's own files.
  * TRIVIACADE_DEMO=1 (config.DEMO_MODE): its OWN public link (the board's QR code and the admin
    address shown under the board point at it); triviacade.com/play stays with the real rig. Nothing is
    synced to triviacade.com or the rigs. Admin pages over the public link use the usual password
    (the copy's web_auth.json, taken from the Lenovo); on this laptop http://localhost:8765 needs none.
  * This is only a starter: the program itself runs from its source with Python -- no .exe to build.
  * The shows come from the copy's shows.json (taken from the Lenovo when the demo was set up).
  * The show playing is drivers/selftest_engine.py's SELF TEST: no host, bots on this machine.

  pythonw tools/demo_launcher.pyw ["show name"]     (no name = a random show)
"""
import json
import os
import random
import subprocess
import sys
import time
import urllib.request

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEMO = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "TriviacadeDemo")
BASE = "http://127.0.0.1:8765"
BOT_TEAMS = 6
LOG = os.path.join(DEMO, "demo.log")
NO_WINDOW = 0x08000000   # CREATE_NO_WINDOW


def say(msg, error=False):
    """A message box (there's no console)."""
    try:
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        (messagebox.showerror if error else messagebox.showinfo)("Triviacade Demo", msg)
        root.destroy()
    except Exception:
        pass


def note(msg):
    os.makedirs(DEMO, exist_ok=True)
    with open(os.path.join(DEMO, "launcher.log"), "a", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")


def api(path, body=None, timeout=5):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, data=data, method="GET" if body is None else "POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def kill_leftovers():
    """A demo app or its bots left over from an earlier run (only processes running from the demo copy)."""
    ps = ("Get-CimInstance Win32_Process | Where-Object { ($_.Name -like 'python*' -and "
          "($_.CommandLine -like '*TriviacadeDemo*' -or $_.CommandLine -like '*-m graphics.rig_view*')) -or "
          "($_.Name -eq 'cloudflared.exe' -and $_.CommandLine -like '*localhost:8765*') } | "
          "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }")
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], creationflags=NO_WINDOW,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def port_busy():
    import socket
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", 8765)) == 0


def wait_port_free(seconds=20):
    """A demo just closed can hold the web port for a few seconds (2026-12-02: a relaunch right after
    one died at once, the port still taken)."""
    end = time.time() + seconds
    while port_busy() and time.time() < end:
        time.sleep(0.5)


def refresh_copy():
    os.makedirs(DEMO, exist_ok=True)
    r = subprocess.run(["robocopy", SRC, DEMO, "/E", "/R:1", "/W:1", "/NFL", "/NDL", "/NJH", "/NJS", "/NP",
                        "/XD", os.path.join(SRC, ".git"), os.path.join(SRC, ".venv"), os.path.join(SRC, ".venv-1"),
                        os.path.join(SRC, "audio"), os.path.join(SRC, "tools", "add_tracks"),
                        os.path.join(SRC, "web_previews"), os.path.join(SRC, "dist"), os.path.join(SRC, "build"),
                        os.path.join(SRC, ".claude"), "__pycache__",
                        "/XF", "shows.json", "last_show.json", "selftest.json", "practice_rig.json",
                        "failover_role.json", "web_auth.json", "admin_sessions.json", "question_sync_state.json",
                        "anthropic_key.txt", "*.whl", "*.log"],
                       creationflags=NO_WINDOW, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if r.returncode >= 8:
        raise RuntimeError(f"copying the program failed (robocopy {r.returncode})")
    audio = os.path.join(DEMO, "audio")
    if not os.path.exists(audio):           # the songs stay where they are: a link, not 11 GB of copies
        subprocess.run(["cmd", "/c", "mklink", "/J", audio, os.path.join(SRC, "audio")],
                       creationflags=NO_WINDOW, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with open(os.path.join(DEMO, "practice_rig.json"), "w", encoding="utf-8") as f:
        json.dump({"fps": 30}, f)           # the full game board on screen (graphics/rig_view.py)
    try:
        os.remove(os.path.join(DEMO, "selftest.json"))   # a fresh run every launch
    except FileNotFoundError:
        pass


def main():
    note("launch")
    if not os.path.exists(os.path.join(DEMO, "shows.json")):
        say(f"No shows found for the demo.\n\nExpected {os.path.join(DEMO, 'shows.json')}.", error=True)
        return
    kill_leftovers()
    try:
        refresh_copy()
    except Exception as e:
        note(f"copy failed: {e}")
        say(f"Could not prepare the demo:\n{e}", error=True)
        return

    python = os.path.join(SRC, ".venv", "Scripts", "pythonw.exe")
    if not os.path.exists(python):
        python = sys.executable
    env = dict(os.environ, TRIVIACADE_DEMO="1", PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    shows = app = None
    for attempt in (1, 2):                   # one more go if it dies at once
        wait_port_free()
        log = open(LOG, "w", encoding="utf-8")
        app = subprocess.Popen([python, "-u", os.path.join(DEMO, "main.py")], cwd=DEMO, env=env,
                               stdout=log, stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
        note(f"app started, pid {app.pid} (try {attempt})")
        # Wait for the app's web server, then start a show playing by itself
        for _ in range(120):
            if app.poll() is not None:
                note(f"the app stopped at once (exit {app.returncode})")
                break
            try:
                shows = api("/api/shows")
                break
            except Exception:
                time.sleep(1)
        if shows is not None:
            break
        kill_leftovers()
    if shows is None:
        note("the app never came up")
        say(f"The demo didn't start. Details are in\n{LOG}", error=True)
        kill_leftovers()
        return
    names = [s["name"] for s in shows.get("shows", [])]
    want = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] in names else (random.choice(names) if names else "")
    settings = next((s.get("settings") for s in shows.get("shows", []) if s["name"] == want), None) or {}
    body = {"win_score": int(settings.get("win_score") or 1000),
            "intermission_minutes": int(settings.get("intermission_minutes") or 5), "show_name": want}
    time.sleep(3)
    try:
        r = api(f"/api/selftest/start?lingers=20&teams={BOT_TEAMS}", body, timeout=20)
        note(f"show {want!r} started: {r}")
    except Exception as e:
        note(f"starting the show failed: {e}")
        say(f"The demo couldn't start a show:\n{e}", error=True)

    app.wait()                               # until Esc on the board (or the app stops)
    note(f"app ended ({app.returncode})")
    kill_leftovers()                         # the bot teams


if __name__ == "__main__":
    main()
