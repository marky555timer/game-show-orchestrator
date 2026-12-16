"""Fetch Wikipedia source text (song + artist articles) for every song with questions.

Free (Wikipedia API), cached in tools/question_fixes/wiki_cache/<slug>.json so the
audit can feed the AI focused source text instead of paid web searches.

    python tools/question_fixes/wiki_context.py [--limit N]
"""
import json, os, re, sys, time, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
CACHE = os.path.join(HERE, "wiki_cache")
API = "https://en.wikipedia.org/w/api.php"
UA = {"User-Agent": "music-trivia-fact-check/1.0 (personal, non-commercial script)"}
MAX_SONG, MAX_ARTIST = 30000, 14000   # chars kept per article


def http(url):
    for i in range(8):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
                return r.geturl(), r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return url, ""
            time.sleep(int(e.headers.get("retry-after") or 10) + 1 if e.code == 429 else 3)
        except Exception:
            time.sleep(3 * (i + 1))
    raise RuntimeError("wikipedia unreachable: " + url[:120])


def raw(title, depth=0):
    """(real title, wikitext) following redirects; ('', '') if missing."""
    _, wt = http("https://en.wikipedia.org/wiki/" + urllib.parse.quote(title.replace(" ", "_")) + "?action=raw")
    m = re.match(r"\s*#redirect\s*\[\[([^\]|#]+)", wt, re.I)
    if m and depth < 3:
        return raw(m.group(1), depth + 1)
    return (title, wt) if wt else ("", "")


def go(q):
    try:
        return _go(q)
    except RuntimeError:
        return None, []


def _go(q):
    """Wikipedia's go-box: an article title for an exact (case-insensitive) match,
    else a list of full-text search result titles."""
    url, html = http("https://en.wikipedia.org/w/index.php?" + urllib.parse.urlencode(
        dict(search=q, title="Special:Search", go="Go", ns0=1)))
    if "/wiki/" in url and "Special:Search" not in url:
        return urllib.parse.unquote(url.split("/wiki/", 1)[1]).replace("_", " "), []
    hits = re.findall(r'class="mw-search-result-heading"><a href="/wiki/([^"]+)"', html)
    return None, [urllib.parse.unquote(h).replace("_", " ") for h in hits[:6]]


def clean_title(t):
    t = t.split(" - ")[0].replace("...", "").strip()
    t = re.sub(r"\s*[\(\[][^)\]]*(remaster|edit|version|mix|live|mono|stereo|lyrics|official|audio|video|hd|128k|feat|ft\.)[^)\]]*[\)\]]", "", t, flags=re.I)
    return t.strip(" -")


def clean_artist(a):
    return re.split(r",| feat\.| ft\.| featuring | & | x ", a, flags=re.I)[0].replace("...", "").strip() or a


def norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def mentions(wt, a):
    return norm(a)[:8] in norm(wt[:8000])


def is_dab(wt):
    return bool(re.search(r"\{\{\s*(disambiguation|dab|hndis|song disambiguation)", wt, re.I)) or "may refer to" in wt[:1500]


def find_song(title, artist):
    t, a = clean_title(title), clean_artist(artist)
    nt = norm(t)
    if len(nt) < 2:
        return None, ""
    tried = set()
    def ok(cand):
        if not cand or cand in tried:
            return None
        tried.add(cand)
        c = norm(re.sub(r"\(.*?\)", "", cand))
        if not (c == nt or ((c.startswith(nt) or nt.startswith(c)) and abs(len(c) - len(nt)) < 6 and min(len(c), len(nt)) >= 4)):
            return None
        real, wt = raw(cand)
        if wt and not is_dab(wt) and mentions(wt, a):
            return real, wt
        return None
    for q in (f"{t} ({a} song)", f"{t} (song)", t):
        hit, _ = go(q)
        r = ok(hit)
        if r:
            return r
    _, hits = go(f"{t} {a} song")
    for h in hits:
        r = ok(h)
        if r:
            return r
    return None, ""


MUSIC = re.compile(r"infobox musical artist|singer|band|rapper|musician|DJ|duo|group|composer", re.I)


def find_artist(artist):
    a = clean_artist(artist)
    if len(norm(a)) < 2:
        return None, ""
    for q in (a, f"{a} (band)", f"{a} (singer)", f"{a} (musician)", f"{a} (rapper)", f"{a} (group)", f"{a} (DJ)"):
        hit, _ = go(q)
        if not hit:
            continue
        real, wt = raw(hit)
        if wt and not is_dab(wt) and MUSIC.search(wt[:5000]) and norm(re.sub(r"\(.*?\)", "", real)).endswith(norm(a)[-6:]):
            return real, wt
    return None, ""


def strip(wt, cap):
    wt = re.sub(r"<ref[^>/]*/>", "", wt)
    wt = re.sub(r"<ref[^>]*>.*?</ref>", "", wt, flags=re.S)
    wt = re.sub(r"<!--.*?-->", "", wt, flags=re.S)
    wt = re.sub(r"\{\{(?:cite|Cite|sfn|efn|Webarchive|Use |Short description|Authority control|Portal)[^{}]*\}\}", "", wt)
    wt = re.sub(r"\[\[(?:File|Image|Category):[^\]]*\]\]", "", wt)
    wt = re.sub(r"\n==\s*(References|External links|Notes|Further reading|See also|Bibliography|Sources)\s*==.*?(?=\n==[^=]|\Z)", "\n", wt, flags=re.S)
    wt = re.sub(r"\n{3,}", "\n\n", wt)
    return wt[:cap]


def slug(key):
    return re.sub(r"[^a-z0-9]+", "_", key.lower())[:120]


def fetch(key):
    path = os.path.join(CACHE, slug(key) + ".json")
    if os.path.exists(path):
        return json.load(open(path, encoding="utf-8"))
    artist, _, title = key.partition(" - ")
    try:
        st, sw = find_song(title, artist)
        at, aw = find_artist(artist)
    except Exception as e:
        print("SKIP (retry later)", key, e, flush=True)
        return {"key": key, "song": "", "artist": ""}
    rec = {"key": key, "song_title": st, "song": strip(sw, MAX_SONG) if sw else "",
           "artist_title": at, "artist": strip(aw, MAX_ARTIST) if aw else ""}
    json.dump(rec, open(path, "w", encoding="utf-8"), ensure_ascii=False)
    return rec


if __name__ == "__main__":
    os.makedirs(CACHE, exist_ok=True)
    sys.path.insert(0, HERE)
    from web_audit import load_cache, songs_with_questions
    keys = [k for k, _ in songs_with_questions(load_cache())]
    if "--limit" in sys.argv:
        keys = keys[:int(sys.argv[sys.argv.index("--limit") + 1])]
    n = {"song": 0, "artist": 0, "chars": 0}
    with ThreadPoolExecutor(4) as ex:
        for i, r in enumerate(ex.map(fetch, keys), 1):
            n["song"] += bool(r["song"]); n["artist"] += bool(r["artist"])
            n["chars"] += len(r["song"]) + len(r["artist"])
            if i % 50 == 0 or i == len(keys):
                print(f"{i}/{len(keys)} song articles {n['song']}, artist {n['artist']}, avg chars {n['chars']//i}", flush=True)
