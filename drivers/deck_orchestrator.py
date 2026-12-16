"""Deck orchestration: advances "next"/"back" track transitions using the
native audio/dj_engine.py instead of puppeting Rekordbox over MIDI.

Public API (trigger_track_move, update, has_pending_move, get_now_playing)
is unchanged in shape from the old MIDI-based version, so inputs/gamepad.py,
web/remote_server.py, and drivers/auto_dj_engine.py needed no logic changes
at their call sites -- only this module's internals changed, plus a small
import swap at the 3 call sites that used to import get_rekordbox_track from
drivers/rekordbox_driver.py (see 2026-08-07 migration).

state.deck1_track / deck2_track / deckN_confident / deckN_track_source keep
their existing meaning too -- populated here from an exact file-tag read
instead of an OCR guess, so every track is now "source": "native" and always
confident (there's nothing left to be unsure about once you're reading the
file directly instead of a screenshot of someone else's software).

trigger_announced_track_move() is the sweeper/VO-choreographed transition
(replaces audio_engine.py's retired play_station_announcement(), see
drivers/auto_dj_engine.py) -- used by Auto-DJ's own automatic transitions.
trigger_track_move() (manual gamepad/web "next"/"back") checks
state.auto_announce_enabled itself and picks announced-vs-plain to match
(2026-08-08) -- one setting governs every transition, not just Auto-DJ's.

Continuous preload (2026-08-07 -- fixes an audible stutter on "next"): a
transition used to decode its track AND (on first use of a given file) its
sweeper/announcement synchronously close to trigger time. The sweeper/
announcement decode in particular happened inside update(), on the main
per-frame thread, which could stall the ramp-scheduler thread (audio/
dj_engine.py) badly enough to produce an audible glitch right as the
transition started -- the one moment it's most audible. Fix, two parts:
  1. _warm_sound_cache() decodes every sweeper/announcement file into
     _sound_cache once, in the background, at import time. There are only a
     few dozen of these short files total, so holding all of them decoded is
     cheap, and it means _load_cached() is a plain dict lookup at every
     trigger from then on -- never a decode.
  2. _preloaded_track holds the *next* track, fully decoded, ready to go,
     maintained continuously: one gets queued at import time, and a new one
     starts decoding the moment the current one gets consumed by a trigger.
     Only ever one track ahead is held in RAM (not the whole library --
     that's ~17GB of decoded PCM for a library this size), matching the
     original "pre-decode during the prior track's runway" design goal.
  A trigger that finds nothing preloaded yet (e.g. two rapid manual presses)
  falls back to the old reactive background-load path rather than failing.

Track decode itself later moved out of the process entirely (2026-08-08):
buffer-size increases and dropping the decode thread's OS priority
(audio/dj_engine.py's _lower_current_thread_priority) both measurably
helped a dropout landing right when a decode starts, but neither fully
cleared it -- a thread in the same process can still compete with the
real-time audio callback/ramp-scheduler threads for CPU scheduling to some
degree no matter what priority hint it's given. _decode_process
(audio/dj_engine.py's DecodeProcess) runs decode in a genuinely separate OS
process instead, which cannot compete with them at all. Sweeper/
announcement decode stayed in-process (_load_cached/_warm_sound_cache) --
small one-shot files, not worth the IPC overhead.

Play history (2026-08-08 -- fixes "back" replaying random tracks instead of
the actual previous one): _history is every track played this session, in
order, with _history_index marking which entry is currently active. "back"
steps the index down and replays that exact track; "next" steps back up
through any history you'd stepped away from (so back-then-next returns you
to where you were) before falling through to picking a fresh track once
you're at the head. Only the head-of-history "pick fresh" path is preloaded
-- back/forward-through-history are rare, deliberate actions compared to the
continuous auto-DJ forward flow the preload exists for, so they just take
the small reactive-load path instead of needing their own preload buffer.
"""
import glob
import os
import random
import threading
import time

import config
from state import state
from drivers.music_library import music_library
from drivers.branding_engine import notify_deck_change
from drivers import lighting_engine
from audio.dj_engine import (
    DJEngine, DecodeProcess, load_out_of_process,
    SWEEPER_OVERLAP_SECONDS, _lower_current_thread_priority,
)

CROSSFADE_SECONDS = 1.5
_TRACK_HISTORY_SIZE = 8
_SWEEPER_HISTORY_SIZE = 3
_DECK_NAMES = {1: "deck1", 2: "deck2"}

dj_engine = DJEngine()
# Track decode runs in a separate OS process (audio/decode_worker.py), not
# just a background thread -- see DecodeProcess's docstring, 2026-08-08.
# Sweeper/announcement decode (small, one-shot, warmed once at startup) stays
# in-process via dj_engine.load() -- not worth the IPC overhead for files
# that are only ever decoded once each, for the whole session.
_decode_process = DecodeProcess()

_pending = None  # {"phase", target_deck, track, sound, busy_until, announced}
_sweeper_history = []
_announcement_deck = []       # shuffled remaining announcement paths for the current cycle
_last_announcement_played = None
_sound_cache = {}  # path -> loaded Sound, for the small fixed pool of sweepers/announcements

_preloaded_track = None  # {"track": ..., "sound": ...} once ready, else None
_preload_in_flight = False

_history = []  # every track played this session, in order
_history_index = -1  # index of the currently-active entry in _history

