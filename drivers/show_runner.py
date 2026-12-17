"""drivers/show_runner.py
Runs a saved show (drivers/show_library.py) once drivers/show_engine.py has
started it. Two modes, picked by whether the show has songs yet:

  play    -- the playlist plays in order. Each song ends its saved way:
             "full" (Auto-DJ's normal cue-out), "quiz" (as soon as its
             questions + leaderboard are done) or "cut" (at `at` seconds).
             A spin item runs the wheel before the song after it, rigged to
             that song's decade. When the last song ends the show stops
             (outro). Mid-show deviations (a manual skip, an off-script song)
             are played live and never change the save.
  record  -- a new show (designed on the panel, or the hands-off default):
             songs are picked live from its decade range and appended to the
             save as they play, each with how it ended.

Round decades (2026-11-21): a round may declare a decade (state.round_decade,
drivers/round_engine.py). Its wheel spin lands on that decade -- never on
whatever the next song happens to be -- and its songs come from it: the next
playlist song of that decade is played (other-decade songs in between are
skipped), or a song from the library when the playlist has none left.

Hooks: deck_orchestrator._begin_move() asks intercept_next() before any
"next" move (that is where spins and the end of the playlist happen),
auto_dj_engine reports why it is moving on (note_ending), and update(now) is
pumped every frame from show_engine.update().
"""
import os
import random
import time

import config
from state import state
from drivers import show_library

_show = None         # the running show (a copy)
_mode = None         # "play" | "record" | None
_items = []          # play: [{"type": "song", "path", "ending", "at", ...} | {"type": "spin"}]
_pos = -1            # play: index into _items of the song playing now
_on_script = False   # the playing song is the scripted one (its ending is enforced)
_cur_path = ""
_pending_ending = ""  # why the move that is about to happen was made
_pending_at = None
_rec_count = 0        # record: songs appended so far
_cut_fired = False
_resume_at = 0.0      # backup takeover: the first song to START after this is a song change


# --------------------------------------------------------------- helpers
def _library_by_file():
    from drivers.music_library import music_library
    return {os.path.basename(t["path"]): t for t in music_library.all_tracks()}


def track_decade(track):
    from drivers.music_library import sanitize_track_key
    from drivers.music_metadata_engine import get_metadata_for
    meta = get_metadata_for(sanitize_track_key(track["title"], track["artist"])) or {}
    return meta.get("decade") or ""


def wheel_can_land(decade):
    from drivers import intro_wheel
    return intro_wheel.can_land(decade)


def _elapsed(now):
    return max(0.0, now - state.now_playing_started_at) if state.now_playing_started_at else 0.0


def running_name():
    return _show["name"] if _show else ""


def mode():
    return _mode


# ----------------------------------------------------------------- start
def begin(show):
    """show_engine.start_show(): this show is about to run."""
    global _show, _mode, _items, _pos, _on_script, _cur_path, _pending_ending, _pending_at
    global _rec_count, _cut_fired, _resume_at
    _show = show
    _resume_at = 0.0
    _pos, _on_script, _cut_fired = -1, False, False
    _cur_path = state.now_playing_path
    _pending_ending, _pending_at = "", None
    _rec_count = 0
    state.show_song_ending = ""
    _items = []
    if show_library.song_items(show):
        _mode = "play"
        lib = _library_by_file()
        for it in show["items"]:
            if it["type"] == "spin":
                _items.append({"type": "spin"})
                continue
            track = lib.get(it["file"])
            if track is None:
                print(f"[SHOW] '{it['file']}' is missing from the library -- skipped.")
                continue
            _items.append(dict(it, path=track["path"], track=track))
        # drop spins with no song after them, and back-to-back spins
        cleaned = []
        for i, it in enumerate(_items):
            if it["type"] == "spin":
                if not any(x["type"] == "song" for x in _items[i + 1:]):
                    continue
                if cleaned and cleaned[-1]["type"] == "spin":
                    continue
            cleaned.append(it)
        _items = cleaned
        print(f"[SHOW] Playing '{show['name']}' ({sum(1 for i in _items if i['type'] == 'song')} songs).")
    else:
        _mode = "record"
        print(f"[SHOW] Recording '{show['name']}' as it plays.")
    show_library.touch_played(show["name"])


