"""Question sync by hand (drivers/question_sync.py; master copy at
https://triviacade.com/play/questions/). Run from the app folder.

    python tools/question_sync.py status         what this machine last agreed with the master copy
    python tools/question_sync.py allow-deletes  let held-back deletes through on the next sync (app may be running)
    python tools/question_sync.py sync           one sync now            -- with the app STOPPED
    python tools/question_sync.py take           replace this machine's questions with the master copy
                                                  (old file kept as track_cache.json.before-take-*) -- app STOPPED

"take" is how the PC gets the current questions without running the app.
"""
import json
import os
import sys

sys.path.insert(0, os.getcwd())
import config  # noqa: E402

config.FACTOID_AI_ENABLED = False      # no background question-writing from a tool
from drivers import question_sync  # noqa: E402


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "status":
        st = question_sync._load_state()
        if not st:
            print("Not joined yet (no question_sync_state.json): the next sync is this machine's first.")
        else:
            print(f"Machine {question_sync.machine_name()}: last agreed revision {st['rev']}, {len(st['base'])} questions.")
        print("Deletes allowed on the next sync." if os.path.exists(question_sync.ALLOW_DELETES_FILE) else "")
    elif cmd == "allow-deletes":
        open(question_sync.ALLOW_DELETES_FILE, "w").close()
        print("OK: the next sync sends the held-back deletes (once).")
    elif cmd in ("sync", "take"):
        print(json.dumps(question_sync.sync_once(take=(cmd == "take")), indent=1))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