# Web remote "Cue" button (2026-08-12): operator picks a specific track from
# the Library page to play next, overriding both the normal random pick and
# a pending back-history replay. One-shot -- cleared the instant it's
# consumed by a "next" move, not sticky across multiple transitions. Holds
# the track's path (music_library's own stable identity), not a track dict,
# so it stays valid even if the library gets rescanned in between.
#
# 2-deep as of 2026-08-15 (Hot Track feature): index 0 = the "next" override
# (set_cued_track()), index 1 = "after next" (queue_cued_track_after_next(),
# Hot Track only -- used when a YouTube import isn't ready in time to safely
# take the very next slot). Every "next" move in _begin_move() consumes
# slot 0 and promotes slot 1 up into slot 0, so a slot-1 entry always lands
# exactly one transition later than whatever was already about to play.
# Always the same list object -- plain item assignment throughout, no
# `global` needed anywhere that mutates it.
_cued_track_paths = [None, None]
# path -> seconds: where a cued song starts instead of 0s (2026-11-23: Cliffhanger starts each song at
# its chorus). Applied when the song lands, while it is still silent under the crossfade.
_start_offsets = {}


def set_start_offset(path, seconds):
    """The next time `path` lands on a deck it starts `seconds` in (0 / None = from the top)."""
    if path and seconds and seconds > 0:
        _start_offsets[path] = float(seconds)
    else:
        _start_offsets.pop(path, None)


def _pick_next_track():
    tracks = music_library.all_tracks()
    if not tracks:
        return None
    # A cued song is what plays next, so preload that one (2026-10-17: a saved
    # show's next song, or the song after a stab, must already be decoded to
    # start on time).
    if _cued_track_paths[0] is not None:
        cued = next((t for t in tracks if t["path"] == _cued_track_paths[0]), None)
        if cued is not None:
            return cued
    recent_paths = {t["path"] for t in _history[-_TRACK_HISTORY_SIZE:]}
    candidates = [t for t in tracks if t["path"] not in recent_paths]
    if not candidates:
        candidates = tracks  # exhausted the no-repeat window -- everything's fair game again

    # Remote's "next track = medley songs only" checkbox: lets the operator
    # walk the hottest tracks to dress each with lighting. Falls back to the
    # whole library if the pool has nothing left outside the no-repeat window.
    try:
        from drivers import medley_engine
        pool = medley_engine.next_only_paths()
    except Exception as e:
        print(f"[DECK] medley-only filter skipped: {e}")
        pool = None
    if pool:
        in_pool = [t for t in candidates if t["path"] in pool] or [t for t in tracks if t["path"] in pool]
        if in_pool:
            candidates = in_pool

    filtered = _apply_show_filters(candidates)
    if filtered:
        candidates = filtered
    # else: the Setup page's filters would eliminate every remaining
    # candidate for this pick -- ignore them just this once rather than
    # stall playback (same defensive philosophy as
    # config.QUIZ_GATE_EMPTY_CACHE_TIMEOUT_SECONDS elsewhere).

    return random.choice(candidates)


def drop_preload():
    """Forget the speculatively preloaded next song so the next pick is made fresh
    (a category round just changed what may be picked). update() preloads again."""
    global _preloaded_track
    _preloaded_track = None


def _apply_show_filters(candidates):
    """Trivia Night show flow (2026-08-13): the Setup page's crowd-matching
    checkboxes, wiring drivers/music_metadata_engine.py's tags (previously
    unused -- "Phase 3, not yet wired") into actual track picking.
    Untagged tracks (or tracks with an untagged genre specifically) pass
    through unfiltered on a per-field basis -- only ~90% of the library is
    tagged, and treating "unknown" as "exclude" would silently starve the
    rotation for a partially-tagged library."""
    from drivers import category_round_engine
    if category_round_engine.filtering():
        candidates = category_round_engine.filter_tracks(candidates)
    if not (state.show_exclude_explicit or state.show_exclude_slow_dance
            or state.show_exclude_never_charted or state.show_allowed_genres
            or state.show_allowed_decades or state.show_require_decade
            or state.show_energy_max):
        return candidates  # no filters active -- skip the metadata lookup entirely

    from drivers.music_metadata_engine import get_metadata_for
    from drivers.music_library import sanitize_track_key

    out = []
    for t in candidates:
        meta = get_metadata_for(sanitize_track_key(t["title"], t["artist"]))
        if meta is None:
            # A show only plays songs with a known decade (2026-10-17 design);
            # background music only plays known low-energy songs.
            if not (state.show_require_decade or state.show_energy_max):
                out.append(t)
            continue
        if state.show_require_decade and not meta.get("decade"):
            continue
        if state.show_energy_max and not (meta.get("energy_rank") and meta["energy_rank"] <= state.show_energy_max):
            continue
        if state.show_exclude_explicit and meta.get("explicit"):
            continue
        if state.show_exclude_slow_dance and meta.get("slow_dance"):
            continue
        if state.show_exclude_never_charted and meta.get("never_charted"):
            continue
        if state.show_allowed_genres and meta.get("genre") and meta["genre"] not in state.show_allowed_genres:
            continue
        if state.show_allowed_decades and meta.get("decade") and meta["decade"] not in state.show_allowed_decades:
            continue
        out.append(t)
    return out


def set_cued_track(path):
    """Web remote Cue button/upload-auto-cue (web/remote_server.py): makes
    `path` (a music_library track's own "path" field) the next track a
    "next" move plays, overriding the normal random pick AND a pending
    back-history replay -- the operator explicitly chose this one, so it
    should win over passively stepping forward through where "back" had
    been. Resolved fresh (and consumed) inside _begin_move() at the moment
    "next" is actually pressed, not here, so it's correct regardless of
    whatever got speculatively preloaded in between (see _begin_move).
    Only ever touches slot 0 -- see queue_cued_track_after_next() for slot 1.

    A preload of some other song is dropped so the cued one gets decoded
    ahead of time instead (update() restarts the preload once nothing is in
    flight)."""
    global _preloaded_track
    _cued_track_paths[0] = path
    if path and _preloaded_track is not None and _preloaded_track["track"]["path"] != path:
        _preloaded_track = None