def forget_current():
    """show_engine._enter_dark() (2026-12-07): whatever was playing when the show was loaded has been
    stopped, so it is not "already playing". begin() runs before BLACK, and START NEW GAME keeps the
    music on until BLACK -- the old song's path got taken as the current one, so a show opening on that
    same song never counted it: the playlist stayed before song 1, the next song was a random library
    pick (off-script), and song 1 came round again after it."""
    global _cur_path
    _cur_path = ""


def stop():
    """The show is over (outro) or abandoned -- nothing left to enforce."""
    global _show, _mode, _items
    _show, _mode, _items = None, None, []
    state.show_song_ending = ""


def _next_song_index(after):
    for i in range(after + 1, len(_items)):
        if _items[i]["type"] == "song":
            return i
    return None


def _spin_before(index):
    return index is not None and index > 0 and _items[index - 1]["type"] == "spin"


def _live():
    return state.show_phase == "live" and not state.show_background


def spin_owed():
    """A new round opens with a wheel spin that hasn't run yet (2026-12-12): no song questions until
    it has -- the round's first question belongs to the round's first song, after the wheel lands."""
    return (_mode in ("record", "play") and _live()
            and (state.round_wheel_pending or state.show_spin_active))


def _round_song(after):
    """The next song for the running round: (index or None, path). With a round decade, the next
    playlist song from that decade (None, library pick) when there is none; else the next song."""
    dec = state.round_decade
    nxt = _next_song_index(after)
    if not dec:
        return nxt, (_items[nxt]["path"] if nxt is not None else None)
    i = nxt
    while i is not None:
        if track_decade(_items[i]["track"]) == dec:
            return i, _items[i]["path"]
        i = _next_song_index(i)
    return None, _pick_from_decade(dec)


def next_round_song():
    """drivers/round_engine.py ("Wait, how much?" intro): a song from the round's decade to open the
    round on -- the playlist's next one from that decade when a saved show is playing, else a library
    pick (None when the round has no decade / nothing fits)."""
    dec = state.round_decade
    if not dec:
        return None
    if _mode == "play":
        return _round_song(_pos)[1]
    return _pick_from_decade(dec)


def round_changed():
    """drivers/round_engine.py: a new round (maybe a new decade) -- re-cue the song after this one."""
    if not _live() or not state.round_decade:
        return
    if _mode == "play":
        idx, path = _round_song(_pos)
    elif _mode == "record":
        path = _pick_from_decade(state.round_decade)
    else:
        return
    if path:
        from drivers import deck_orchestrator
        deck_orchestrator.set_cued_track(path)


def upcoming_tracks():
    """The playlist's songs after the one playing now, in order (library track dicts). Used by
    Cliffhanger (2026-11-24), which takes its songs from the playlist so the designer can show them."""
    if _mode != "play":
        return []
    out, i = [], _next_song_index(_pos)
    while i is not None:
        out.append(_items[i]["track"])
        i = _next_song_index(i)
    return out


def show_decades():
    """The decades this show is about (2026-11-24): the running round's decade if it has one, else
    every decade holding at least 10% of the playlist's songs, else the show's allowed decades."""
    if state.round_decade:
        return [state.round_decade]
    if _mode == "play" and _items:
        counts = {}
        songs = [it for it in _items if it["type"] == "song"]
        for it in songs:
            d = track_decade(it["track"])
            if d:
                counts[d] = counts.get(d, 0) + 1
        total = sum(counts.values())
        if total:
            return sorted(d for d, n in counts.items() if n >= max(1, 0.10 * total))
    return list(state.show_allowed_decades or [])


def track_genre(track):
    from drivers.music_library import sanitize_track_key
    from drivers.music_metadata_engine import get_metadata_for
    meta = get_metadata_for(sanitize_track_key(track["title"], track["artist"])) or {}
    return meta.get("genre") or ""


def genre_share(genre):
    """Fraction (0-1) of the running show's genre-tagged songs that are `genre` (2026-12-17). No show
    playlist: 1.0 if the show allows only that genre, 0.0 if it allows others but not it, else None."""
    if _mode == "play" and _items:
        tagged = [g for g in (track_genre(it["track"]) for it in _items if it["type"] == "song") if g]
        if tagged:
            return sum(1 for g in tagged if g == genre) / len(tagged)
    allowed = list(state.show_allowed_genres or [])
    if allowed:
        return 1.0 if allowed == [genre] else (0.0 if genre not in allowed else None)
    return None


