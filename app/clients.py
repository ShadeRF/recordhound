"""Talking to Plex, Last.fm, MusicBrainz, ListenBrainz, Wikipedia, Spotify, Deezer and Lidarr."""
import base64
import functools
import hashlib
import html
import io
import json
import logging
import re
import secrets
import threading
import time
import unicodedata
import urllib.parse
import zipfile

import requests
from requests.adapters import HTTPAdapter

from . import __version__
from .security import KeySession

log = logging.getLogger("recordhound")
UA = {"User-Agent": f"Recordhound/{__version__} (self-hosted music recommendations; https://github.com/ShadeRF/recordhound)"}


class APIError(Exception):
    pass


# letters that don't break down into a plain letter plus an accent, so they'd otherwise vanish ("MØ" → "m")
_PLAIN = str.maketrans({"ø": "o", "Ø": "O", "ł": "l", "Ł": "L", "đ": "d", "Đ": "D", "ð": "d", "Ð": "D", "ß": "ss", "ẞ": "SS",
                        "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE", "þ": "th", "Þ": "TH", "ı": "i", "ħ": "h", "Ħ": "H"})


# Greek capitals used as styled Latin letters: "CHVRCHΞS" is Chvrches. Only applied to names that are otherwise plain Latin,
# so a Greek artist's name is never half-converted.
_LOOKALIKE = str.maketrans({"Ξ": "E", "Σ": "E", "Λ": "A", "Δ": "A"})


def _restyle(name):
    if any(c in name for c in "ΞΣΛΔ") and any(c.isascii() and c.isalpha() for c in name):
        rest = [c for c in name if ord(c) > 127 and c not in "ΞΣΛΔ"]
        if not any(unicodedata.category(c).startswith("L") and not unicodedata.name(c, "").startswith("LATIN") for c in rest):
            return name.translate(_LOOKALIKE)
    return name


@functools.lru_cache(maxsize=50_000)   # called tens of thousands of times per sync, mostly with names it has seen before
def artist_key(name):
    """One key per artist however it's spelled: 'The Beatles', 'Beatles', 'beatles' → 'beatles'."""
    s = unicodedata.normalize("NFKD", _restyle(name or "").translate(_PLAIN)).encode("ascii", "ignore").decode().lower().strip()
    s = s.replace("&", " and ").replace("+", " and ")
    s = re.sub(r"^the\s+", "", s)
    s = re.sub(r",\s*the$", "", s)
    s = re.sub(r"[^a-z0-9]+", "", s)
    return s or (name or "").strip().lower()


def album_key(title):
    s = unicodedata.normalize("NFKD", (title or "").translate(_PLAIN)).encode("ascii", "ignore").decode().lower()
    # drop "(Deluxe Edition)", "[2011 Remaster]" and the like; each match stays inside one pair of brackets
    cut = re.sub(r"[\(\[][^\)\]]*(deluxe|remaster|edition|expanded|anniversary|bonus|version|mono|stereo)[^\)\]]*[\)\]]", "", s)
    return re.sub(r"[^a-z0-9]+", "", cut) or re.sub(r"[^a-z0-9]+", "", s)


# Release titles that aren't a studio album: "Synthetic (Remixes)", "The Midnight Remixed", "Heroes (& Instrumentals)",
# "Siberia (Acoustic)", "Live at Wembley". "Live Through This" stays an album: live needs brackets, a dash, or at/in/from.
# Compilations and rarities too: "Greatest Hits", "The Best of", "B-Sides & Rarities", "Anthology", "The Singles".
_SPECIAL_RELEASE = re.compile(r"\b(remix(es|ed)?|rmx|instrumentals?|acoustic|karaoke|demos?|a ?cappella|unplugged|reimagined"
                              r"|rarities|rare tracks|b[- ]?sides|best of|greatest hits|anthology|essentials?|collection|singles)\b"
                              r"|[(\[\-–:]\s*live\b|\blive (at|in|from)\b|[(\[\-–:].*\bmix(es)?\b", re.I)   # "…: The Detroit Mix"


def _words(title):
    s = unicodedata.normalize("NFKD", (title or "").translate(_PLAIN)).encode("ascii", "ignore").decode().lower()
    return " ".join(re.findall(r"[a-z0-9]+", s))


def special_release(title, owned=()):
    """A remix, live, acoustic or compilation release, or a reissue of an album you own, like "OK Computer OKNOTOK
    1997 2017" or "Kid A Mnesia" when you have OK Computer and Kid A. owned: titles of the artist's albums you have."""
    if _SPECIAL_RELEASE.search(title or ""):
        return True
    w = _words(title)
    mine = (_words(re.sub(r"[\(\[][^\)\]]*[\)\]]", "", t or "")) for t in owned)   # "OK Computer (Deluxe)" is OK Computer
    return any(len(o) >= 4 and w.startswith(o + " ") for o in mine)


@functools.lru_cache(maxsize=200_000)
def song_key(title):
    """One key per song however it's labelled: "Song - Remastered 2011", "Song (Radio Edit)" and "Song feat. X"
    are all "song". Forgiving on purpose: owning any version of a song counts."""
    s = unicodedata.normalize("NFKD", (title or "").translate(_PLAIN)).encode("ascii", "ignore").decode().lower()
    cut = re.sub(r"\s+-\s+.*$", "", s)                       # Spotify's " - Remastered 2011", " - Radio Edit"
    cut = re.sub(r"[\(\[][^\)\]]*[\)\]]", "", cut)            # "(Live)", "[feat. X]"
    cut = re.sub(r"\s*[\(\[][^\)\]]*$", "", cut)                # a bracket never closed
    cut = re.sub(r"\s(?:feat|ft|featuring)\.?\s.*$", "", cut)
    cut = cut.replace("&", " and ")
    return re.sub(r"[^a-z0-9]+", "", cut) or re.sub(r"[^a-z0-9]+", "", s) or (title or "").strip().lower()


_ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8, "ix": 9, "x": 10}
_NUMBERED = re.compile(r"\b(part|pt|vol|volume|chapter|ch|no|number|op)\.?\s*(\d+|[ivx]+)\b", re.I)


_SPOKEN = [(re.compile(r"\bthru\b", re.I), "through"), (re.compile(r"\bwanna\b", re.I), "want to"),
           (re.compile(r"\bgonna\b", re.I), "going to"), (re.compile(r"\bgotta\b", re.I), "got to"),
           (re.compile(r"#\s*(\d+)"), r"no \1")]
_TRAILING_ROMAN = re.compile(r"\s(ii|iii|iv|vi|vii|viii|ix)\s*$", re.I)
# Labels that say nothing about the recording: "(Album Version)", "(2001 Remaster)", "[Bonus Track]", "(Original)"
_PLAIN_LABEL = re.compile(r"[\(\[]\s*(?:(?:album|single|radio|lp|mono|stereo|original|78 rpm)\s+(?:version|edit|mix)|single version\s*/\s*mono"
                          r"|(?:\d{4}\s+)?remaster(?:ed)?(?:\s+(?:version|\d{4}))?|bonus(?:\s+track)?|original|mono|stereo|radio edit|edit)\s*[\)\]]"
                          r"|[\(\[]\s*from\s+[\"“][^\)\]]*(?:[\)\]]|$)", re.I)


def _numbered(title):
    """Numbering written one way: "Pt. II", "Part 2" and "part 2" all become "part 2"."""
    def one(m):
        word, n = m.group(1).lower(), m.group(2).lower()
        word = {"pt": "part", "vol": "volume", "ch": "chapter", "number": "no"}.get(word, word)
        return f"{word} {_ROMAN.get(n, n)}"
    title = _NUMBERED.sub(one, title or "")
    for rx, to in _SPOKEN:
        title = rx.sub(to, title)
    return _TRAILING_ROMAN.sub(lambda m: f" {_ROMAN[m.group(1).lower()]}", title)   # "Tech Noir II" is "Tech Noir 2"


@functools.lru_cache(maxsize=200_000)
def song_keys(title):
    """Every way to read a title. Brackets can be a version label ("Song (Live)" is "Song") or part of the name
    ("About Nothing (For the Love of Destiny)" is "About Nothing for the Love of Destiny"), so both readings count."""
    title = _PLAIN_LABEL.sub("", _numbered(title))   # "Pt. II" and "Part 2" are the same; "(Album Version)" says nothing
    s = unicodedata.normalize("NFKD", (title or "").translate(_PLAIN)).encode("ascii", "ignore").decode().lower()
    dashed = re.sub(r"[\(\[]\s*(?:feat|ft|featuring|with)\.?\s[^\)\]]*[\)\]]", "", s).replace("&", " and ")
    whole = re.sub(r"\s+-\s+.*$", "", s)
    whole = re.sub(r"[\(\[]\s*(?:feat|ft|featuring|with)\.?\s[^\)\]]*[\)\]]", "", whole)   # "(feat. X)" is never part of the name
    whole = re.sub(r"\s(?:feat|ft|featuring)\.?\s.*$", "", whole).replace("&", " and ")
    no_and = re.sub(r"\band\b", " ", whole)   # "Star Wars and the Revenge…" / "Star Wars & the Revenge…" / "…/ The Revenge…"
    keys = [song_key(title), re.sub(r"[^a-z0-9]+", "", whole), re.sub(r"[^a-z0-9]+", "", no_and)]
    if " - " in dashed and not re.search(r"\s-\s.*\b(remaster|version|edit|mix|live|mono|stereo|demo)", dashed):
        keys.append(re.sub(r"[^a-z0-9]+", "", re.sub(r"[\(\[][^\)\]]*[\)\]]", "", dashed)))
    head, colon, tail = whole.partition(": ")   # "Act V, Scene V: And So It Ends Like It Begins"
    if colon and len(re.findall(r"[a-z0-9]+", tail)) >= 4 and not re.search(r"[\(\[]", head):
        keys.append(re.sub(r"[^a-z0-9]+", "", tail))
    return frozenset(k for k in keys if k)


def _exact_key(title):
    """The title with its version label kept: "Neon Medusa (Live)" is "neonmedusalive", not "neonmedusa"."""
    s = unicodedata.normalize("NFKD", _PLAIN_LABEL.sub("", _numbered(title)).translate(_PLAIN)).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[\(\[]\s*(?:feat|ft|featuring|with)\.?\s[^\)\]]*[\)\]]", "", s).replace("&", " and ")
    s = re.sub(r"\bversion\b", "", s)   # "(Instrumental Version)" is "(Instrumental)"
    return re.sub(r"[^a-z0-9]+", "", s)


