"""Famous acts offered as wrong answers to "Who is this?" for a song of a decade they cannot belong to
(2026-12-01): Beethoven for a 70s song, Olivia Rodrigo for an 80s one. See config.MYSTERY_ERA_DECOY_CHANCE.

Each act is (name, first year recording, last year possible): for someone who has died, the year of death;
None = still around. Nobody is offered within YOUNG_GAP_YEARS before their start, so a newcomer is
unmistakably too young. Names must fit the 24-character LED panels."""
import random
import re
from collections import deque

YOUNG_GAP_YEARS = 15

ACTS = [
    # gone before the rock era, or early in it
    ("Beethoven", 1780, 1827), ("Mozart", 1762, 1791), ("Johann Strauss", 1844, 1899),
    ("Scott Joplin", 1895, 1917), ("Enrico Caruso", 1902, 1921), ("Bessie Smith", 1923, 1937),
    ("Robert Johnson", 1936, 1938), ("Al Jolson", 1911, 1950), ("Glenn Miller", 1935, 1944),
    ("Hank Williams", 1946, 1953), ("Carmen Miranda", 1929, 1955), ("Buddy Holly", 1956, 1959),
    ("Billie Holiday", 1933, 1959), ("Patsy Cline", 1955, 1963), ("Nat King Cole", 1936, 1965),
    # gone by the 70s - 90s
    ("Judy Garland", 1929, 1969), ("Louis Armstrong", 1922, 1971), ("Jimi Hendrix", 1963, 1970),
    ("Janis Joplin", 1963, 1970), ("Jim Croce", 1966, 1973), ("Bing Crosby", 1926, 1977),
    ("Elvis Presley", 1954, 1977), ("Bob Marley", 1962, 1981), ("Karen Carpenter", 1966, 1983),
    ("Liberace", 1940, 1987), ("Ethel Merman", 1930, 1984),
    # gone by the 2000s on
    ("Selena", 1984, 1995), ("Frank Sinatra", 1939, 1998), ("Dean Martin", 1946, 1995),
    ("Johnny Cash", 1954, 2003), ("James Brown", 1956, 2006), ("Barry White", 1966, 2003),
    ("Luciano Pavarotti", 1961, 2007),
    # not recording yet
    ("Britney Spears", 1998, None), ("Beyonce", 1997, None), ("Eminem", 1996, None),
    ("Justin Timberlake", 1997, None), ("Rihanna", 2005, None), ("Lady Gaga", 2007, None),
    ("Taylor Swift", 2006, None), ("Katy Perry", 2007, None), ("Adele", 2007, None),
    ("Justin Bieber", 2009, None), ("Bruno Mars", 2009, None), ("Drake", 2008, None),
    ("One Direction", 2010, None), ("Ed Sheeran", 2010, None), ("Ariana Grande", 2011, None),
    ("BTS", 2013, None), ("Dua Lipa", 2015, None), ("Billie Eilish", 2015, None),
    ("Post Malone", 2015, None), ("Harry Styles", 2017, None), ("Lizzo", 2013, None),
    ("Bad Bunny", 2016, None), ("Lil Nas X", 2018, None), ("Olivia Rodrigo", 2020, None),
    ("Sabrina Carpenter", 2014, None), ("Chappell Roan", 2017, None), ("Hannah Montana", 2006, None),
    ("The Spice Girls", 1994, None), ("MC Hammer", 1986, None), ("Milli Vanilli", 1988, None),
]

_recent = deque(maxlen=12)   # not the same joke twice in a row
_SMALL = {"the", "and", "feat", "featuring", "with", "band"}


def _words(text):
    return {w for w in re.findall(r"[a-z0-9]+", str(text).lower()) if len(w) > 2 and w not in _SMALL}


def eligible(decade, correct_artist=""):
    """Acts who cannot be on a song of `decade` (1970, ...) -- never one sharing a word with the right
    answer ("Elvis vs JXL", "Dean Martin & Martina McBride")."""
    out = []
    correct = _words(correct_artist)
    for name, start, end in ACTS:
        early = end is not None and end < decade
        late = start >= decade + 9 + YOUNG_GAP_YEARS
        if (early or late) and not (_words(name) & correct):
            out.append(name)
    return out


def pick(decade, count, correct_artist=""):
    """Up to `count` of them, a dead one and a too-young one when two are wanted and both exist."""
    pool = eligible(decade, correct_artist)
    fresh = [n for n in pool if n not in _recent] or pool
    random.shuffle(fresh)
    gone = {n for n, _s, e in ACTS if e is not None and e < decade}
    out = []
    for name in fresh:
        if len(out) >= count:
            break
        if out and (out[0] in gone) == (name in gone) and any((n in gone) != (out[0] in gone) for n in fresh):
            continue
        out.append(name)
    _recent.extend(out)
    return out