# ----------------------------------------------------------- show opening
def opening():
    """What the show opens with, after the intro theme: (decade, path).
    decade "" = no wheel. path None = let the normal pick choose."""
    if _mode == "play":
        first = _next_song_index(-1)
        if first is None:
            return "", None
        spin = _spin_before(first) or state.round_wheel_pending   # round 1 may open with a wheel spin
        state.round_wheel_pending = False
        if state.round_decade:
            idx, path = _round_song(-1)
            if not path:
                print(f"[SHOW] No {state.round_decade} song to open with -- playing the playlist's first.")
                idx, path = first, _items[first]["path"]
            decade = state.round_decade if spin else ""
        else:
            path = _items[first]["path"]
            decade = track_decade(_items[first]["track"]) if spin else ""
        if decade and not wheel_can_land(decade):
            print(f"[SHOW] Opening spin skipped -- the wheel has no {decade} slot yet.")
            decade = ""
        return decade, path
    if _mode == "record" and state.round_decade:
        path = _pick_from_decade(state.round_decade)
        spin = state.round_wheel_pending or (_show and _show.get("intro"))
        state.round_wheel_pending = False
        if path:
            if spin and wheel_can_land(state.round_decade):
                show_library.append_item(_show["name"], {"type": "spin"})
                return state.round_decade, path
            return "", path
    if _mode == "record" and _show and _show.get("intro"):
        decades = [d for d in show_library.decades_between(_show["low"], _show["high"]) if wheel_can_land(d)]
        if not decades:
            return "", None
        for decade in random.sample(decades, len(decades)):
            path = _pick_from_decade(decade)
            if path:
                show_library.append_item(_show["name"], {"type": "spin"})
                return decade, path
    return "", None


def _pick_from_decade(decade):
    from drivers.music_library import music_library
    from drivers import deck_orchestrator
    pool = [t for t in music_library.all_tracks() if track_decade(t) == decade]
    pool = deck_orchestrator._apply_show_filters(pool) or pool
    return random.choice(pool)["path"] if pool else None


# ------------------------------------------------------------ deck hooks
def note_ending(reason):
    """drivers/auto_dj_engine.py, right before it fires a transition."""
    global _pending_ending
    _pending_ending = reason


def note_move():
    """drivers/deck_orchestrator.py::_begin_move() -- a song change is being
    triggered. Stamps how far into the song that happened (the new song only
    lands after the crossfade)."""
    global _pending_at
    if _mode == "record" and _pending_at is None and state.show_phase == "live":
        _pending_at = round(_elapsed(time.time()), 1)


def intercept_next():
    """deck_orchestrator._begin_move(), before a "next" move. Returns
    ("spin", decade, path) to run the wheel first, "stop" to end the show
    instead (the playlist is done), or None to move normally."""
    global _pending_ending
    if _mode == "record" and _live() and state.round_wheel_pending:
        from drivers import round_engine
        if not round_engine.price_round_live():
            state.round_wheel_pending = False
            dec = state.round_decade or random.choice(
                [d for d in (state.show_allowed_decades or show_library.DECADES) if wheel_can_land(d)] or [""])
            path = _pick_from_decade(dec) if dec else None
            if path and wheel_can_land(dec):
                show_library.append_item(_show["name"], {"type": "spin"})
                print(f"[SHOW] {state.round_name} opens with a wheel spin ({dec}).")
                return ("spin", dec, path)
            print(f"[SHOW] Round-opening spin skipped -- no {dec or 'dated'} song / wheel slot.")
        return None
    if _mode != "play" or state.show_phase != "live":
        return None
    automatic = bool(_pending_ending)
    nxt = _next_song_index(_pos)
    from drivers import round_engine
    if state.round_wheel_pending and not round_engine.price_round_live():
        # A new round set to open with a wheel spin (drivers/round_engine.py): spin before its first
        # song. With a round decade the wheel lands on it (not on whatever the next song is).
        # 2026-12-15: checked BEFORE the end-of-playlist test -- a decade round playing library picks
        # (no next scripted song) used to return early here, so the spin never ran and spin_owed()
        # held back every question for the rest of the round.
        state.round_wheel_pending = False
        if state.round_decade or nxt is None or not _spin_before(nxt):
            idx, path = _round_song(_pos)
            decade = state.round_decade or (track_decade(_items[nxt]["track"]) if nxt is not None else "")
            if path and decade and wheel_can_land(decade):
                print(f"[SHOW] {state.round_name} opens with a wheel spin ({decade}).")
                return ("spin", decade, path)
            print(f"[SHOW] Round-opening spin skipped -- no {decade or 'undated'} song / wheel slot.")
    if nxt is None:
        # Any "next" off the last scripted song ends the show -- not only an
        # auto-DJ one (when the track wasn't identified, auto-DJ never fires,
        # and the deck used to roll on into random songs).
        if _on_script and not state.round_decade:
            _pending_ending = ""
            return "stop"
        return None
    if round_engine.price_round_live():
        return None     # "Wait, how much?" round: no wheel spins
    if state.round_decade:
        # A playlist spin inside a decade round lands on the round's decade too.
        idx, path = _round_song(_pos)
        if idx is not None and _spin_before(idx) and _on_script and wheel_can_land(state.round_decade):
            return ("spin", state.round_decade, path)
        return None
    if _spin_before(nxt) and _on_script:
        song = _items[nxt]
        decade = track_decade(song["track"])
        if wheel_can_land(decade):
            return ("spin", decade, song["path"])
        print(f"[SHOW] Spin skipped -- the wheel has no {decade or 'undated'} slot yet.")
    return None