_BY_ARTIST = {"state": (None, 0, {}, {})}   # (songs it was built from, their count, titles by artist, memo)


def _typo(a, b, difflib):
    """Two spellings of one title: a letter or two added or dropped anywhere ("Reelin'" / "Reeling"); in titles of
    14 letters or more, also one short word dropped from the middle ("If I Could Build My (Whole) World Around You")
    or one letter swapped ("Adeste Fideles" / "Fidelis"). Never a changed number: "Part 1" isn't "Part 2"."""
    if not a or not b or a == b:
        return a == b
    if a.startswith("the") != b.startswith("the"):   # "The City in the Clouds" / "City in the Clouds"
        a, b = re.sub(r"^the", "", a), re.sub(r"^the", "", b)
        if a == b:
            return len(a) >= 8
    if not a or not b or a[0] != b[0] or abs(len(a) - len(b)) > 5:
        return False
    ops = [o for o in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes() if o[0] != "equal"]
    if all(o[0] in ("insert", "delete") for o in ops) and sum(max(o[2] - o[1], o[4] - o[3]) for o in ops) <= 2:
        return True
    if len(ops) != 1 or min(len(a), len(b)) < 14:
        return False
    tag, i1, i2, j1, j2 = ops[0]
    if any(c.isdigit() for c in a[i1:i2] + b[j1:j2]):
        return False
    if tag == "replace":
        return i2 - i1 == 1 and j2 - j1 == 1
    lo, hi, longer = (i1, i2, a) if tag == "delete" else (j1, j2, b)
    return hi - lo <= 5 and 0 < lo and hi < len(longer)   # in the middle: "...Love Me Too" isn't "...Love Me"


def _near_song(artist_keys, keys, songs):
    """A song of yours by the same artist whose title differs only by a letter or two added, dropped or moved:
    "Big Yello Taxi" / "Big Yellow Taxi", "Bite My Tounge" / "Tongue", "Reelin'" / "Reeling". Letters replaced by
    others don't count, since that's how different words differ: "Run the World" isn't "Rule the World"."""
    import difflib
    ref, n, by, seen = _BY_ARTIST["state"]   # one read: requests and the sync use this at the same time
    if ref is not songs or n != len(songs):
        by = {}
        for k in songs:
            if not k.startswith("album:"):
                a, _, s = k.partition("|")
                by.setdefault(a, []).append(s)
        seen = {}
        _BY_ARTIST["state"] = (songs, len(songs), by, seen)   # replaced in one step, never half-updated
    for sk in keys:
        if len(sk) < 8:
            continue
        for a in artist_keys:
            memo = (a, sk)
            if memo not in seen:
                seen[memo] = any(_typo(sk, s, difflib) for s in by.get(a, ()))
            if seen[memo]:
                return True
    return False


def same_song(a, b):
    return bool(song_keys(a) & song_keys(b))


_CREDIT_SPLIT = re.compile(r"\s*(?:,|;|/|\s&\s|\sx\s|\s(?:feat|ft)\.?\s|\sfeaturing\s|\swith\s|\sand\s)\s*", re.I)


@functools.lru_cache(maxsize=50_000)
def credit_keys(credit):
    """Artist keys for a credit like "Calvin Harris, Dua Lipa" or "Simon & Garfunkel": the whole credit and each name."""
    keys = {artist_key(credit)}
    keys.update(artist_key(p) for p in _CREDIT_SPLIT.split(credit or "") if p.strip())
    keys.discard("")
    return frozenset(keys)


# Album artists that mean "lots of artists": Various Artists, and soundtracks or cast albums credited to no one in
# particular. A score credited to its composer (John Williams, Hans Zimmer) is a normal artist and isn't matched.
_COMPILATION = re.compile(r"^(various(\s+artists)?|v\.?\s?a\.?|o\.?s\.?t\.?|sound\s*tracks?|(original\s+|(motion\s+picture|television|tv|film|"
                          r"movie|video\s+game|game|broadway|london)\s+)+(sound\s*tracks?|scores?|cast(\s+recording|\s+album)?))$", re.I)


def is_compilation(album_artist):
    return bool(_COMPILATION.match((album_artist or "").strip()))


def lead_artist(credit):
    """The first name in a track credit: "Calvin Harris, Dua Lipa" is Calvin Harris."""
    parts = [p.strip() for p in _CREDIT_SPLIT.split(credit or "") if p.strip()]
    return parts[0] if parts else None


# "Song (Instrumental)", "Song - Live at Wembley", "Album (Remixes)": a different recording from the one you own, even
# though the forgiving song match would call it the same song.
_VERSION = re.compile(r"[(\[\-–:].*\b(instrumentals?|remix(es)?|mix(es)?|live|acoustic|karaoke|demos?|a ?cappella)\b", re.I)


def tracks_owned(tracks, artist, album_title, songs):
    """Which of an album's tracks you own in Plex."""
    if not songs:
        return [False] * len(tracks)
    v = _VERSION.search(album_title or "")
    special, on_album = bool(v), album_key(album_title)
    label = re.sub(r"(es|s)$", "", re.sub(r"[^a-z]", "", v.group(1).lower())) if v else ""   # "Instrumentals" → "instrumental"
    out = []
    for t in tracks:
        title, keys = t.get("title") or "", song_keys(t.get("title"))
        aks = credit_keys(artist) | credit_keys(t.get("artist") or "")
        if any(f"album:{on_album}|{sk}" in songs for sk in keys):   # on this very album in your Plex
            out.append(True)
        elif special and not _VERSION.search(title):   # a live, demo or instrumental album: that album, or tracks labelled so
            out.append(any(f"{a}|{_exact_key(title)}{label}" in songs for a in aks))
        elif _VERSION.search(title):   # a Live, Demo, Remix or Instrumental version: only that version counts
            out.append(any(f"{a}|{_exact_key(title)}" in songs for a in aks))
        else:
            out.append(any(f"{a}|{sk}" in songs for sk in keys for a in aks) or _near_song(aks, keys, songs))
    return out


_LIVE_RELEASE = re.compile(r"[(\[\-–:]\s*live\b|\blive (at|in|from|on)\b|^live\b|\blive\s*$|\bunplugged\b|\bin concert\b", re.I)
_OTHER_RELEASE = re.compile(r"\b(remix(es|ed)?|rmx|instrumentals?|acoustic|karaoke|demos?|a ?cappella|reimagined|mixes)\b"
                            r"|[(\[\-–:].*\bmix\b", re.I)
_COMP_RELEASE = re.compile(r"\b(rarities|rare tracks|b[- ]?sides|best of|greatest hits|anthology|essentials?|collection|singles"
                           r"|the very best|masters|number ones|super hits|complete|ultimate|playlist|definitive|retrospective)\b", re.I)


def _mb_group(title, groups):
    """The MusicBrainz release group for an album title: the same title, else one whose title starts this one
    ("Daryl Hall & John Oates" for "Daryl Hall & John Oates (The Silver Album)"). Studio albums win a tie."""
    k = album_key(title)
    same = [g for g in groups or [] if album_key(g.get("title")) == k]
    if not same:
        same = [g for g in groups or [] if len(album_key(g.get("title"))) >= 5 and k.startswith(album_key(g.get("title")))]
    return min(same, key=lambda g: len(g.get("secondary") or [])) if same else None


def release_kind(title, record_type=None, groups=None):
    """Which artist-page tab an album goes in: "album", "ep", "live", "compilation" or "other" (remixes, demos,
    acoustic and instrumental versions). From the title first, then from how MusicBrainz files it (groups: the
    artist's albums and EPs there, with their secondary types). An album MusicBrainz doesn't know stays an album:
    small artists' entries there are often incomplete."""
    t = title or ""
    if _LIVE_RELEASE.search(t):
        return "live"
    if _OTHER_RELEASE.search(t):
        return "other"
    if _COMP_RELEASE.search(t):
        return "compilation"
    sec = set((_mb_group(t, groups) or {}).get("secondary") or [])
    if "live" in sec:
        return "live"
    if sec & {"remix", "dj-mix", "demo"}:
        return "other"
    if "compilation" in sec:   # a soundtrack alone is a normal album: a film score is the composer's album
        return "compilation"
    return "ep" if record_type == "ep" else "album"


def guest_spot(tracks, artist):
    """True when the artist only appears on this album: most tracks are by others. Deezer lists albums an artist
    is credited on ("Pavarotti & Friends For The Children Of Liberia", with one song by The Corrs) among their own."""
    tracks = [t for t in tracks or [] if t.get("artist")]
    if len(tracks) < 3:
        return False
    want = artist_key(artist)
    theirs = sum(1 for t in tracks if want in credit_keys(t["artist"]))
    return theirs * 2 < len(tracks)


def owns_every_track(tracks, artist, album_title, songs):
    have = tracks_owned(tracks or [], artist, album_title, songs)
    return len(have) >= 2 and all(have)


def original_date(album, groups):
    """The album's first release date from MusicBrainz release groups when it's earlier than the date given
    (Deezer often dates an album by its latest reissue: What's Going On as 2020, not 1971)."""
    first = {}
    for g in groups or []:
        k, d = album_key(g.get("title")), g.get("date") or ""
        if k and len(d) >= 4 and (k not in first or d < first[k]):
            first[k] = d
    d = first.get(album_key(album.get("title")))
    return d if d and d[:4] < (album.get("date") or "9999")[:4] else album.get("date")


def owned_track(t, songs):
    """The Plex track for a liked song, if you own it under any of its credited artists."""
    for sk in song_keys(t.get("title")):
        for credit in (t.get("artists") or []) + [t.get("album_artist") or ""]:
            for ak in credit_keys(credit):
                rk = songs.get(f"{ak}|{sk}")
                if rk:
                    return rk
        if t.get("album"):   # on a soundtrack or compilation whose tracks don't name their artist
            rk = songs.get(f"album:{album_key(t['album'])}|{sk}")
            if rk:
                return rk
    aks = set().union(*(credit_keys(c) for c in (t.get("artists") or []) + [t.get("album_artist") or ""]))
    return "near" if _near_song(aks, song_keys(t.get("title")), songs) else None   # the same song, spelled a little differently


# ======================================================================= Plex

def pooled(session):
    """Enough connections for every thread that shares this session (requests keeps 10 per server by default,
    and API_WORKERS can be set higher), so none are thrown away and reopened."""
    from . import config
    size = max(10, 2 * int(getattr(config, "API_WORKERS", 4) or 4))
    for scheme in ("https://", "http://"):
        session.mount(scheme, HTTPAdapter(pool_connections=size, pool_maxsize=size))
    return session