def queue_cued_track_after_next(path):
    """Hot Track feature only (drivers/hot_track_engine.py): queues `path`
    for the transition AFTER whatever's already going to play next. Never
    touches slot 0 -- the track already lined up to play next keeps its
    slot untouched, per the Hot Track 30s cue-placement barrier."""
    _cued_track_paths[1] = path


def clear_cued_track():
    """Only clears slot 0. A slot-1 entry, if any, is untouched and
    promotes to slot 0 on the very next transition -- same as if slot 0 had
    never been set."""
    _cued_track_paths[0] = None


def get_cued_track():
    """Current slot-0 cue, resolved against the live library (a cued file
    that's since been deleted resolves to None), for web/remote_server.py's
    /api/library/tracks status. Does NOT consume it -- purely a read."""
    if _cued_track_paths[0] is None:
        return None
    return next((t for t in music_library.all_tracks() if t["path"] == _cued_track_paths[0]), None)


def peek_next_track():
    """The song the next "next" move will play, if known: the cue, else the preloaded pick (read-only;
    drivers/win_sequence_engine.py's intermission fit, 2026-11-23)."""
    cued = get_cued_track()
    if cued is not None:
        return cued
    pre = _preloaded_track
    return pre["track"] if pre else None


def get_queued_after_next_track():
    """Read-only peek at slot 1 -- not consumed. Not wired to any UI yet;
    exposed for a possible future Library-page "queued after next" indicator."""
    if _cued_track_paths[1] is None:
        return None
    return next((t for t in music_library.all_tracks() if t["path"] == _cued_track_paths[1]), None)


def _pick_with_history(paths, history, history_size):
    if not paths:
        return None
    candidates = [p for p in paths if p not in history] or paths
    choice = random.choice(candidates)
    history.append(choice)
    if len(history) > history_size:
        history.pop(0)
    return choice


_transition_class_turns = {}


def _transition_style_for(sweeper_path):
    """Light-transition shape for this song change: paired with the
    sweeper's class (config.SWEEPER_TRANSITION_STYLES, keyed by file-name
    prefix, longest match first), rotating within that class; a plain
    crossfade (or an unknown class) takes config.TRANSITION_STYLES in turn."""
    styles, key = config.TRANSITION_STYLES or ["wipe_lr"], ""
    if sweeper_path:
        stem = os.path.splitext(os.path.basename(sweeper_path))[0].lower()
        for k in sorted(config.SWEEPER_TRANSITION_STYLES, key=len, reverse=True):
            if stem.startswith(k):
                styles, key = config.SWEEPER_TRANSITION_STYLES[k] or styles, k
                break
    turn = _transition_class_turns.get(key, 0)
    _transition_class_turns[key] = turn + 1
    style = styles[turn % len(styles)]
    print(f"[TRANSITION] {style} (sweeper class '{key or 'none'}')")
    return style


def _pick_sweeper():
    paths = glob.glob(os.path.join(config.SWEEPERS_DIR, "*.wav"))
    return _pick_with_history(paths, _sweeper_history, _SWEEPER_HISTORY_SIZE)


def _announcement_files(folder):
    return (glob.glob(os.path.join(folder, "*.wav")) + glob.glob(os.path.join(folder, "*.mp3")))


def _decade_announcement_folder(decade):
    """audio/announcements/70s (or /1970s) for a "1970s" song; None if there's no such folder or it's
    empty. 2000s and later: /2000s or /00s."""
    if not decade:
        return None
    for name in (decade, decade[2:]):
        folder = os.path.join(config.ANNOUNCEMENTS_DIR, name)
        if os.path.isdir(folder) and _announcement_files(folder):
            return folder
    return None


_decade_decks = {}        # decade folder -> its shuffled clips not yet played this cycle
_decades_spent = set()    # decade folders used up: their songs take general clips until the general pile reshuffles


def _pick_announcement(track=None):
    """Shuffled-deck selection, not independent random.choice(): every
    announcement clip plays exactly once before any of them repeat -- like
    dealing through a shuffled deck of cards and reshuffling once it's
    empty. Plain random re-selection (the old "avoid the last N plays"
    window _pick_with_history uses for sweepers) can still resurface the
    same clip well before every other one has had a turn on a small
    announcements pool -- a deck guarantees full coverage first.

    Decade clips (2026-11-29, operator's choice A): a song from the 1970s takes the clips in
    audio/announcements/70s first, each once, in shuffled order; once they're used up its songs take
    the general clips (the top of audio/announcements) until the general pile has been dealt through,
    and then the decade clips come back. A decade with no folder uses the general pile only."""
    global _announcement_deck, _last_announcement_played
    folder = None
    if track is not None:
        try:
            from drivers import show_runner
            folder = _decade_announcement_folder(show_runner.track_decade(track))
        except Exception as e:
            print(f"[DECK ORCHESTRATOR] Decade announcement lookup failed: {e}")
    if folder and folder not in _decades_spent:
        paths = _announcement_files(folder)
        deck = [p for p in _decade_decks.get(folder, []) if p in paths]
        if not deck:
            deck = list(paths)
            random.shuffle(deck)
        choice = deck.pop()
        if deck:
            _decade_decks[folder] = deck
        else:
            _decade_decks.pop(folder, None)
            _decades_spent.add(folder)
            if not _announcement_deck:
                # Deal the general pile from here: its NEXT reshuffle (a full pass later) brings these back.
                _announcement_deck = (_announcement_files(config.ANNOUNCEMENTS_DIR)
                                      or [p for d in sorted(glob.glob(os.path.join(config.ANNOUNCEMENTS_DIR, "*")))
                                          if os.path.isdir(d) for p in _announcement_files(d)])
                random.shuffle(_announcement_deck)
            print(f"[DECK ORCHESTRATOR] All {len(paths)} {os.path.basename(folder)} announcements played -- "
                  f"general ones for that decade until the general pile comes round again.")
        _last_announcement_played = choice
        return choice

    paths = _announcement_files(config.ANNOUNCEMENTS_DIR)
    if not paths:
        # 2026-11-29: every clip lives in a decade folder (no general ones at the top) -- the "general
        # pile" is then all of them, so a decade that's used up (or has no folder) still gets clips.
        paths = [p for d in sorted(glob.glob(os.path.join(config.ANNOUNCEMENTS_DIR, "*")))
                 if os.path.isdir(d) for p in _announcement_files(d)]
    if not paths:
        return None

    # Drop any stale entries left over from files removed/renamed since the
    # deck was last built.
    _announcement_deck = [p for p in _announcement_deck if p in paths]

    if not _announcement_deck:
        _announcement_deck = list(paths)
        random.shuffle(_announcement_deck)
        # Avoid dealing the clip that just finished the previous cycle
        # right back out as the first card of the new one.
        if len(_announcement_deck) > 1 and _announcement_deck[-1] == _last_announcement_played:
            _announcement_deck[-1], _announcement_deck[0] = _announcement_deck[0], _announcement_deck[-1]
        _decades_spent.clear()          # a fresh general pile: the decade clips are back in play

    choice = _announcement_deck.pop()
    _last_announcement_played = choice
    return choice