# ------------------------------------------------------------ song change
def _close_recorded(default_reason, use_now=False):
    global _pending_ending, _pending_at
    if _mode != "record" or not _rec_count:
        _pending_ending, _pending_at = "", None
        return
    reason = _pending_ending or default_reason
    at = None if use_now else _pending_at
    if at is None:
        at = round(_elapsed(time.time()), 1)
    if reason in ("quiz", "full"):
        show_library.set_last_song_ending(_show["name"], reason)
    else:
        show_library.set_last_song_ending(_show["name"], "cut", at)
    _pending_ending, _pending_at = "", None


def _on_song_change(path):
    global _pos, _on_script, _rec_count, _cut_fired, _pending_ending, _pending_at
    _cut_fired = False
    if _mode == "record":
        _close_recorded("cut")
        from drivers.deck_orchestrator import get_now_playing
        title, artist = get_now_playing()
        show_library.append_item(_show["name"], {
            "type": "song", "file": os.path.basename(path),
            "title": title or os.path.basename(path), "artist": artist or "", "ending": "full"})
        _rec_count += 1
        return
    if _mode != "play":
        return
    _pending_ending, _pending_at = "", None
    nxt = _next_song_index(_pos)
    if nxt is not None and _items[nxt]["path"] == path:
        _pos, _on_script = nxt, True
    else:
        # Later in the playlist first; then anywhere (a BACK onto an earlier
        # scripted song must re-sync, or the last song never ends the show).
        later = next((i for i in list(range(_pos + 1, len(_items))) + list(range(0, max(_pos, 0)))
                      if _items[i]["type"] == "song" and _items[i]["path"] == path), None)
        if later is not None:
            _pos, _on_script = later, True
        else:
            _on_script = False   # off-script: plays live, the script resumes after it
            print(f"[SHOW] Off-script song {os.path.basename(path)!r} -- playing it live.")
    from drivers import deck_orchestrator
    if state.round_decade:
        _idx, path = _round_song(_pos)      # skips playlist songs from other decades
        if path:
            deck_orchestrator.set_cued_track(path)
        return
    upcoming = _next_song_index(_pos)
    if upcoming is not None:
        deck_orchestrator.set_cued_track(_items[upcoming]["path"])


def snapshot():
    """Where the running show is, for the backup Pi (drivers/failover_engine.py)."""
    if _show is None:
        return None
    songs = [i for i, it in enumerate(_items) if it["type"] == "song"]
    nxt = _next_song_index(_pos)
    cur = _items[_pos] if _mode == "play" and 0 <= _pos < len(_items) else None
    return {
        "name": _show["name"],
        "mode": _mode,
        "pos": _pos,
        "song_number": songs.index(_pos) + 1 if _pos in songs else 0,
        "song_count": len(songs),
        "on_script": _on_script,
        "file": os.path.basename(cur["path"]) if cur else "",
        "next_file": os.path.basename(_items[nxt]["path"]) if nxt is not None else "",
        "next_title": _items[nxt].get("title", "") if nxt is not None else "",
        "next_artist": _items[nxt].get("artist", "") if nxt is not None else "",
        # The saved show itself, so the backup can run it even if the web sync
        # hasn't brought it over yet (a recording show grows as it plays).
        "data": show_library.get(_show["name"]) or _show,
    }