_PLEX_SWITCH_CACHE = {}   # (admin_token, user, pin) -> (switched_token, fetched_at)


class Plex:
    def __init__(self, url, token, libraries=None, user="", pin=""):
        self.url, self.libraries = url.rstrip("/"), libraries or []
        self._admin_token = token
        self.user = (user or "").strip()
        self.s = KeySession()   # the token isn't passed on if Plex (or something in front of it) redirects elsewhere
        self.s.headers.update({**UA, "Accept": "application/json", "X-Plex-Token": token,
                               "X-Plex-Client-Identifier": "recordhound", "X-Plex-Product": "Recordhound"})
        if self.user:
            self._switch_user(self.user, pin or "")

    def _plextv_headers(self):
        return {**UA, "Accept": "application/json", "X-Plex-Token": self._admin_token,
                "X-Plex-Client-Identifier": "recordhound", "X-Plex-Product": "Recordhound"}

    def home_users(self):
        """Plex Home / managed users on this account. Returns [] if plex.tv isn't reachable."""
        try:
            r = requests.get("https://plex.tv/api/v2/home/users", headers=self._plextv_headers(), timeout=15)
            if r.status_code == 401:
                raise APIError("Plex rejected the token (401)")
            r.raise_for_status()
            users = r.json().get("users") or []
            return [{"id": str(u["id"]), "title": u.get("title") or u.get("username") or "",
                     "admin": bool(u.get("admin")), "protected": bool(u.get("protected"))} for u in users if u.get("id")]
        except APIError:
            raise
        except Exception:
            return []

    def _switch_user(self, user, pin=""):
        ck = (self._admin_token, user.lower(), pin)
        hit = _PLEX_SWITCH_CACHE.get(ck)
        if hit and time.time() - hit[1] < 3600:
            self.s.headers["X-Plex-Token"] = hit[0]
            return
        uid = user
        if not uid.isdigit():
            users = self.home_users()
            match = next((u for u in users if u["title"].lower() == user.lower()), None)
            if not match:
                raise APIError(f"Couldn't find Plex Home user '{user}'")
            uid = match["id"]
        params = {"pin": pin} if pin else {}
        try:   # the PIN is in the address: never let an error repeat it (into a message or the logs)
            r = requests.post(f"https://plex.tv/api/v2/home/users/{uid}/switch", headers=self._plextv_headers(),
                              params=params, timeout=15)
        except requests.RequestException:
            raise APIError("Couldn't reach plex.tv to switch to the Plex Home user") from None
        if r.status_code in (401, 403):
            raise APIError("Plex rejected the Home user PIN or token")
        if r.status_code == 404:
            raise APIError(f"Couldn't find Plex Home user '{user}'")
        if not r.ok:
            raise APIError(f"plex.tv answered {r.status_code} when switching to the Plex Home user")
        tok = r.json().get("authToken")
        if not tok:
            raise APIError("Plex didn't return a token for that Home user")
        _PLEX_SWITCH_CACHE[ck] = (tok, time.time())
        self.s.headers["X-Plex-Token"] = tok

    def _get(self, path, **params):
        r = self.s.get(self.url + path, params=params, timeout=90)
        if r.status_code == 401:
            raise APIError("Plex rejected the token (401)")
        r.raise_for_status()
        return r.json().get("MediaContainer", {})

    def all_sections(self):
        return self._get("/library/sections").get("Directory", [])

    def rate(self, rating_key, rating):
        """Set your star rating (0-10, stars x2) on a Plex item: here, an artist."""
        r = self.s.put(self.url + "/:/rate", params={"key": rating_key, "identifier": "com.plexapp.plugins.library",
                                                     "rating": rating}, timeout=30)
        if r.status_code == 401:
            raise APIError("Plex rejected the token (401)")
        r.raise_for_status()

    def sections(self):
        secs = [d for d in self.all_sections() if d.get("type") == "artist"]
        if self.libraries:
            wanted = {n.lower() for n in self.libraries}
            secs = [d for d in secs if d.get("title", "").lower() in wanted]
        return secs

    def _paged(self, section, plex_type, **extra):
        start, size = 0, 2000
        while True:
            mc = self.s.get(f"{self.url}/library/sections/{section}/all", timeout=180,
                            params={"type": plex_type, "X-Plex-Container-Start": start, "X-Plex-Container-Size": size, **extra})
            mc.raise_for_status()
            mc = mc.json().get("MediaContainer", {})
            items = mc.get("Metadata", [])
            yield from items
            start += len(items)
            if not items or start >= mc.get("totalSize", 0):
                break

    def artists(self, step=lambda *a: None):
        """One row per artist: plays (Plexamp counts), rating, owned albums. Also fills self.songs:
        {"artist key|song key": track rating key} for every track, to tell which liked songs you own."""
        out = {}
        self.songs = {}
        self.comp_albums, self.comp_plays = [], {}   # soundtracks and Various Artists albums; plays of the artists on them
        for sec in self.sections():
            sid = sec["key"]
            step(f"Reading Plex: {sec.get('title')}")
            by_rk = {}
            for a in self._paged(sid, 8, includeGuids=1):
                mbid = next((g["id"][7:] for g in a.get("Guid", []) if g.get("id", "").startswith("mbid://")), None)
                row = {"name": a.get("title"), "mbid": mbid, "plex_key": a.get("ratingKey"), "thumb": a.get("thumb"),
                       "section": sid, "plays": 0, "tracks": 0, "albums": [], "album_rows": [], "ratings": [],
                       "rating": a.get("userRating"), "last_played": a.get("lastViewedAt"), "added_at": a.get("addedAt")}
                by_rk[a.get("ratingKey")] = row
            albums = {}
            for al in self._paged(sid, 9):
                row = by_rk.get(al.get("parentRatingKey"))
                if row:
                    row["albums"].append(al.get("title"))
                    if al.get("userRating"):
                        row["ratings"].append(al["userRating"])
                    a = {"rk": al.get("ratingKey"), "title": al.get("title"), "year": al.get("year"), "thumb": al.get("thumb"),
                         "added_at": al.get("addedAt"), "rating": al.get("userRating"), "plays": 0}
                    albums[a["rk"]] = a
                    row["album_rows"].append(a)
            n = 0
            for t in self._paged(sid, 10):
                row = by_rk.get(t.get("grandparentRatingKey"))
                if not row:
                    continue
                n += 1
                row["tracks"] += 1
                row["plays"] += t.get("viewCount") or 0
                al = albums.get(t.get("parentRatingKey"))
                if al:
                    al["plays"] += t.get("viewCount") or 0
                if t.get("userRating"):
                    row["ratings"].append(t["userRating"])
                for sk in song_keys(t.get("title")):
                    for ak in credit_keys(row["name"]) | (credit_keys(t["originalTitle"]) if t.get("originalTitle") else frozenset()):
                        self.songs.setdefault(f"{ak}|{sk}", t.get("ratingKey"))
                    if al:   # also by album, for compilations whose tracks don't say who they're by
                        self.songs.setdefault(f"album:{album_key(al['title'])}|{sk}", t.get("ratingKey"))
                if row.get("comp") is None:
                    row["comp"] = is_compilation(row["name"])
                lead = lead_artist(t.get("originalTitle")) if row["comp"] else None
                if lead and not is_compilation(lead):   # a song on a soundtrack counts for the artist who sang it
                    lk = artist_key(lead)
                    cp = self.comp_plays.setdefault(lk, {"key": lk, "name": lead, "plays": 0})
                    cp["plays"] += t.get("viewCount") or 0
                    if al is not None:
                        al.setdefault("by", {})
                        al["by"][lk] = al["by"].get(lk, 0) + 1
                lv = t.get("lastViewedAt")
                if lv and (not row["last_played"] or lv > row["last_played"]):
                    row["last_played"] = lv
                if n % 5000 == 0:
                    step(f"Reading Plex: {sec.get('title')}", f"{n:,} tracks")
            for row in by_rk.values():
                k = artist_key(row["name"])
                if row.get("comp") or is_compilation(row["name"]) or not k:   # not an artist: keep its albums, by who's on them
                    for a in row["album_rows"]:
                        by = a.pop("by", {})
                        self.comp_albums.append({**a, "artist": row["name"], "artist_key": "", "compilation": True,
                                                 "artists": [x for x, _ in sorted(by.items(), key=lambda kv: -kv[1])[:8]]})
                    continue
                for a in row["album_rows"]:
                    a.pop("by", None)
                rs = row.pop("ratings")
                if not row["rating"] and rs:
                    row["rating"] = round(sum(rs) / len(rs), 1)
                prev = out.get(k)
                if prev:   # same artist in two libraries
                    prev["plays"] += row["plays"]
                    prev["tracks"] += row["tracks"]
                    prev["albums"] += row["albums"]
                    prev["album_rows"] += row["album_rows"]
                    prev["rating"] = prev["rating"] or row["rating"]
                    prev["mbid"] = prev["mbid"] or row["mbid"]
                else:
                    out[k] = {**row, "key": k}
        # The same MusicBrainz artist under two spellings ("Chvrches" on one album, "CHVRCHES ft." tags on another) is one artist.
        by_mbid = {}
        for r in sorted(out.values(), key=lambda r: -r["tracks"]):
            if not r.get("mbid"):
                continue
            main = by_mbid.setdefault(r["mbid"], r)
            if main is r:
                continue
            for f in ("plays", "tracks"):
                main[f] += r[f]
            main["albums"] += r["albums"]
            main["album_rows"] += r["album_rows"]
            main["rating"] = main["rating"] or r["rating"]
            if r["last_played"] and (not main["last_played"] or r["last_played"] > main["last_played"]):
                main["last_played"] = r["last_played"]
            for sk in [s for s in self.songs if s.startswith(r["key"] + "|")]:   # its songs count under the main spelling too
                self.songs.setdefault(main["key"] + sk[len(r["key"]):], self.songs[sk])
            del out[r["key"]]
        return list(out.values())

    def machine_id(self):
        return self._get("/identity").get("machineIdentifier")

    def thumb(self, path, size=300):
        """Album art through Plex's transcoder, so the browser never needs the token."""
        r = self.s.get(f"{self.url}/photo/:/transcode", params={"width": size, "height": size, "minSize": 1, "url": path},
                       headers={"Accept": "image/*"}, timeout=30)
        r.raise_for_status()
        return r.content, r.headers.get("Content-Type", "image/jpeg")

    def playlists_titled(self, title):
        """Keys of ordinary (not smart) audio playlists with exactly this name."""
        return [str(p["ratingKey"]) for p in self._get("/playlists", playlistType="audio").get("Metadata", [])
                if p.get("title") == title and not p.get("smart") and p.get("ratingKey")]

    def replace_playlist(self, title, rating_keys, machine, old_keys=()):
        """Create an audio playlist holding these albums or tracks, then remove the ones it replaces.
        The new one is made first, so a failure never leaves you with nothing. Returns the new playlist's key."""
        keys = [str(k) for k in rating_keys]
        uri = lambda part: f"server://{machine}/com.plexapp.plugins.library/library/metadata/{','.join(part)}"
        r = self.s.post(f"{self.url}/playlists", params={"type": "audio", "title": title, "smart": 0, "uri": uri(keys[:200])}, timeout=120)
        r.raise_for_status()
        new = (r.json().get("MediaContainer", {}).get("Metadata") or [{}])[0].get("ratingKey")
        for i in range(200, len(keys), 200):   # long lists go in batches, so the address stays a sensible length
            self.s.put(f"{self.url}/playlists/{new}/items", params={"uri": uri(keys[i:i + 200])}, timeout=120).raise_for_status()
        for old in old_keys:
            if new and str(old) != str(new):
                try:
                    self.s.delete(f"{self.url}/playlists/{old}", timeout=60)
                except requests.RequestException as e:   # already gone, or Plex hiccuped: the new playlist exists either way
                    log.warning("Couldn't remove the previous playlist: %s", e)
        return str(new) if new else None