def _load_cached(path):
    sound = _sound_cache.get(path)
    if sound is None:
        sound = dj_engine.load(path)
        _sound_cache[path] = sound
    return sound


def _warm_sound_cache():
    """Decodes every sweeper/announcement file once, in the background, so
    no transition ever has to decode one synchronously -- see module
    docstring."""
    def _load_all():
        _lower_current_thread_priority()
        paths = (glob.glob(os.path.join(config.SWEEPERS_DIR, "*.wav"))
                  + _announcement_files(config.ANNOUNCEMENTS_DIR)
                  + [p for d in glob.glob(os.path.join(config.ANNOUNCEMENTS_DIR, "*")) if os.path.isdir(d)
                     for p in _announcement_files(d)])           # decade folders too (2026-11-29)
        for path in paths:
            _load_cached(path)
        print(f"[DECK ORCHESTRATOR] Warmed {len(paths)} sweeper/announcement files into cache.")

    threading.Thread(target=_load_all, daemon=True).start()


def _start_preloading_next_track():
    """Kicks off decoding the next track in the background, if nothing is
    already preloaded or in flight. Safe/idempotent to call any time."""
    global _preloaded_track, _preload_in_flight
    if _preloaded_track is not None or _preload_in_flight:
        return
    track = _pick_next_track()
    if track is None:
        return
    _preload_in_flight = True

    def _load():
        global _preloaded_track, _preload_in_flight
        _lower_current_thread_priority()
        sound = load_out_of_process(track["path"], _decode_process)
        cued = _cued_track_paths[0]
        if cued is not None and cued != track["path"]:
            _preload_in_flight = False   # a cue landed meanwhile -- update() preloads that instead
            return
        _preloaded_track = {"track": track, "sound": sound}
        _preload_in_flight = False
        print(f"[DECK ORCHESTRATOR] Preloaded next track: '{track['title']}'")

    threading.Thread(target=_load, daemon=True).start()


_warm_sound_cache()
_start_preloading_next_track()


def preview_announcement():
    """On-demand "what does an announcement sound like" preview -- replaces
    audio_engine.py's old play_station_announcement() testing-mode call in
    drivers/auto_dj_engine.py::notify_manual_track_move(). Doesn't touch
    either deck. Returns True if something played.

    Also fires the announcement text banner (2026-08-10) -- previously only
    a real "announced" song transition set state.announcement_banner_from/
    until, so an operator testing via this preview button (or the real
    transition simply happening while nobody was looking at the matrix,
    since the banner only holds for ANNOUNCEMENT_BANNER_HOLD_SECONDS) had
    no reliable way to actually see the banner and confirm the saved text
    was showing up at all."""
    sweeper_path, announcement_path = _pick_sweeper(), _pick_announcement()
    if not sweeper_path or not announcement_path:
        print("[DECK ORCHESTRATOR] Preview requested but no sweeper/announcement files available.")
        return False
    announcement_sound = _load_cached(announcement_path)
    dj_engine.preview_announcement(_load_cached(sweeper_path), announcement_sound)
    state.announcement_banner_from = time.time()
    state.announcement_banner_until = state.announcement_banner_from + config.ANNOUNCEMENT_BANNER_HOLD_SECONDS
    return True


def _begin_reactive_move(inactive, track, announced, direction, label, sweeper_only=False, dovetail=False):
    """Loads `track` in the background and starts the transition once it's
    ready -- used for history navigation and as the no-preload fallback,
    neither of which have a pre-decoded Sound sitting around waiting."""
    global _pending
    _pending = {
        "phase": "loading",
        "target_deck": inactive,
        "track": track,
        "sound": None,
        "busy_until": None,
        "announced": announced,
        "sweeper_only": sweeper_only,
        "dovetail": dovetail,
    }

    def _load_in_background():
        _lower_current_thread_priority()
        sound = load_out_of_process(track["path"], _decode_process)
        if _pending is not None:  # a newer trigger could have superseded this one
            _pending["sound"] = sound
            _pending["phase"] = "ready"

    threading.Thread(target=_load_in_background, daemon=True).start()
    kind = "sweeper-only " if sweeper_only else ("announced " if announced else "")
    print(f"[DECK ORCHESTRATOR] {direction.upper()} -> {label} {kind}"
          f"'{track['title']}' onto Deck {inactive} in the background.")