def resume_on_song(path):
    """RESUME (2026-12-15): the show comes back on the song it was on -- line the playlist up so that
    song is the one about to play (its playlist slot when it has one; off-script otherwise)."""
    global _pos, _on_script, _cur_path, _resume_at
    if _mode != "play":
        return
    idx = next((i for i, it in enumerate(_items) if it["type"] == "song" and it["path"] == path), None)
    if idx is None:
        base = os.path.basename(path)
        idx = next((i for i, it in enumerate(_items)
                    if it["type"] == "song" and os.path.basename(it["path"]) == base), None)
    if idx is not None:
        _pos = idx - 1      # _on_song_change() finds it as the next song when it starts
        while _pos >= 0 and _items[_pos]["type"] != "song":
            _pos -= 1
    _cur_path = state.now_playing_path
    _resume_at = time.time()


def resume_point(snap):
    """Backup takeover: line the playlist up on the song the other Pi was
    playing. Returns (path, decade) of the NEXT song to play -- (None, "")
    when that was the last song (play mode) or when the next song is picked
    live (record mode, path None, decade "")."""
    global _pos, _on_script, _cur_path, _resume_at
    if _mode != "play":
        return None, ""
    target = snap.get("file", "")
    idx = next((i for i, it in enumerate(_items)
                if it["type"] == "song" and os.path.basename(it["path"]) == target), None)
    if idx is None:
        # The song isn't in our library copy: fall back to its playlist slot.
        idx = min(int(snap.get("pos", -1)), len(_items) - 1)
    _pos, _on_script = idx, True
    # Whatever this deck last held is not a song change -- but the next song
    # to start is, even if it's the same file (it may be the one this Pi
    # played last).
    _cur_path = state.now_playing_path
    _resume_at = time.time()
    nxt = _next_song_index(_pos)
    if nxt is None:
        return None, ""
    decade = ""
    if _spin_before(nxt):
        d = track_decade(_items[nxt]["track"])
        if d and wheel_can_land(d):
            decade = d
    return _items[nxt]["path"], decade


def ending_rule():
    """The saved ending of the song playing now ("" = live behaviour)."""
    if _mode != "play" or not _on_script or _pos < 0:
        return ""
    return _items[_pos].get("ending", "full")


def note_show_end():
    """drivers/show_engine.py::start_outro() -- the show stopped."""
    if _mode == "record":
        _close_recorded("cut", use_now=True)
        print(f"[SHOW] '{_show['name']}' saved: {_rec_count} song(s).")
    stop()


# ------------------------------------------------------------------ frame
def update(now):
    global _cur_path, _cut_fired, _pending_ending, _resume_at
    if _mode is None or state.show_phase != "live" or state.medley_active or state.show_spin_active:
        return
    path = state.now_playing_path
    # (a resumed song starts part-way in: its "started at" is back-dated by its start offset)
    if (_resume_at and path
            and state.now_playing_started_at + float(getattr(state, "now_playing_start_offset", 0) or 0) >= _resume_at):
        _resume_at = 0.0
        _cur_path = path
        _on_song_change(path)
    elif path and path != _cur_path:
        _cur_path = path
        _on_song_change(path)

    rule = ending_rule()
    state.show_song_ending = rule
    if rule != "cut" or _cut_fired:
        return
    at = _items[_pos].get("at", 0.0)
    from drivers import deck_orchestrator
    if _elapsed(now) < at or deck_orchestrator.has_pending_move():
        return
    _cut_fired = True
    _pending_ending = "cut"
    if _next_song_index(_pos) is None:
        from drivers import show_engine
        print(f"[SHOW] Last song cut at {at:.0f}s -- ending the show.")
        show_engine.stop_show(natural=True)
        return
    from drivers import auto_dj_engine
    print(f"[SHOW] Cutting to the next song at {at:.0f}s.")
    auto_dj_engine.advance_now()