# ======================================================================= Last.fm

class LastFM:
    BASE = "https://ws.audioscrobbler.com/2.0/"

    def __init__(self, key):
        if not key:
            raise APIError("Add a Last.fm API key in Settings")
        self.key = key
        self.s = requests.Session()
        self.s.headers.update(UA)

    def call(self, method, **params):
        for attempt in range(5):
            r = self.s.get(self.BASE, params={"method": method, "api_key": self.key, "format": "json", **params}, timeout=30)
            try:
                d = r.json()
            except ValueError:
                d = {}
            err = d.get("error")
            if err == 29 or r.status_code == 429:          # rate limited
                time.sleep(2 + attempt * 2)
                continue
            if err in (10, 26):
                raise APIError("Last.fm rejected the API key (since December 1, 2026 a key needs Last.fm Pro)")
            if err == 6:                                   # artist/user not found
                return None
            if r.status_code >= 500 or err in (8, 11, 16):
                time.sleep(1 + attempt)
                continue
            if err:
                raise APIError(f"Last.fm: {d.get('message')}")
            if not r.ok:   # an error page rather than Last.fm's own answer: never read it as "nothing found"
                raise APIError(f"Last.fm answered {r.status_code}")
            return d
        raise APIError("Last.fm kept timing out")

    def artist(self, name, mbid=None):
        """Everything we need about one artist, in one cacheable dict."""
        q = {"mbid": mbid} if mbid else {"artist": name, "autocorrect": 1}
        info = self.call("artist.getInfo", **q) or (self.call("artist.getInfo", artist=name, autocorrect=1) if mbid else None)
        if not info:
            return {"missing": True, "name": name}
        a = info.get("artist", {})
        tags = self.call("artist.getTopTags", artist=a.get("name") or name, autocorrect=1) or {}
        sim = self.call("artist.getSimilar", artist=a.get("name") or name, autocorrect=1, limit=100) or {}
        bio = re.sub(r"<a href=.*?</a>\.?", "", (a.get("bio") or {}).get("summary") or "").strip()
        return {
            "name": a.get("name") or name, "mbid": a.get("mbid") or mbid,
            "listeners": int((a.get("stats") or {}).get("listeners") or 0),
            "playcount": int((a.get("stats") or {}).get("playcount") or 0),
            "bio": bio, "url": a.get("url"),
            "tags": [(t["name"].lower(), int(t.get("count") or 0)) for t in (tags.get("toptags") or {}).get("tag", [])[:20] if t.get("count")],
            "similar": [(s["name"], float(s.get("match") or 0)) for s in (sim.get("similarartists") or {}).get("artist", [])],
            "v": 1,
        }

    def user_top_artists(self, user, limit=1000):
        out, page = [], 1
        while len(out) < limit:
            d = self.call("user.getTopArtists", user=user, period="overall", limit=500, page=page)
            if not d:
                raise APIError(f"Last.fm user '{user}' not found")
            arts = (d.get("topartists") or {}).get("artist", [])
            out += [{"key": artist_key(a["name"]), "name": a["name"], "plays": int(a.get("playcount") or 0), "rank": len(out) + i + 1}
                    for i, a in enumerate(arts)]
            if len(arts) < 500:
                break
            page += 1
        return out[:limit]


# ======================================================================= ListenBrainz

def listenbrainz_top_artists(user, limit=1000, rng="all_time"):
    """Top artists for a time range (all_time, half_yearly, quarter, month…). Rows carry MusicBrainz ids when known."""
    r = requests.get(f"https://api.listenbrainz.org/1/stats/user/{urllib.parse.quote(user)}/artists",
                     params={"range": rng, "count": min(limit, 1000)}, headers=UA, timeout=30)
    if r.status_code == 404:
        raise APIError(f"ListenBrainz user '{user}' not found")
    if r.status_code == 204:
        return []   # stats not calculated yet
    r.raise_for_status()
    arts = (r.json().get("payload") or {}).get("artists", [])
    return [{"key": artist_key(a["artist_name"]), "name": a["artist_name"], "plays": a.get("listen_count", 0), "rank": i + 1,
             "mbid": a.get("artist_mbid") or next(iter(a.get("artist_mbids") or []), None)}
            for i, a in enumerate(arts)]


# ======================================================================= Spotify

# Spotify only sends people back to https:// or 127.0.0.1 addresses, which a home server usually isn't. This public,
# static page (source: spotify-helper/ in this repo) forwards the browser back to the Recordhound that started the
# sign-in, so connecting is one click. The code it forwards is only useful together with the PKCE verifier this
# server holds, but a link someone else made could carry their own verifier and name their own server as the place to
# return to, so the page asks before forwarding to an address this browser hasn't confirmed before.
SPOTIFY_HELPER = "https://shaderf.github.io/recordhound-auth/"
SPOTIFY_LOOPBACK = "http://127.0.0.1:8789/callback"   # the copy-and-paste way, from before the helper page
SPOTIFY_SCOPES = "user-top-read user-library-read user-follow-read user-modify-playback-state user-read-playback-state playlist-modify-private"
PLAY_SCOPES = {"user-modify-playback-state", "user-read-playback-state"}   # Play on Spotify; added after the first release
PLAYLIST_SCOPES = {"playlist-modify-private"}                              # Make Spotify discovery playlist


class SpotifyNoDevice(APIError):
    """No Spotify app is open anywhere to play on."""


class SpotifyExpired(APIError):
    """Spotify ended this access token before its hour was up (a reconnect elsewhere, or Spotify's side)."""


def spotify_redirect(setting=""):
    """The redirect address Spotify sends people back to: your own setting, or the helper page."""
    return (setting or "").strip() or SPOTIFY_HELPER


def spotify_auth_url(client_id, redirect=SPOTIFY_HELPER, state=None):
    """PKCE: no client secret needed. Returns (url, verifier)."""
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    q = {"client_id": client_id, "response_type": "code", "redirect_uri": redirect, "scope": SPOTIFY_SCOPES,
         "code_challenge_method": "S256", "code_challenge": challenge, **({"state": state} if state else {})}
    return "https://accounts.spotify.com/authorize?" + urllib.parse.urlencode(q), verifier


def spotify_pasted(pasted):
    """(code, state) from the address the browser landed on, or a bare code. Raises if Spotify said no."""
    text = (pasted or "").strip()
    if "?" in text or "=" in text:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(text).query if "?" in text else text)
        if qs.get("error"):
            raise APIError("Spotify sign-in was cancelled" if qs["error"][0] == "access_denied" else f"Spotify said: {qs['error'][0]}")
        return qs.get("code", [""])[0], qs.get("state", [None])[0]
    return text, None


def spotify_exchange(client_id, code, verifier, redirect):
    """Swap the one-time code for a refresh token."""
    if not code:
        raise APIError("That link doesn't have a code in it. Copy the whole address from the page Spotify sent you to.")
    r = requests.post("https://accounts.spotify.com/api/token", timeout=30, data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": redirect,
        "client_id": client_id, "code_verifier": verifier})
    if r.status_code != 200:
        try:
            why = r.json().get("error_description")
        except ValueError:
            why = None
        raise APIError(f"Spotify didn't accept that code ({why or r.status_code}). Try connecting again.")
    return r.json()["refresh_token"]