def _begin_move(direction, announced, sweeper_only=False, dovetail=False, bypass=False):
    """`bypass` = drivers/show_engine.py starting a song itself (after the
    intro, a stab or a mid-show spin); every other move goes past the saved
    show first (drivers/show_runner.py::intercept_next) -- that is where a
    spin runs and where the playlist ends."""
    global _pending, _preloaded_track, _history_index
    if _pending is not None:
        print("[DECK ORCHESTRATOR] Move already in flight -- ignoring duplicate trigger.")
        return
    from drivers import show_runner
    if not bypass and direction == "next" and state.intermission_active and state.intermission_finishing \
            and not state.night_break:
        # 2026-12-16 (operator): the break's timer is up and its last song is moving on. End the break
        # FIRST, so the next round is set up before any song starts: a round that opens with a wheel
        # spin spins now (the old song fades under the wheel) instead of a new song starting with its
        # "Who is this?" and then being cut for the spin; any other round gets its first song from its
        # own decade instead of the break's next song.
        from drivers import win_sequence_engine
        win_sequence_engine._end_intermission("song finished")
        if state.show_spin_active or _pending is not None:
            return
    if not bypass:
        if state.show_spin_active:
            print("[DECK ORCHESTRATOR] Wheel spin running -- ignoring the move.")
            return
        if direction == "next":
            verdict = show_runner.intercept_next()
            if verdict == "stop":
                from drivers import show_engine
                print("[DECK ORCHESTRATOR] Saved show's last song is done -- ending the show.")
                show_engine.stop_show(natural=True)
                return
            if verdict:
                from drivers import show_engine
                show_engine.start_spin(verdict[1], verdict[2])
                return
    show_runner.note_move()
    if state.medley_active:
        # A normal next/back while a Dance Medley runs: the medley's deck is
        # about to be crossfaded away, so stop feeding it (medley_engine).
        from drivers import medley_engine
        medley_engine.notify_external_move()

    inactive = 2 if state.active_deck == 1 else 1

    if direction == "back":
        if _history_index <= 0:
            print("[DECK ORCHESTRATOR] BACK -> no earlier track in history.")
            return
        _history_index -= 1
        track = _history[_history_index]
        state.deck_change_count += 1
        notify_deck_change()
        _begin_reactive_move(inactive, track, announced, direction, "replaying", sweeper_only, dovetail)
        return

    # Cue (2026-08-12): resolved fresh right here, at the moment "next" is
    # actually committed to -- not when the cue was set, and not inside
    # _pick_next_track()/_start_preloading_next_track() -- so it's correct
    # no matter what got speculatively preloaded in the meantime (a preload
    # kicked off before the cue existed, mid-decode when the cue landed,
    # whatever). Wins over BOTH history-forward-replay and a matching/
    # mismatched preload: the operator explicitly picked this song, so it
    # always plays next, full stop. A stale cue (file deleted since) quietly
    # falls through to the normal pick below instead of erroring.
    cued_path = _cued_track_paths[0]
    _cued_track_paths[0] = _cued_track_paths[1]
    _cued_track_paths[1] = None
    if cued_path is not None:
        cued_track = next((t for t in music_library.all_tracks() if t["path"] == cued_path), None)
        if cued_track is not None:
            if _preloaded_track is not None and _preloaded_track["track"]["path"] == cued_path:
                # The lucky case -- whatever had already preloaded happens
                # to BE the cued track (e.g. cued right after a transition,
                # before the random preload picked anything else).
                preload, _preloaded_track = _preloaded_track, None
                track, sound = preload["track"], preload["sound"]
                _history.append(track)
                _history_index = len(_history) - 1
                state.deck_change_count += 1
                notify_deck_change()
                _pending = {
                    "phase": "ready", "target_deck": inactive, "track": track,
                    "sound": sound, "busy_until": None, "announced": announced,
                    "sweeper_only": sweeper_only, "dovetail": dovetail,
                }
                print(f"[DECK ORCHESTRATOR] NEXT -> cued '{track['title']}' (already preloaded).")
                return
            # Preload (if any) is for a different track -- discard it (it's
            # simply not going to be used this transition) and fall back to
            # the same reactive background-load path a rapid double-press
            # already uses, just for the cued track specifically instead of
            # a random pick.
            _preloaded_track = None
            _history.append(cued_track)
            _history_index = len(_history) - 1
            state.deck_change_count += 1
            notify_deck_change()
            _begin_reactive_move(inactive, cued_track, announced, direction, "cued", sweeper_only, dovetail)
            return
        print(f"[DECK ORCHESTRATOR] Cued track no longer in the library -- "
              f"falling back to a normal pick.")

    # "next": step forward through any history first (so back-then-next
    # returns you to where you were) before picking something new.
    if _history_index < len(_history) - 1:
        _history_index += 1
        track = _history[_history_index]
        state.deck_change_count += 1
        notify_deck_change()
        _begin_reactive_move(inactive, track, announced, direction, "replaying", sweeper_only, dovetail)
        return

    if _preloaded_track is not None:
        preload, _preloaded_track = _preloaded_track, None
        track, sound = preload["track"], preload["sound"]
        _history.append(track)
        _history_index = len(_history) - 1

        state.deck_change_count += 1
        notify_deck_change()

        _pending = {
            "phase": "ready",
            "target_deck": inactive,
            "track": track,
            "sound": sound,
            "busy_until": None,
            "announced": announced,
            "sweeper_only": sweeper_only,
            "dovetail": dovetail,
        }
        print(f"[DECK ORCHESTRATOR] {direction.upper()} -> using preloaded '{track['title']}' "
              f"onto Deck {inactive} (already decoded, no load-time hitch).")
        # Next-track preload is kicked off from update()'s "ready" phase below,
        # not here -- see module docstring re: SDL_mixer channel-call contention.
        return

    # Fallback: nothing preloaded yet (e.g. two manual presses faster than
    # preload can keep up). Same reactive background-load path as before --
    # rare in practice since a preload starts the instant the previous one
    # is consumed, but this keeps a move from just being dropped.
    track = _pick_next_track()
    if track is None:
        print("[DECK ORCHESTRATOR] No tracks in the music library. Nothing to play.")
        return
    _history.append(track)
    _history_index = len(_history) - 1

    state.deck_change_count += 1
    notify_deck_change()
    _begin_reactive_move(inactive, track, announced, direction, "no preload ready, loading", sweeper_only, dovetail)


