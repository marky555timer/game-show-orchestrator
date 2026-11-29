"""Copy the Show Designer, preview and Questions pages into the triviacade-site repo.

The Pi serves web/static/designer.html, show_sim.html and questions.html itself;
triviacade.com/play/designer/ serves copies of the first two (app.html,
sim.html) and triviacade.com/play/questions/ the third (app.html, the question
master copy, 2026-11-28), all behind the same login. This copies them into a
local clone of the site repo; commit and push there (Hostinger deploys a push
within seconds).

    python tools/publish_web_designer.py <path to triviacade-site clone>
"""
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FILES = {"designer.html": ("designer", "app.html"), "show_sim.html": ("designer", "sim.html"),
         "questions.html": ("questions", "app.html")}


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    play = os.path.join(sys.argv[1], "play")
    for folder in {f for f, _ in FILES.values()}:
        if not os.path.isfile(os.path.join(play, folder, "api.php")):
            sys.exit(f"{os.path.join(play, folder)} doesn't look like the site repo's play/{folder} folder.")
    for src, (folder, name) in FILES.items():
        shutil.copyfile(os.path.join(ROOT, "web", "static", src), os.path.join(play, folder, name))
        print(f"web/static/{src} -> play/{folder}/{name}")


if __name__ == "__main__":
    main()