class Spotify:
    def __init__(self, client_id, refresh_token, on_new_refresh=None):
        if not (client_id and refresh_token):
            raise APIError("Spotify isn't connected")
        r = requests.post("https://accounts.spotify.com/api/token", timeout=30, data={
            "grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id})
        if r.status_code != 200:
            raise APIError("Spotify sign-in expired. Reconnect it in Settings (Spotify ends connections after six months).")
        d = r.json()
        if d.get("refresh_token") and d["refresh_token"] != refresh_token and on_new_refresh:
            on_new_refresh(d["refresh_token"])
        self.scopes = set((d.get("scope") or "").split())
        self.s = requests.Session()
        self.s.headers.update({**UA, "Authorization": f"Bearer {d['access_token']}"})

    def _get(self, url, **params):
        for attempt in range(4):
            r = self.s.get(url if url.startswith("http") else "https://api.spotify.com/v1" + url, params=params, timeout=30)
            if r.status_code == 429:
                time.sleep(min(30, int(r.headers.get("Retry-After", 2))))
                continue
            if r.status_code == 401:
                raise SpotifyExpired("Spotify ended the sign-in early")
            if r.status_code == 403:
                raise APIError("Spotify refused (403). Development-mode apps only work for the app owner and up to 5 users added in the Spotify dashboard, and the owner needs Premium.")
            r.raise_for_status()
            return r.json()
        raise APIError("Spotify kept rate-limiting")

    def history(self):
        """Top artists (all three time ranges), followed artists, and artists of saved albums."""
        out = {}

        def add(name, plays=0, rank=None, saved=False):
            k = artist_key(name)
            row = out.setdefault(k, {"key": k, "name": name, "plays": 0, "rank": None, "saved": False})
            row["plays"] += plays
            if rank and (row["rank"] is None or rank < row["rank"]):
                row["rank"] = rank
            row["saved"] = row["saved"] or saved
        for rng, w in (("long_term", 3), ("medium_term", 2), ("short_term", 1)):
            seen = set()   # the second page starts at 49, so number 50 comes back on both: count it once
            for off in (0, 49):
                d = self._get("/me/top/artists", time_range=rng, limit=50, offset=off)
                for i, a in enumerate(d.get("items", [])):
                    ident = a.get("id") or artist_key(a["name"])
                    if ident in seen:
                        continue
                    seen.add(ident)
                    rank = off + i + 1
                    add(a["name"], plays=max(1, (100 - rank)) * w, rank=rank)   # Spotify gives ranks, not counts
                if len(d.get("items", [])) < 50:
                    break
        url = "/me/following"
        params = {"type": "artist", "limit": 50}
        while url:
            d = self._get(url, **params)["artists"]
            for a in d.get("items", []):
                add(a["name"], saved=True)
            url, params = d.get("next"), {}
        url, params = "/me/albums", {"limit": 50}
        while url:
            d = self._get(url, **params)
            for it in d.get("items", []):
                for a in (it.get("album") or {}).get("artists", [])[:1]:
                    add(a["name"], plays=5, saved=True)
            url, params = d.get("next"), {}
        return list(out.values())

    def can_play(self):
        return PLAY_SCOPES <= self.scopes

    def can_playlist(self):
        return PLAYLIST_SCOPES <= self.scopes

    def artist_top_track_uris(self, artist_name, limit=2):
        """Return up to `limit` Spotify track URIs for an artist (their most popular tracks)."""
        d = self._get("/search", q=f'artist:"{artist_name}"', type="artist", limit=3)
        arts = (d.get("artists") or {}).get("items") or []
        want = artist_key(artist_name)
        hit = next((a for a in arts if artist_key(a.get("name")) == want), arts[0] if arts else None)
        if not hit:
            return []
        td = self._get(f"/artists/{hit['id']}/top-tracks")
        return [t["uri"] for t in (td.get("tracks") or [])[:limit] if t.get("uri")]

    def make_playlist(self, name, track_uris, playlist_id="", description="Built from your Recordhound picks"):
        """Create or replace a private Spotify playlist with `track_uris` (max 100)."""
        uris = list(dict.fromkeys(track_uris))[:100]
        if not uris:
            raise APIError("Couldn't find any tracks on Spotify for those picks")
        pid, url = (playlist_id or "").strip(), ""
        if pid:
            r = self.s.put(f"https://api.spotify.com/v1/playlists/{pid}/tracks", json={"uris": uris}, timeout=30)
            if r.status_code == 401:
                raise SpotifyExpired("Spotify sign-in expired")
            if r.status_code in (403, 404):
                pid = ""   # playlist was deleted or inaccessible: create a new one
            else:
                r.raise_for_status()
                url = f"https://open.spotify.com/playlist/{pid}"
        if not pid:
            r = self.s.post("https://api.spotify.com/v1/me/playlists",
                            json={"name": name, "description": description, "public": False}, timeout=30)
            if r.status_code == 401:
                raise SpotifyExpired("Spotify sign-in expired")
            if r.status_code == 403:
                raise APIError("Reconnect Spotify in Settings to allow creating playlists")
            r.raise_for_status()
            pl = r.json()
            pid = pl["id"]
            url = (pl.get("external_urls") or {}).get("spotify") or f"https://open.spotify.com/playlist/{pid}"
            r2 = self.s.put(f"https://api.spotify.com/v1/playlists/{pid}/tracks", json={"uris": uris}, timeout=30)
            r2.raise_for_status()
        return {"id": pid, "url": url, "tracks": len(uris)}

    def play(self, kind, spotify_id, on="computer"):
        """Start a song (or an album from the top) in your Spotify app: on a computer, or on a phone when you're using
        Recordhound on one. Never a speaker, receiver, TV or cast device, even if that's what is playing right now.
        Returns the device's name. Spotify only allows this for Premium accounts."""
        want = "Smartphone" if on == "phone" else "Computer"
        mine = [d for d in self._get("/me/player/devices").get("devices", []) if d.get("type") == want and not d.get("is_restricted")]
        dev = next((d for d in mine if d.get("is_active")), None) or (mine[0] if mine else None)
        if not dev:
            raise SpotifyNoDevice("No Spotify app is open")
        body = {"uris": [f"spotify:track:{spotify_id}"]} if kind == "track" else {"context_uri": f"spotify:album:{spotify_id}"}
        r = self.s.put("https://api.spotify.com/v1/me/player/play", params={"device_id": dev["id"]}, json=body, timeout=30)
        if r.status_code == 401:
            raise SpotifyExpired("Spotify ended the sign-in early")
        if r.status_code == 404:
            raise SpotifyNoDevice("That Spotify app stopped answering")
        if r.status_code == 403:
            raise APIError("Spotify only lets Premium accounts start playback")
        if r.status_code >= 400:
            raise APIError(f"Spotify couldn't start playback ({r.status_code})")
        return dev.get("name") or "Spotify"

    def find(self, kind, title, artist, isrc=None):
        """Spotify's id for a song (by ISRC when known, else title and artist) or an album. None when it isn't there."""
        if kind == "track" and isrc:
            items = self._get("/search", q=f"isrc:{isrc}", type="track", limit=1).get("tracks", {}).get("items", [])
            if items:
                return items[0]["id"]
        want_a = credit_keys(artist)
        same = (lambda n: same_song(n, title)) if kind == "track" else (lambda n: album_key(n) == album_key(title))
        d = self._get("/search", q=f'{"track" if kind == "track" else "album"}:"{title}" artist:"{artist}"', type=kind, limit=10)
        for it in d.get(kind + "s", {}).get("items", []):
            names = {k for a in it.get("artists", []) for k in credit_keys(a.get("name"))}
            if names & want_a and same(it.get("name")):
                return it["id"]
        return None

    def liked_tracks(self):
        """Your Liked Songs, newest first: title, every credited artist, and the album it's on."""
        out, url, params = [], "/me/tracks", {"limit": 50}
        while url:
            d = self._get(url, **params)
            for it in d.get("items", []):
                t = it.get("track") or {}
                if not t.get("id") or t.get("is_local"):   # files on your own computer: nothing to look up
                    continue
                al = t.get("album") or {}
                imgs = sorted(al.get("images") or [], key=lambda i: i.get("width") or 0)
                cover = next((i["url"] for i in imgs if (i.get("width") or 0) >= 250), imgs[-1]["url"] if imgs else None)
                out.append({"id": t["id"], "title": t.get("name"), "artists": [a["name"] for a in t.get("artists", []) if a.get("name")],
                            "album": al.get("name"), "album_id": al.get("id"), "album_type": al.get("album_type"),
                            "album_artist": ((al.get("artists") or [{}])[0]).get("name"), "year": (al.get("release_date") or "")[:4],
                            "cover": cover, "added_at": it.get("added_at")})
            url, params = d.get("next"), {}
        return out


def parse_spotify_export(data):
    """Spotify's privacy-page download (either the 'account data' or 'extended streaming history' zip).
    Counts listening time, not taps: each play of 30 seconds or more adds its length in full-song
    equivalents (3 minutes = 1, capped at 1 per play), so skimming ten songs counts far less than hearing them."""
    plays = {}
    z = zipfile.ZipFile(io.BytesIO(data))
    files = [n for n in z.namelist() if n.lower().endswith(".json") and ("streaminghistory" in n.lower().replace("_", "") or "streaming_history_audio" in n.lower())]
    if not files:
        raise APIError("No streaming history in that zip. Use the file from spotify.com/account/privacy.")
    from .security import MAX_UNZIPPED, zip_read
    budget = [MAX_UNZIPPED]   # extended history is about 1 KB per play: room for hundreds of thousands of plays
    for n in files:
        for e in json.loads(zip_read(z, n, budget).decode("utf-8-sig")):   # some files start with a byte-order mark
            name = e.get("master_metadata_album_artist_name") or e.get("artistName")
            ms = e.get("ms_played") or e.get("msPlayed") or 0
            if name and ms >= 30000:
                k = artist_key(name)
                p = plays.setdefault(k, {"key": k, "name": name, "plays": 0.0})
                p["plays"] += min(ms / 180000, 1.0)
    return _ranked(plays)


def _ranked(plays):
    rows = sorted(plays.values(), key=lambda r: -r["plays"])
    for i, r in enumerate(rows):
        r["plays"] = round(r["plays"], 1)
        r["rank"] = i + 1
    return rows


_YT_CHANNEL_JUNK = re.compile(r"\s*(?:-\s*Topic|VEVO|\s-\s*Official)\s*$", re.I)
_YT_CELL = re.compile(r'class="outer-cell', re.I)
_YT_HEADER = re.compile(r'mdl-typography--title">\s*(.*?)\s*<br', re.I | re.S)
_YT_LINK = re.compile(r'<a href="([^"]*)">(.*?)</a>', re.I | re.S)


def _yt_artist(channel):
    """YouTube Music plays are credited to the artist's auto-made channel ("Radiohead - Topic") or their own
    ("RadioheadVEVO", "Radiohead")."""
    name = _YT_CHANNEL_JUNK.sub("", html.unescape(channel or "")).strip()
    return name or None


def _yt_plays_json(data):
    """Takeout's watch-history.json: a list of entries, one per play."""
    try:
        entries = json.loads(data.decode("utf-8-sig"))
    except ValueError:
        return None
    if not isinstance(entries, list):
        return None
    out = []
    for e in entries:
        if not isinstance(e, dict) or e.get("details"):   # details mark ads ("From Google Ads")
            continue
        music = e.get("header") == "YouTube Music" or "music.youtube.com" in (e.get("titleUrl") or "")
        subs = e.get("subtitles") or []
        if music and subs and isinstance(subs[0], dict):
            out.append(subs[0].get("name"))
    return out


def _yt_plays_html(data):
    """Takeout's watch-history.html (the default format): one "outer-cell" block per play, headed by the
    product, then links to the video and to the channel."""
    text = data.decode("utf-8-sig", "replace")
    out = []
    for cell in _YT_CELL.split(text)[1:]:
        head = _YT_HEADER.search(cell)
        body = cell.split("content-cell", 2)
        links = _YT_LINK.findall(body[1] if len(body) > 1 else "")   # not the footer's "control these settings here" link
        if "Google Ads" in cell or len(links) < 2:   # removed videos have no channel link
            continue
        music = (head and html.unescape(head.group(1)).strip() == "YouTube Music") or "music.youtube.com" in links[0][0]
        if music:
            out.append(re.sub(r"<[^>]+>", "", links[1][1]))
    return out


def parse_youtube_music(data):
    """Google Takeout's YouTube history: the whole zip, or watch-history.json / .html on its own. Only plays
    in YouTube Music count; regular YouTube videos are left out. Takeout has no listening time, so every play
    counts as one."""
    from .security import MAX_UNZIPPED, zip_read
    files = []
    if data[:2] == b"PK":
        z = zipfile.ZipFile(io.BytesIO(data))
        budget = [MAX_UNZIPPED]
        # watch history only; folder and file names are translated, so skip what's clearly something else
        for n in z.namelist():
            low = n.lower()
            if low.endswith((".json", ".html")) and "youtube" in low and "search" not in low and "comment" not in low:
                files.append(zip_read(z, n, budget))
    else:
        files.append(data)
    names, found = [], False
    for f in files:
        body = f[3:] if f.startswith(b"\xef\xbb\xbf") else f   # a byte-order mark says nothing about JSON or HTML
        got = _yt_plays_json(f) if body.lstrip()[:1] in (b"[", b"{") else _yt_plays_html(f)
        if got is not None:
            found = found or bool(got)
            names += got
    if not found:
        raise APIError("No YouTube Music plays in that file. Use the watch history from Google Takeout "
                       "(YouTube and YouTube Music → history).")
    plays = {}
    for raw in names:
        name = _yt_artist(raw)
        if name:
            k = artist_key(name)
            p = plays.setdefault(k, {"key": k, "name": name, "plays": 0.0})
            p["plays"] += 1
    return _ranked(plays)


# ======================================================================= Deezer (art, albums, previews; no key needed)

class Deezer:
    BASE = "https://api.deezer.com"

    def __init__(self):
        self.s = pooled(requests.Session())   # one Deezer is shared by every request and the sync's threads
        self.s.headers.update(UA)

    def _get(self, path, **params):
        """Raises when Deezer can't be reached or is over its limit, so callers never mistake
        an outage for "no such artist" and remember that."""
        for attempt in range(4):
            r = self.s.get(self.BASE + path, params=params, timeout=20)
            if r.status_code in (429, 502, 503, 504) and attempt < 3:   # busy for a moment: wait and try again
                time.sleep(1.5 + attempt)
                continue
            if not r.ok:
                raise APIError(f"Deezer answered {r.status_code}")
            try:
                d = r.json()
            except ValueError:
                raise APIError("Deezer sent an answer that couldn't be read")
            if not isinstance(d, dict):
                return {}
            if (d.get("error") or {}).get("code") == 4:     # quota: 50 requests / 5 s
                if attempt < 3:
                    time.sleep(1.5 + attempt)
                continue
            return d
        raise APIError("Deezer is busy right now")

    def find_artist(self, name):
        want = artist_key(name)
        res = self._get("/search/artist", q=name, limit=10).get("data", [])
        exact = [a for a in res if artist_key(a.get("name")) == want]
        a = max(exact, key=lambda x: x.get("nb_fan") or 0) if exact else None
        if not a:
            return {"missing": True}
        return {"id": a["id"], "name": a["name"], "picture": a.get("picture_xl") or a.get("picture_big"),
                "thumb": a.get("picture_medium"), "fans": a.get("nb_fan")}

    def related(self, artist_id, limit=50):
        """Deezer's related artists, most related first: [(name, fans)]."""
        return [(a["name"], a.get("nb_fan")) for a in self._get(f"/artist/{artist_id}/related", limit=limit).get("data", []) if a.get("name")]

    def search_artists(self, q, limit=30):
        return [{"name": a["name"], "fans": a.get("nb_fan"), "id": a.get("id")}
                for a in self._get("/search/artist", q=q, limit=limit).get("data", []) if a.get("name")]

    def top_tracks(self, artist_id, n=5):
        return [{"title": t.get("title"), "preview": t.get("preview"), "album": (t.get("album") or {}).get("title"),
                 "cover": (t.get("album") or {}).get("cover_medium"), "duration": t.get("duration"), "isrc": t.get("isrc")}
                for t in self._get(f"/artist/{artist_id}/top", limit=n).get("data", []) if t.get("preview")]

    def album_tracks(self, album_id):
        """An album's track list, in order, with 30-second previews."""
        return [{"n": t.get("track_position"), "disc": t.get("disk_number") or 1, "title": t.get("title"), "duration": t.get("duration"),
                 "preview": t.get("preview") or None, "artist": (t.get("artist") or {}).get("name"), "isrc": t.get("isrc")}
                for t in self._get(f"/album/{album_id}/tracks", limit=200).get("data", [])]

    def albums(self, artist_id):
        out = []
        for a in self._get(f"/artist/{artist_id}/albums", limit=200).get("data", []):
            out.append({"id": a["id"], "title": a.get("title"), "cover": a.get("cover_medium"), "date": a.get("release_date"),
                        "type": a.get("record_type"), "fans": a.get("fans")})
        return out


# ======================================================================= Free artist data (no Last.fm)

def _lucene(s):
    return re.sub(r'([+\-&|!(){}\[\]^"~*?:\\/])', r"\\\1", s or "")


def parse_similar(d):
    """ListenBrainz Labs answers either a flat list of artists or a list of sections with "data"."""
    rows = []
    for item in d if isinstance(d, list) else []:
        if not isinstance(item, dict):
            continue
        if "data" in item and isinstance(item["data"], list):
            rows += parse_similar(item["data"])
        elif item.get("artist_mbid") and item.get("name"):
            rows.append({"mbid": item["artist_mbid"], "name": item["name"], "score": float(item.get("score") or 0)})
    return rows


class OpenArtists:
    """Artist data from free sources, for when there's no working Last.fm key (Last.fm keys need Pro from
    December 1, 2026). MusicBrainz finds the artist, ListenBrainz gives similar artists (from what its users
    listen to) and MusicBrainz tags, Deezer adds its own related artists and fan counts, and Wikipedia the bio."""
    MB = "https://musicbrainz.org/ws/2"
    LB = "https://api.listenbrainz.org/1"
    LABS = "https://labs.api.listenbrainz.org"
    ALGO = "session_based_days_7500_session_300_contribution_5_threshold_10_limit_100_filter_True_skip_30"
    _mb_lock = threading.Lock()   # MusicBrainz allows one request a second, across every thread
    _mb_last = [0.0]

    def __init__(self, deezer=None):
        self.s = pooled(requests.Session())
        self.s.headers.update({**UA, "Accept": "application/json"})
        self.dz = deezer or Deezer()
        self._meta = {}   # filled in batches by prefetch()

    def _get(self, url, **params):
        for attempt in range(5):
            r = self.s.get(url, params=params, timeout=30)
            if r.status_code in (429, 503):
                wait = r.headers.get("X-RateLimit-Reset-In") or r.headers.get("Retry-After")
                try:
                    wait = float(wait)
                except (TypeError, ValueError):
                    wait = 2 + attempt * 2
                time.sleep(min(30.0, max(1.0, wait)))
                continue
            if r.status_code in (204, 400, 404):
                return None
            r.raise_for_status()
            try:
                return r.json()
            except ValueError:
                return None
        raise APIError("MusicBrainz or ListenBrainz kept asking us to slow down. Try again later.")

    @staticmethod
    def _mb_wait():
        with OpenArtists._mb_lock:
            wait = OpenArtists._mb_last[0] + 1.05 - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            OpenArtists._mb_last[0] = time.monotonic()

    def mbid(self, name):
        """MusicBrainz id for a name: an artist spelled the same, ignoring case, wins over one that only matches
        loosely ("Lave" over "$lave", which reads the same once symbols are dropped). Then MusicBrainz's best match."""
        self._mb_wait()
        d = self._get(f"{self.MB}/artist", query=f'artist:"{_lucene(name)}"', fmt="json", limit=10) or {}
        want, same = artist_key(name), " ".join((name or "").lower().split())
        hits = []
        for a in d.get("artists", []):
            names = [n for n in [a.get("name"), a.get("sort-name")] + [x.get("name") for x in a.get("aliases") or []] if n]
            if any(artist_key(n) == want for n in names):
                hits.append((any(" ".join(n.lower().split()) == same for n in names), int(a.get("score") or 0), a))
        return max(hits, key=lambda h: h[:2])[2]["id"] if hits else None

    def similar(self, mbid):
        return parse_similar(self._get(f"{self.LABS}/similar-artists/json", artist_mbids=mbid, algorithm=self.ALGO))

    def meta(self, mbid):
        if mbid in self._meta:
            return self._meta[mbid]
        d = self._get(f"{self.LB}/metadata/artist/", artist_mbids=mbid, inc="tag")
        return d[0] if isinstance(d, list) and d else {}

    def prefetch(self, mbids, chunk=50):
        """Tags and links for many artists, fifty per request instead of one each."""
        todo = [m for m in dict.fromkeys(m for m in mbids if m) if m not in self._meta]
        for i in range(0, len(todo), chunk):
            part = todo[i:i + chunk]
            try:
                d = self._get(f"{self.LB}/metadata/artist/", artist_mbids=",".join(part), inc="tag") or []
            except Exception as e:
                log.warning("ListenBrainz batch lookup failed: %s", e)
                continue
            got = {(x.get("artist_mbid") or x.get("mbid")): x for x in d if isinstance(x, dict)}
            for m in part:
                self._meta[m] = got.get(m, {})

    def release_groups(self, mbid, every=False):
        """Albums and EPs on MusicBrainz, including announced ones: [{id, title, date, type}]. Studio releases
        only, unless every: then live albums, compilations and remixes too, each with "secondary" (their types)."""
        self._mb_wait()
        d = self._get(f"{self.MB}/release-group", artist=mbid, type="album|ep", fmt="json", limit=100) or {}
        out = []
        for g in d.get("release-groups", []):
            sec = [s.lower() for s in g.get("secondary-types") or []]
            if sec and not every:   # live, compilation, remix…
                continue
            out.append({"id": g["id"], "title": g.get("title"), "date": g.get("first-release-date") or "",
                        "type": (g.get("primary-type") or "").lower(), **({"secondary": sec} if every else {})})
        return out

    def artist(self, name, mbid=None):
        """Same shape as LastFM.artist, plus fans (Deezer), similar_mbids and wikidata."""
        mbid = mbid or self.mbid(name)
        try:
            dz = self.dz.find_artist(name)
        except Exception:
            if not mbid:
                raise   # nothing to go on: fail this lookup rather than remember the artist as unknown
            dz = {"missing": True}
        if not mbid and dz.get("missing"):
            return {"missing": True, "name": name}
        meta = self.meta(mbid) if mbid else {}

        tags = {}
        for t in ((meta.get("tag") or {}).get("artist") or []):
            tg = (t.get("tag") or "").strip().lower()
            if tg and (t.get("count") or 0) > 0:
                tags[tg] = max(tags.get(tg, 0), int(t["count"]))

        # similar artists: ListenBrainz (listening sessions) and Deezer (related), merged by name
        sim, mbids = {}, {}
        rows = self.similar(mbid) if mbid else []
        rows = [r for r in rows if r["mbid"] != mbid]
        top = max((r["score"] for r in rows), default=0) or 1
        for i, r in enumerate(rows):
            k = artist_key(r["name"])
            m = 0.5 * (r["score"] / top) + 0.5 * (1 - i / max(len(rows), 1))
            if m > sim.get(k, (None, 0))[1]:
                sim[k] = (r["name"], m)
            mbids.setdefault(k, r["mbid"])
        if not dz.get("missing"):
            try:
                rel = self.dz.related(dz["id"])
            except Exception:
                rel = []
            for i, (n, _fans) in enumerate(rel):
                k = artist_key(n)
                m = 0.9 - 0.7 * i / max(len(rel), 1)
                if k in sim:   # both services agree: a stronger signal
                    sim[k] = (sim[k][0], min(1.0, max(sim[k][1], m) + 0.1))
                else:
                    sim[k] = (n, m)
        own = artist_key(name)
        similar = sorted(((n, round(m, 4)) for k, (n, m) in sim.items() if k != own), key=lambda x: -x[1])[:100]
        wikidata = ((meta.get("rels") or {}).get("wikidata") or "").rstrip("/").rsplit("/", 1)[-1] or None
        similar_keys = {artist_key(n) for n, _ in similar}
        return {
            "name": meta.get("name") or (None if dz.get("missing") else dz.get("name")) or name, "mbid": mbid,
            "listeners": None, "playcount": None, "fans": None if dz.get("missing") else dz.get("fans"),
            "bio": "", "url": None, "wikidata": wikidata,
            "tags": sorted(tags.items(), key=lambda kv: -kv[1])[:20],
            "similar": similar, "similar_mbids": {k: v for k, v in mbids.items() if k in similar_keys},
            "src": "open", "v": 3,
        }

    def bio(self, wikidata):
        """First paragraphs of the English Wikipedia article, found through Wikidata."""
        if not wikidata or not re.fullmatch(r"Q\d+", wikidata):
            return None
        d = self._get("https://www.wikidata.org/w/api.php", action="wbgetentities", ids=wikidata, props="sitelinks",
                      sitefilter="enwiki", format="json") or {}
        ent = next(iter((d.get("entities") or {}).values()), {})
        title = ((ent.get("sitelinks") or {}).get("enwiki") or {}).get("title")
        if not title:
            return None
        s = self._get("https://en.wikipedia.org/api/rest_v1/page/summary/" + urllib.parse.quote(title.replace(" ", "_"), safe=""))
        if not s or s.get("type") == "disambiguation" or not s.get("extract"):
            return None
        return {"bio": s["extract"], "bio_url": ((s.get("content_urls") or {}).get("desktop") or {}).get("page")}


LASTFM_PRO_NOTE = "Last.fm rejected the API key. Since December 1, 2026 a key only works while its account has Last.fm Pro."
_probe = {}


def lastfm_works(key, max_age=3600):
    """True unless Last.fm says the key itself is no good. Checked at most once an hour."""
    hit = _probe.get(key)
    if hit and time.time() - hit[1] < max_age:
        return hit[0]
    try:
        LastFM(key).call("artist.getInfo", artist="Radiohead")
        ok = True
    except APIError as e:
        ok = "API key" not in str(e)
    except requests.RequestException:
        ok = True   # Last.fm being down isn't a reason to switch sources
    _probe[key] = (ok, time.time())
    return ok


def forget_lastfm_check():
    _probe.clear()


def artist_source(lastfm_key, deezer=None):
    """(client, cache prefix, warning). Last.fm while a working key is set, free sources otherwise.
    Each source has its own cache so tags from the two never mix."""
    if lastfm_key:
        if lastfm_works(lastfm_key):
            return LastFM(lastfm_key), "lf:", None
        return OpenArtists(deezer), "ob:", LASTFM_PRO_NOTE + " Using MusicBrainz, ListenBrainz and Deezer instead."
    return OpenArtists(deezer), "ob:", None


# ======================================================================= Lidarr

class Lidarr:
    def __init__(self, url, key):
        if not (url and key):
            raise APIError("Lidarr isn't set up")
        self.url = url.rstrip("/")
        self.s = KeySession()
        self.s.headers.update({**UA, "X-Api-Key": key})

    def _get(self, path, **params):
        r = self.s.get(f"{self.url}/api/v1{path}", params=params, timeout=60)
        if r.status_code == 401:
            raise APIError("Lidarr rejected the API key")
        r.raise_for_status()
        return r.json()

    def options(self):
        return {"profiles": [{"id": p["id"], "name": p["name"]} for p in self._get("/qualityprofile")],
                "metadata": [{"id": p["id"], "name": p["name"]} for p in self._get("/metadataprofile")],
                "roots": [{"path": r["path"], "free": r.get("freeSpace")} for r in self._get("/rootfolder")]}

    def artist_keys(self):
        return set(self.artist_mbids())

    def artist_mbids(self):
        """{artist key: MusicBrainz id} for every artist in Lidarr."""
        return {artist_key(a.get("artistName")): a.get("foreignArtistId") for a in self._get("/artist")}

    def monitored_albums(self):
        """Monitored albums in Lidarr as [{"artist_key", "album_key", "title", "mbid"}]."""
        out = []
        for al in self._get("/album") or []:
            if not al.get("monitored"):
                continue
            aname = (al.get("artist") or {}).get("artistName") or ""
            title = al.get("title") or ""
            if aname and title:
                out.append({"artist_key": artist_key(aname), "album_key": album_key(title),
                            "title": title, "mbid": al.get("foreignAlbumId")})
        return out

    def add(self, name, mbid, quality_id, metadata_id, root, monitor="all", search=True):
        found = self._get("/artist/lookup", term=f"lidarr:{mbid}") if mbid else []
        if not found:
            found = [a for a in self._get("/artist/lookup", term=name) if artist_key(a.get("artistName")) == artist_key(name)]
        if not found:
            raise APIError(f"Lidarr couldn't find {name} on MusicBrainz")
        a = found[0]
        if a.get("id"):
            raise APIError(f"{a.get('artistName')} is already in Lidarr")
        body = {**a, "qualityProfileId": quality_id, "metadataProfileId": metadata_id, "rootFolderPath": root,
                "monitored": True, "monitorNewItems": "all" if monitor in ("all", "future") else "none",
                "addOptions": {"monitor": monitor, "searchForMissingAlbums": search}}
        return self._send("post", "/artist", body)

    def _send(self, method, path, body):
        r = self.s.request(method, f"{self.url}/api/v1{path}", json=body, timeout=60)
        if r.status_code == 401:
            raise APIError("Lidarr rejected the API key")
        if r.status_code >= 400:
            try:
                d = r.json()
                msg = d[0].get("errorMessage") if isinstance(d, list) else d.get("message")
            except Exception:
                msg = r.text[:200]
            raise APIError(f"Lidarr: {msg}")
        return r.json() if r.content else {}

    def add_album(self, artist, title, quality_id, metadata_id, root):
        """Get one album: monitor it and start a search. An artist Lidarr doesn't have yet is added with only this
        album monitored, so one liked song doesn't pull in a whole discography. Returns the album's title in Lidarr."""
        want_a, want_t = credit_keys(artist), song_key(title)
        by_artist = lambda found: [al for al in found if artist_key((al.get("artist") or {}).get("artistName")) in want_a]
        cands = by_artist(self._get("/album/lookup", term=f"{artist} {title}")) or by_artist(self._get("/album/lookup", term=title))
        al = (next((x for x in cands if album_key(x.get("title")) == album_key(title)), None)
              or next((x for x in cands if same_song(x.get("title"), title)), None))
        if not al:
            raise APIError(f"Lidarr couldn't find {title} by {artist} on MusicBrainz")
        if al.get("id"):   # Lidarr already knows this album
            self._send("put", "/album/monitor", {"albumIds": [al["id"]], "monitored": True})
            self._send("post", "/command", {"name": "AlbumSearch", "albumIds": [al["id"]]})
            return al.get("title")
        a = al.get("artist") or {}
        if not a.get("id"):
            a = {**a, "qualityProfileId": quality_id, "metadataProfileId": metadata_id, "rootFolderPath": root, "monitored": True,
                 "monitorNewItems": "none", "addOptions": {"monitor": "none", "searchForMissingAlbums": False}}
        body = {**al, "artist": a, "monitored": True, "anyReleaseOk": True, "addOptions": {"searchForNewAlbum": True}}
        if a.get("id"):
            body["artistId"] = a["id"]
        self._send("post", "/album", body)
        return al.get("title")


# ======================================================================= Jellyfin / Emby & Navidrome / Subsonic

def _iso_ts(s):
    if not s:
        return None
    try:
        from datetime import datetime
        return int(datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp())
    except Exception:
        return None


class Jellyfin:
    """Jellyfin or Emby music library client with the same interface as Plex."""

    def __init__(self, url, api_key, libraries=None, user=""):
        if not url or not api_key:
            raise APIError("Jellyfin/Emby URL and API key must be set")
        self.url = url.rstrip("/")
        self.libraries = libraries or []
        self.user = (user or "").strip()
        self._uid = None
        self.s = KeySession()
        self.s.headers.update({**UA, "Accept": "application/json", "X-Emby-Token": api_key})

    def _get(self, path, **params):
        r = self.s.get(self.url + path, params=params, timeout=90)
        if r.status_code in (401, 403):
            raise APIError("Jellyfin/Emby rejected the API key")
        r.raise_for_status()
        return r.json()

    def users(self):
        return [{"id": u.get("Id"), "name": u.get("Name") or "", "admin": bool((u.get("Policy") or {}).get("IsAdministrator"))}
                for u in (self._get("/Users") or []) if u.get("Id")]

    def user_id(self):
        if self._uid:
            return self._uid
        us = self.users()
        if not us:
            raise APIError("No users found on Jellyfin/Emby server")
        if self.user:
            want = self.user.lower()
            hit = next((u for u in us if u["id"].lower() == want or u["name"].lower() == want), None)
            if not hit:
                raise APIError(f"Couldn't find Jellyfin/Emby user '{self.user}'")
            self._uid = hit["id"]
        else:
            hit = next((u for u in us if u["admin"]), us[0])
            self._uid = hit["id"]
        return self._uid

    def all_sections(self):
        uid = self.user_id()
        out = []
        for it in (self._get(f"/Users/{uid}/Views").get("Items") or []):
            ct = (it.get("CollectionType") or "").lower()
            out.append({"key": it["Id"], "title": it.get("Name") or "", "type": "artist" if ct == "music" else ct})
        return out

    def sections(self):
        secs = [d for d in self.all_sections() if d.get("type") == "artist"]
        if self.libraries:
            wanted = {n.lower() for n in self.libraries}
            secs = [d for d in secs if d.get("title", "").lower() in wanted]
        return secs

    def _paged(self, section, item_type):
        uid = self.user_id()
        start, limit = 0, 1000
        while True:
            d = self._get(f"/Users/{uid}/Items", ParentId=section, IncludeItemTypes=item_type,
                          Recursive="true", Fields="ProviderIds,DateCreated,UserData", StartIndex=start, Limit=limit)
            items = d.get("Items") or []
            yield from items
            start += len(items)
            if not items or start >= (d.get("TotalRecordCount") or 0):
                break

    def artists(self, step=lambda *a: None):
        out, self.songs, self.comp_albums, self.comp_plays = {}, {}, [], {}
        for sec in self.sections():
            sid = sec["key"]
            step(f"Reading Jellyfin: {sec.get('title')}")
            albs_by_artist = {}
            for al in self._paged(sid, "MusicAlbum"):
                aname = al.get("AlbumArtist") or (al.get("Artists") or [""])[0]
                if not aname:
                    continue
                k = artist_key(aname)
                if not k:
                    continue
                ud = al.get("UserData") or {}
                art_id = ((al.get("AlbumArtists") or [{}])[0] or {}).get("Id") or al.get("Id")
                row = out.setdefault(k, {"key": k, "name": aname, "mbid": None, "plex_key": art_id,
                                         "thumb": None, "section": sid, "plays": 0, "tracks": 0,
                                         "albums": [], "album_rows": [], "rating": None, "last_played": None,
                                         "added_at": _iso_ts(al.get("DateCreated"))})
                title = al.get("Name") or ""
                if title and title not in row["albums"]:
                    row["albums"].append(title)
                arow = {"rk": al.get("Id"), "title": title, "year": al.get("ProductionYear"),
                        "plays": ud.get("PlayCount") or 0, "tracks": 0, "thumb": f"/Items/{al.get('Id')}/Images/Primary",
                        "added_at": _iso_ts(al.get("DateCreated"))}
                row["album_rows"].append(arow)
                albs_by_artist[al.get("Id")] = (row, arow)
                if ud.get("IsFavorite") and not row["rating"]:
                    row["rating"] = 9.0
            for t in self._paged(sid, "Audio"):
                aname = t.get("AlbumArtist") or (t.get("Artists") or [""])[0]
                if not aname:
                    continue
                k = artist_key(aname)
                if not k:
                    continue
                ud = t.get("UserData") or {}
                plays = ud.get("PlayCount") or 0
                lp = _iso_ts(ud.get("LastPlayedDate"))
                row = out.setdefault(k, {"key": k, "name": aname, "mbid": None, "plex_key": t.get("Id"),
                                         "thumb": None, "section": sid, "plays": 0, "tracks": 0,
                                         "albums": [], "album_rows": [], "rating": None, "last_played": None, "added_at": None})
                row["plays"] += plays
                row["tracks"] += 1
                if lp and (not row["last_played"] or lp > row["last_played"]):
                    row["last_played"] = lp
                if ud.get("IsFavorite") and not row["rating"]:
                    row["rating"] = 9.0
                al_hit = albs_by_artist.get(t.get("AlbumId"))
                if al_hit:
                    al_hit[1]["plays"] += plays
                    al_hit[1]["tracks"] += 1
                for sk in song_keys(t.get("Name")):
                    for ak in credit_keys(aname):
                        self.songs.setdefault(f"{ak}|{sk}", t.get("Id"))
                    if t.get("Album"):
                        self.songs.setdefault(f"album:{album_key(t['Album'])}|{sk}", t.get("Id"))
        return list(out.values())

    def machine_id(self):
        return ""   # only Plex has a machine id; an empty one keeps "Open in Plex" links hidden

    def thumb(self, path):
        # only the cover path the sync stores, so nothing stored can change which server gets the key
        if not re.fullmatch(r"/Items/[A-Za-z0-9-]{1,64}/Images/Primary", str(path or "")):
            raise APIError("Not a Jellyfin cover")
        r = self.s.get(self.url + path, timeout=15)
        r.raise_for_status()
        return r.content, r.headers.get("content-type", "image/jpeg")

    def rate(self, item_id, rating):
        uid = self.user_id()
        if rating and float(rating) >= 7:
            self.s.post(f"{self.url}/Users/{uid}/FavoriteItems/{item_id}", timeout=30).raise_for_status()
        else:
            self.s.delete(f"{self.url}/Users/{uid}/FavoriteItems/{item_id}", timeout=30).raise_for_status()


class Subsonic:
    """Navidrome / OpenSubsonic music library client with the same interface as Plex."""

    def __init__(self, url, user, password, libraries=None):
        if not (url and user and password):
            raise APIError("Navidrome/Subsonic URL, username and password must be set")
        self.url = url.rstrip("/")
        self.user, self.password = user, password
        self.libraries = libraries or []
        self.s = KeySession()
        self.s.headers.update(UA)

    def _params(self, **extra):
        salt = secrets.token_hex(6)
        tok = hashlib.md5((self.password + salt).encode("utf-8")).hexdigest()
        return {"u": self.user, "t": tok, "s": salt, "v": "1.16.1", "c": "Recordhound", "f": "json", **extra}

    def _call(self, endpoint, timeout, **params):
        # The query string carries a reusable login token, so errors never include the address
        try:
            r = self.s.get(f"{self.url}/rest/{endpoint}", params=self._params(**params), timeout=timeout)
        except requests.RequestException:
            raise APIError("Couldn't reach the Navidrome/Subsonic server") from None
        if r.status_code in (401, 403):
            raise APIError("Navidrome/Subsonic rejected the username or password")
        if not r.ok:
            raise APIError(f"Navidrome/Subsonic answered {r.status_code}")
        return r

    def _get(self, endpoint, **params):
        r = self._call(endpoint, 60, **params)
        try:
            d = r.json().get("subsonic-response") or {}
        except ValueError:
            raise APIError("Navidrome/Subsonic sent something that isn't JSON") from None
        if d.get("status") != "ok":
            err = d.get("error") or {}
            raise APIError(err.get("message") or "Subsonic rejected the request")
        return d

    def ping(self):
        return self._get("ping.view")

    def all_sections(self):
        folders = (self._get("getMusicFolders.view").get("musicFolders") or {}).get("musicFolder") or []
        return [{"key": str(f["id"]), "title": f.get("name") or "Music", "type": "artist"} for f in folders]

    def artists(self, step=lambda *a: None):
        out, self.songs, self.comp_albums, self.comp_plays = {}, {}, [], {}
        step("Reading Navidrome / Subsonic")
        idx = (self._get("getArtists.view").get("artists") or {}).get("index") or []
        art_list = [a for grp in idx for a in (grp.get("artist") or [])]
        for i, a in enumerate(art_list):
            if i % 25 == 0:
                step("Reading Navidrome / Subsonic", f"{i}/{len(art_list)}")
            name = a.get("name") or ""
            k = artist_key(name)
            if not k:
                continue
            rating = (float(a["userRating"]) * 2) if a.get("userRating") else (9.0 if a.get("starred") else None)
            row = out.setdefault(k, {"key": k, "name": name, "mbid": a.get("musicBrainzId"), "plex_key": str(a.get("id")),
                                     "thumb": a.get("coverArt"), "section": "1", "plays": 0, "tracks": 0,
                                     "albums": [], "album_rows": [], "rating": rating, "last_played": None, "added_at": None})
            try:
                det = (self._get("getArtist.view", id=a["id"]).get("artist") or {})
            except Exception:
                continue
            for al in det.get("album") or []:
                title = al.get("name") or ""
                if title and title not in row["albums"]:
                    row["albums"].append(title)
                plays = int(al.get("playCount") or 0)
                arow = {"rk": str(al.get("id")), "title": title, "year": al.get("year"),
                        "plays": plays, "tracks": int(al.get("songCount") or 0),
                        "thumb": al.get("coverArt"), "added_at": _iso_ts(al.get("created"))}
                row["album_rows"].append(arow)
                row["plays"] += plays
                row["tracks"] += arow["tracks"]
                lp = _iso_ts(al.get("played"))
                if lp and (not row["last_played"] or lp > row["last_played"]):
                    row["last_played"] = lp
                try:
                    songs = (self._get("getAlbum.view", id=al["id"]).get("album") or {}).get("song") or []
                except Exception:
                    songs = []
                for t in songs:
                    for sk in song_keys(t.get("title")):
                        for ak in credit_keys(name):
                            self.songs.setdefault(f"{ak}|{sk}", str(t.get("id")))
                        if title:
                            self.songs.setdefault(f"album:{album_key(title)}|{sk}", str(t.get("id")))
        return list(out.values())

    def machine_id(self):
        return ""

    def thumb(self, cover_id):
        r = self._call("getCoverArt.view", 15, id=cover_id, size=300)
        return r.content, r.headers.get("content-type", "image/jpeg")

    def rate(self, item_id, rating):
        stars = max(0, min(5, round(float(rating) / 2))) if rating else 0
        self._get("setRating.view", id=item_id, rating=stars)


def media_client():
    """Return the active media server client (Plex, Jellyfin/Emby, or Navidrome/Subsonic) from current config."""
    from . import config
    srv = config.MEDIA_SERVER
    if srv in ("jellyfin", "emby"):
        return Jellyfin(config.JELLYFIN_URL, config.JELLYFIN_API_KEY, config.PLEX_LIBRARIES, config.JELLYFIN_USER_ID)
    if srv == "navidrome":
        return Subsonic(config.SUBSONIC_URL, config.SUBSONIC_USER, config.SUBSONIC_PASS, config.PLEX_LIBRARIES)
    return Plex(config.PLEX_URL, config.PLEX_TOKEN, config.PLEX_LIBRARIES, config.PLEX_USER, config.PLEX_USER_PIN)