def trigger_track_move(direction):
    """Manual gamepad/web "next"/"back" (and Auto-DJ with announcements
    off). Since 2026-10-07 the remote's two checkboxes are independent:
    ANNOUNCEMENTS = the spoken VO, SFX = the sweeper. Both on -> sweeper +
    VO; VO only -> the VO with no whoosh; SFX only -> sweeper over the
    crossfade; neither -> plain crossfade. update() re-checks state.sweepers_enabled
    when the move actually fires."""
    from drivers import round_engine
    if _show_over():
        # The show is over (2026-11-24): the outro / after-show dark background music. Every light
        # is out, so no VO, sweeper, GET READY banner or marquee/board/DMX wipe -- they used to play
        # in the dark at each song change.
        _begin_seamless_move(direction, bypass=True)
        return
    from drivers import simon_round
    if simon_round.live():
        # Tipsy Simon round (2026-12-12): a song ending mid-game crossfades quietly -- no wipe /
        # GET READY / VO over the Simon board.
        _begin_seamless_move(direction)
        return
    if round_engine.price_round_live():
        # "Wait, how much?" round (2026-11-22): the host skipping a song mid-round gets the same
        # seamless crossfade as a song ending -- no GET READY / VO / sweeper, no board, marquee or
        # light transition over the price questions.
        _begin_seamless_move(direction)
        return
    announced = state.auto_announce_enabled
    _begin_move(direction, announced=announced, sweeper_only=not announced)


def trigger_announced_track_move():
    """Sweeper + VO + duck/swell choreographed transition -- Auto-DJ's
    overlapping station-announcement handoff (drivers/auto_dj_engine.py)."""
    if _show_over():
        _begin_seamless_move("next", bypass=True)
        return
    from drivers import simon_round
    if simon_round.live():
        _begin_seamless_move("next")      # Tipsy Simon round: see trigger_track_move
        return
    _begin_move("next", announced=True)


def trigger_dovetail_move():
    """drivers/show_engine.py: the show's next song starts under the tail of a
    stab (or straight after the intro) -- no sweeper, no VO, a short fade-in.
    Bypasses the saved-show intercept (the show engine already decided)."""
    _begin_move("next", announced=False, sweeper_only=False, dovetail=True, bypass=True)


def trigger_quiet_move():
    """Next song in the show's playlist with a plain crossfade: no sweeper, no VO ("Wait, how
    much?" round, drivers/auto_dj_engine.py). Goes past the saved show (its end still ends the show;
    show_runner skips wheel spins during that round). Seamless: no board wipe / GET READY banner /
    marquee or DMX song-change transition either (2026-11-22)."""
    _begin_seamless_move("next")


def _begin_seamless_move(direction, bypass=False):
    had = _pending is not None
    _begin_move(direction, announced=False, sweeper_only=False, bypass=bypass)
    if not had and _pending is not None:
        _pending["seamless"] = True


def trigger_plain_move(fade=None):
    """Plain crossfade with no sweeper/VO (after-show background music) -- and no song-change light
    transition either: the lights are out. `fade`: seconds for the crossfade instead of
    CROSSFADE_SECONDS (2026-11-29: Cliffhanger's START SONG comes in at once)."""
    had = _pending is not None
    _begin_seamless_move("next", bypass=True)
    if fade is not None and not had and _pending is not None:
        _pending["fade"] = float(fade)


def _show_over():
    """The show has ended: its outro, or the dark easy-listening music after it (until an encore or
    the panel menu)."""
    return bool(state.show_background) or state.show_phase == "outro"


def update(now):
    """Per-frame pump -- called once per frame from
    inputs/gamepad.py::process_events(), same as under the old MIDI version."""
    global _pending
    if _pending is None:
        _start_preloading_next_track()   # no-op if one is ready or in flight
        return

    if _pending["phase"] == "loading":
        return  # background decode thread still working

    if _pending["phase"] == "ready":
        target_deck = _pending["target_deck"]
        outgoing_deck = state.active_deck
        track = _pending["track"]
        outgoing_name, incoming_name = _DECK_NAMES[outgoing_deck], _DECK_NAMES[target_deck]

        dj_engine.play_deck(incoming_name, _pending["sound"], volume=0.0)
        start_offset = _start_offsets.pop(track["path"], 0.0)
        if start_offset and not dj_engine.seek_deck(incoming_name, start_offset):
            start_offset = 0.0

        fade_duration = CROSSFADE_SECONDS
        played_announcement = False
        played_sweeper_only = False
        played_sweeper_path = None  # picks the light transition's style
        # Reset every transition (2026-08-11) -- only set to a real future
        # timestamp in the announced/sweeper-only branches below. A plain
        # crossfade has no announcement to wait for, so the mystery teaser
        # should arm immediately for it, same as always.
        state.mystery_defer_until = 0.0
        if _pending.get("fade") is not None:
            # Never under 0.3 s: play_deck()/seek_deck() start the channel with the mixer's own 0.1 s
            # fade-in, which resets the channel to its play-time volume (0) when it ends -- a crossfade
            # that finishes first is overridden and the song stays silent (Cliffhanger, 2026-11-29).
            fade_duration = max(0.3, _pending["fade"])
            dj_engine.crossfade_decks(outgoing_name, incoming_name, fade_duration)
        elif _pending.get("dovetail"):
            fade_duration = config.SHOW_SONG_DOVETAIL_FADE_SECONDS
            dj_engine.crossfade_decks(outgoing_name, incoming_name, fade_duration)
        elif _pending.get("sweeper_only") and not state.sweepers_enabled:
            dj_engine.crossfade_decks(outgoing_name, incoming_name, CROSSFADE_SECONDS)
        elif _pending.get("sweeper_only"):
            # Trivia Night show flow's first-song handoff (2026-08-14):
            # sweeper "whoosh" plays, but deliberately no spoken
            # announcement -- see trigger_sweeper_only_track_move(). Timed
            # off the sweeper's own length rather than an announcement's,
            # since there isn't one here.
            sweeper_path = _pick_sweeper()
            if sweeper_path:
                sweeper_sound = _load_cached(sweeper_path)
                fade_duration = max(CROSSFADE_SECONDS, sweeper_sound.get_length())
                dj_engine.play_sweeper_only(
                    sweeper_sound, outgoing_deck=outgoing_name, incoming_deck=incoming_name,
                    crossfade_seconds=fade_duration,
                )
                played_sweeper_only = True
                played_sweeper_path = sweeper_path
                state.mystery_defer_until = now + fade_duration
            else:
                print("[DECK ORCHESTRATOR] Sweeper-only move requested but no sweeper files "
                      "available -- falling back to a plain crossfade.")
                dj_engine.crossfade_decks(outgoing_name, incoming_name, CROSSFADE_SECONDS)
        elif _pending["announced"]:
            # _load_cached() below is guaranteed to hit cache -- _warm_sound_cache()
            # decoded every sweeper/announcement file at import time -- so this
            # never blocks, unlike before (2026-08-07 fix, see module docstring).
            sweeper_path, announcement_path = _pick_sweeper(), _pick_announcement(track)
            if not state.sweepers_enabled:
                sweeper_path = None  # SWEEPERS checkbox off: the VO without the whoosh
            if announcement_path and (sweeper_path or not state.sweepers_enabled):
                sweeper_sound = _load_cached(sweeper_path) if sweeper_path else None
                announcement_sound = _load_cached(announcement_path)
                dj_engine.play_sweeper_and_announcement(
                    sweeper_sound, announcement_sound,
                    outgoing_deck=outgoing_name, incoming_deck=incoming_name,
                )
                fade_duration = ((SWEEPER_OVERLAP_SECONDS if sweeper_sound else 0.0)
                                 + announcement_sound.get_length())
                played_announcement = True
                played_sweeper_path = sweeper_path
                # Per-file caption table (drivers/announcement_engine.py,
                # 2026-08-10 redesign): the banner shows whichever caption
                # is on file for THIS specific announcement clip, not one
                # global value -- record which file just played so the
                # banner render and the admin "Last Announcement Text"
                # field both know which row to read/write.
                state.last_announcement_filename = os.path.basename(announcement_path)
                # Mystery-teaser defer point (2026-08-11, re-attempt after
                # reverting a broader version of this same idea): exactly
                # when the announcement VO itself is expected to finish
                # (sweeper overlap + VO length -- the same fade_duration
                # value, not the longer full crossfade/swell-to-100%
                # completion that overshot last time). drivers/
                # mystery_band_engine.py waits for this specific point
                # before arming the "Who is this?" teaser / starting the
                # client answer clock.
                state.mystery_defer_until = now + fade_duration
            else:
                print("[DECK ORCHESTRATOR] Announced move requested but no sweeper/announcement "
                      "files available -- falling back to a plain crossfade.")
                dj_engine.crossfade_decks(outgoing_name, incoming_name, CROSSFADE_SECONDS)
        else:
            dj_engine.crossfade_decks(outgoing_name, incoming_name, CROSSFADE_SECONDS)

        # The DMX blackout stage holds for the whole VO/sweeper on an
        # announced or sweeper-only move (fade_duration set in whichever
        # branch above ran, same value the mystery-teaser defer point
        # uses), so the twinkles fade up as it ends rather than over the
        # top of it. A plain crossfade passes None and gets the standard
        # short blackout.
        seamless = bool(_pending.get("seamless"))
        if not seamless:
            lighting_engine.trigger_song_transition(
                fade_duration if (played_announcement or played_sweeper_only) else None
            )

        # Lazy import: graphics.matrix_canvas imports get_now_playing from
        # this module at its own module scope, so importing it back at THIS
        # module's top level would be circular.
        from graphics import matrix_canvas
        wipe_hold = fade_duration + 2.0
        if not seamless:
            matrix_canvas.trigger_board_wipe(wipe_hold)

        # Announcement tag-phrase banner (top 2 panels): fills the dark
        # board-wipe space immediately, starting the instant the transition
        # begins (2026-08-10 fix -- previously waited until AFTER the wipe
        # finished, so it never actually appeared "in" the dark space the
        # operator wanted it filling), only when a real announcement VO
        # actually played this transition (not a plain crossfade). Held for
        # at least the wipe's own duration so it doesn't vanish before the
        # screen even comes back.
        if state.intermission_active or seamless:
            # Intermission (2026-10-15): the MC is switching songs between
            # games -- no "GET READY"/announcement caption on the panels.
            # Clear any banner window already open so none lingers.
            state.announcement_banner_text_override = ""
            state.announcement_banner_from = 0.0
            state.announcement_banner_until = 0.0
            state.reveal_sweeper_at = 0.0
        elif played_announcement:
            state.announcement_banner_text_override = ""  # clear any stale sweeper-only override
            state.announcement_banner_from = now
            state.announcement_banner_until = now + max(config.ANNOUNCEMENT_BANNER_HOLD_SECONDS, wipe_hold)
            state.reveal_sweeper_at = now + wipe_hold   # the banner clears here: magic sweeper (show_engine)

        state.blank_lower_marquees = True  # default for every new song; a saved exception is re-applied once it is identified
        if not seamless:
            state.marquee_transition_start = time.time()  # marquee wipe on every song change
            state.marquee_reveal_at = state.marquee_transition_start + wipe_hold  # in step with the matrix reveal
        state.transition_style = _transition_style_for(played_sweeper_path)
        state.transition_count += 1
        from drivers import light_prefs_engine
        light_prefs_engine.reset_marquee_dials()  # same rule for brightness/speed/depth/off
        deck_track = (track["title"], track["artist"])
        if target_deck == 1:
            state.deck1_track, state.deck1_confident, state.deck1_track_source = deck_track, True, "native"
        else:
            state.deck2_track, state.deck2_confident, state.deck2_track_source = deck_track, True, "native"

        state.active_deck = target_deck
        state.now_playing_duration = track["duration"]
        state.now_playing_path = track["path"]
        state.now_playing_started_at = time.time() - start_offset  # play_deck() above started it at 0s
        state.now_playing_start_offset = start_offset    # (or seek_deck() moved it on to start_offset)
        if start_offset:
            print(f"[DECKS] {track['title']!r} starts {start_offset:.1f}s in.")
        try:
            from drivers import track_record
            track_record.touch_played(track["path"])
        except Exception:
            pass
        # DMX pace follows the track's own stored tempo (ID3 BPM tag) when it
        # has one. Otherwise it resets to config.TEMPO_DEFAULT_BPM (120)
        # rather than carrying the previous song's tempo forward
        # (changed 2026-08-11) -- inheriting an unrelated track's BPM looked
        # like a bug on the floor, and 120 is a neutral starting point.
        #
        # This is only the floor, not the last word: a saved per-track tempo
        # lands a frame later via light_prefs_engine.apply_prefs_for(), and
        # an online BPM lookup can still overwrite it asynchronously
        # (drivers/factoid_engine.py) as long as the operator hasn't tapped
        # a tempo in the meantime -- which is what tempo_operator_set, reset
        # here for the incoming track, tracks.
        state.tempo_operator_set = False
        if track.get("bpm"):
            state.dj_tempo_period = 60.0 / track["bpm"]
        else:
            state.dj_tempo_period = config.TEMPO_DEFAULT_PERIOD_SECONDS
        # Deliberately NOT setting state.factoid_track_key here (removed
        # 2026-08-09) -- drivers/factoid_engine.py::ensure_prefetch() is the
        # sole owner of that field and derives it itself from state.deckN_track
        # (already set above) one frame later. Setting it here too raced with
        # that: ensure_prefetch's "if key != state.factoid_track_key: reset
        # state.track_question_queue to this track's own cached questions"
        # check would see the key as already matching (since this line beat
        # it to the write) and skip the reset -- so the quiz kept serving
        # whatever was left in the queue from the PREVIOUS track instead of
        # the new one. That's why questions looked unrelated to the song
        # actually playing. ensure_prefetch runs one frame after this either
        # way (~25ms at 40fps) -- not setting it here costs nothing.

        _pending["busy_until"] = now + fade_duration
        _pending["phase"] = "fading"
        print(f"[DECK ORCHESTRATOR] Transitioning to Deck {target_deck}: '{track['title']}'")
        return

    if _pending["phase"] == "fading" and now >= _pending["busy_until"]:
        print(f"[DECK ORCHESTRATOR] Transition complete -- Active Deck: {state.active_deck}")
        _pending = None
        if _next_after_move["why"]:
            why, _next_after_move["why"] = _next_after_move["why"], ""
            from drivers import show_runner
            if show_runner.spin_owed() and not state.show_spin_active:
                print(f"[DECK ORCHESTRATOR] Move landed -- now the {why}.")
                trigger_track_move("next")
                return
        # Deliberately only now, not right when the transition fires (moved
        # here 2026-08-07): a background pygame.mixer.Sound() decode of a
        # full track is real, sustained CPU/C-call work (~0.6s+ measured on
        # an 8-minute track) -- even on its own thread, starting it anywhere
        # near the transition's own fades risked stealing enough scheduling
        # time from the ramp-scheduler thread to audibly stall a fade in
        # progress. Waiting until the fade is fully done removes that
        # overlap entirely, at the cost of a slightly smaller preload
        # runway (still several seconds before the next likely trigger).
        _start_preloading_next_track()


def has_pending_move():
    return _pending is not None


# 2026-12-15: a round's opening wheel spin asked for while a song change is already crossfading (the
# break ended exactly as the auto DJ moved on) used to be dropped as a "duplicate trigger" -- the
# round then played a whole song with no questions. Now it waits for that move to land, then runs.
_next_after_move = {"why": ""}


def next_after_move(why):
    _next_after_move["why"] = why


def cancel_pending_move():
    """BACK TO SHOW MENU / STOP GAME (2026-11-26): drop any song change in flight -- nothing may
    start on the decks after the show is stopped."""
    global _pending
    _pending = None
    _next_after_move["why"] = ""


def get_now_playing():
    """(title, artist) for the deck currently up on the crossfader -- drop-in
    replacement for the old drivers.rekordbox_driver.get_rekordbox_track()."""
    return state.deck1_track if state.active_deck == 1 else state.deck2_track
