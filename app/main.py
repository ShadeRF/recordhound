import asyncio
import hmac
import json
import logging
import math
import os
import secrets
import urllib.parse
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import re

import requests
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel

from . import __version__, auth, security, config, db, engine
from .clients import (UA, APIError, Deezer, Jellyfin, LastFM, LASTFM_PRO_NOTE, Lidarr, OpenArtists, Plex, Spotify, SpotifyNoDevice, SpotifyExpired, Subsonic, album_key, owned_track, special_release, guest_spot, artist_key, artist_source, credit_keys, media_client, original_date, release_kind, song_key, song_keys, tracks_owned as _tracks_owned, owns_every_track as _owns_every_track,
                      listenbrainz_top_artists, parse_spotify_export, parse_youtube_music, spotify_auth_url, spotify_exchange, spotify_pasted, spotify_redirect,
                      SPOTIFY_HELPER, SPOTIFY_LOOPBACK)
from .sync import Syncer, friendly_error


SERVER_NAMES = {"plex": "Plex", "jellyfin": "Jellyfin", "emby": "Emby", "navidrome": "Navidrome"}


def _media():
    """The media server picked in Settings. Plex is built here (not in clients) so tests can stand in for it."""
    if config.MEDIA_SERVER in ("jellyfin", "emby", "navidrome"):
        return media_client()
    return Plex(config.PLEX_URL, config.PLEX_TOKEN, user=config.PLEX_USER, pin=config.PLEX_USER_PIN)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
security.install_log_redaction()
log = logging.getLogger("recordhound")

STATIC = os.path.join(os.path.dirname(__file__), "static")
@asynccontextmanager
async def lifespan(_app):
    security.install_log_redaction()   # uvicorn's own log handlers exist by now
    startup()
    yield


app = FastAPI(title="Recordhound", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")
app.middleware("http")(auth.middleware)
app.middleware("http")(security.middleware)   # outermost: runs before sign-in
app.add_middleware(GZipMiddleware, minimum_size=2048)


@app.exception_handler(HTTPException)
async def _http_error(_request, exc):
    """Error messages often quote what a service said, which can include the address we called: strip keys from them."""
    detail = security.redact(exc.detail) if isinstance(exc.detail, str) else exc.detail
    return JSONResponse({"detail": detail}, status_code=exc.status_code, headers=exc.headers)


@app.exception_handler(APIError)
@app.exception_handler(requests.exceptions.RequestException)
async def _service_error(_request, exc):
    """A service (Plex, TMDB and the rest) failed somewhere a route didn't expect: say so plainly instead of a bare server error."""
    return JSONResponse({"detail": friendly_error(exc)}, status_code=502)


@app.middleware("http")
async def cache_headers(request, call_next):
    resp = await call_next(request)
    p = request.url.path
    if p.startswith("/static/") and request.url.query:
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif p.startswith("/static/"):
        resp.headers["Cache-Control"] = "public, max-age=86400"
    elif p.startswith(("/api/art/", "/api/cover/")):
        if resp.status_code in (200, 302):
            resp.headers.setdefault("Cache-Control", "public, max-age=604800")
        else:   # a picture that failed to load once should be tried again, not remembered as broken for a week
            resp.headers["Cache-Control"] = "no-store"
    elif p == "/" or p.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp



def _fast(data):
    """Send data that is already plain JSON as it is. Returning it normally makes FastAPI walk every item of a big list first."""
    return Response(json.dumps(data, separators=(",", ":"), ensure_ascii=False, allow_nan=False), media_type="application/json")


syncer = Syncer()
_rescore_timer = None
_rescore_lock = threading.Lock()


def schedule_rescore(delay=45):
    """Re-score shortly after the last hide/like/save, so there's no button to remember."""
    global _rescore_timer

    def fire():
        try:
            if syncer.state["running"]:
                schedule_rescore(30)
            elif config.configured() and db.library() and not syncer.start(full=False):
                schedule_rescore(30)   # a sync had just started: try again after it
        finally:
            db.close()   # each timer runs on its own thread, with its own database connection
    with _rescore_lock:
        if _rescore_timer:
            _rescore_timer.cancel()
        _rescore_timer = threading.Timer(delay, fire)
        _rescore_timer.daemon = True
        _rescore_timer.start()


def _scheduler():
    last_day = None
    while True:
        now = datetime.now()
        if config.SYNC_HOUR >= 0 and now.hour == config.SYNC_HOUR and last_day != now.date() and config.configured():
            if syncer.start(full=True):   # busy (a re-score is running): try again next minute
                last_day = now.date()
        time.sleep(60)


def _keep_old_spotify_redirect():
    """Spotify set up before one-click sign-in: keep the address that Spotify app knows, so Reconnect still works."""
    if config.SPOTIFY_CLIENT_ID and config.sources().get("SPOTIFY_REDIRECT_URI") == "default":
        config.save({"SPOTIFY_REDIRECT_URI": SPOTIFY_LOOPBACK})


def startup():
    db.init()
    _keep_old_spotify_redirect()
    if config.configured() and not db.get_meta("last_sync"):
        syncer.start(full=True)
    threading.Thread(target=_scheduler, daemon=True).start()


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC, "index.html"))


@app.get("/favicon.ico")
def favicon():
    return FileResponse(os.path.join(STATIC, "favicon-32.png"), media_type="image/png")


@app.get("/api/health")
def health():
    return {"ok": True, "version": __version__}


# ======================================================================= status & sync

def _lidarr_on():
    return bool(config.LIDARR_URL and config.LIDARR_API_KEY)


@app.get("/api/status")
def status():
    return {
        **syncer.state, "last_sync": db.get_meta("last_sync"), "version": __version__,
        "artists": len(db.library()), "picks": len(db.recs("new")), "unplayed": len(db.get_meta("unplayed", [])), "streamed": len(db.recs("stream")),
        "configured": config.configured(), "media_server": config.MEDIA_SERVER, "artist_source": _source_name(), "lidarr": _lidarr_on(), "lidarr_url": config.LIDARR_URL,
        "plex_url": config.PLEX_URL, "plex_machine": db.get_meta("plex_machine"),
        "spotify": bool(config.SPOTIFY_REFRESH_TOKEN), "auth": auth.enabled(), "user": config.AUTH_USERNAME,
        "spotify_play": bool(config.SPOTIFY_REFRESH_TOKEN and config.SPOTIFY_PLAY and db.get_meta("spotify_can_play") is not False),
        # False once we know the connection was made before playlists were allowed: the page asks to reconnect
        "spotify_can_playlist": db.get_meta("spotify_can_playlist") if config.SPOTIFY_REFRESH_TOKEN else None,
        "history": db.history_counts(),
    }


@app.post("/api/sync")
def sync(full: bool = True):
    if not config.configured():
        raise HTTPException(400, "Finish setup first: connect Plex in Settings.")
    return {"started": syncer.start(full=full)}


# ======================================================================= picks

def _flags(rows):
    fb, sv, lib = db.feedback(), db.saved(), db.library_map()
    for r in rows:
        f = fb.get(r["key"])
        r["feedback"] = f["action"] if f else None
        r["saved"] = r["key"] in sv
        r["owned"] = r["key"] in lib
    return rows


def _visible(kind):
    fb = db.feedback()
    return [r for r in db.recs(kind) if not (fb.get(r["key"]) and fb[r["key"]]["action"] in ("dismissed", "added", "known"))]


def _reach(r):
    """Audience size on Last.fm's scale. Without Last.fm we only have Deezer fans, which run about a
    fifth of Last.fm listeners for the same artist, so the deep/mid/known cut-offs still roughly hold."""
    if r.get("listeners") is not None:
        return r["listeners"] or 0
    return (r.get("fans") or 0) * 5


def _filter(rows, q="", tags="", exclude_tags="", tag_mode="any", seed="", pop="", sort="score"):
    inc = [engine.tag_key(t) for t in tags.split(",") if t.strip()]   # "singer/songwriter" finds "singer-songwriter" too
    exc = {engine.tag_key(t) for t in exclude_tags.split(",") if t.strip()}
    out = []
    for r in rows:
        rt = {engine.tag_key(t) for t in r.get("tags") or []}
        if inc and not (set(inc) <= rt if tag_mode == "all" else rt & set(inc)):
            continue
        if exc & rt:
            continue
        if q and q.lower() not in r["name"].lower():
            continue
        if seed and not any(b["key"] == seed for b in r.get("because") or []):
            continue
        n = _reach(r)
        if pop == "deep" and n > 150_000 or pop == "known" and n < 500_000 or pop == "mid" and not 150_000 <= n <= 1_500_000:
            continue
        out.append(r)
    if sort == "popular":
        out.sort(key=lambda r: -_reach(r))
    elif sort == "obscure":
        out.sort(key=lambda r: _reach(r))
    elif sort == "name":
        out.sort(key=lambda r: r["name"].lower())
    return out


@app.get("/api/recs")
def recs(kind: str = "new", offset: int = 0, limit: int = 60, q: str = "", tags: str = "", exclude_tags: str = "",
         tag_mode: str = "any", seed: str = "", pop: str = "", sort: str = "score", fresh: int = 0):
    rows = _filter(_visible(kind), q, tags, exclude_tags, tag_mode, seed, pop, sort)
    if fresh:   # "New for you this week"
        first, since = db.get_meta("first_seen", {}), time.time() - 7 * 86400
        rows = [r for r in rows if first.get(r["key"], 0) >= since]
    return _fast({"total": len(rows), "items": _flags([dict(r) for r in rows[offset:offset + limit]])})


@app.get("/api/tags")
def tag_facets(kind: str = "new"):
    from collections import Counter
    c, spell = Counter(), {}
    for r in _visible(kind):
        for t in {engine.tag_key(t): t for t in (r.get("tags") or [])[:6] if t not in engine.JUNK_TAGS}.items():
            c[t[0]] += 1
            spell.setdefault(t[0], Counter())[t[1]] += 1
    # spellings of one tag count together, shown the way most artists have it
    return {"tags": [{"tag": spell[k].most_common(1)[0][0], "n": n} for k, n in c.most_common(80) if n >= 3], "taste": db.get_meta("taste", [])}


@app.get("/api/home")
def home():
    new, stream = _visible("new"), _visible("stream")
    if not new and not stream:
        return _fast({"rows": []})
    rows = [{"id": "top", "title": "Top picks for you", "items": engine.varied(new, 24), "see_all": {}}]
    # this week: picks that appeared in the last seven days, releases out this week, and what's announced
    now, week = time.time(), 7 * 86400
    first = db.get_meta("first_seen", {})
    fresh = [r for r in new if first.get(r["key"], 0) >= now - week]
    today = datetime.now().date().isoformat()
    week_ago = datetime.fromtimestamp(now - week).date().isoformat()
    rel_all = (db.get_meta("releases") or {}).get("items", [])
    digest = {"new_picks": len(fresh), "releases": sum(1 for a in rel_all if week_ago <= (a.get("date") or "") <= today),
              "upcoming": sum(1 for a in rel_all if (a.get("date") or "") > today)}
    if len(fresh) >= 4:
        rows.append({"id": "fresh", "title": "New for you this week", "subtitle": "Picks that showed up in the last seven days",
                     "items": fresh[:24], "see_all": {"fresh": 1}})
    sv = db.saved()
    saved = [r for r in (db.recs_map().get(k) for k in sv) if r]
    if saved:
        rows.append({"id": "saved", "title": "Saved for later", "items": saved[:24], "see_all": {"view": "saved"}})
    rel = [a for a in (db.get_meta("releases") or {}).get("items", [])]
    if rel:
        rel = sorted(rel, key=lambda a: not a.get("cover"))   # albums with artwork first; each group keeps its date order
        rows.append({"id": "releases", "type": "albums", "title": "New from artists you love", "items": rel[:24], "see_all": {"view": "releases"}})
    # Because you play X: your most-played artists that point at several picks
    seeds = db.get_meta("seeds", {})
    index = {}
    for r in new:
        for b in r.get("because") or []:
            index.setdefault(b["key"], []).append(r)
    made = 0
    for k, s in seeds.items():
        if made >= 4:
            break
        items = index.get(k, [])
        if len(items) >= 6 and s["kind"] in ("played", "rated"):
            verb = "you play" if s["kind"] == "played" else "you love"
            rows.append({"id": f"seed:{k}", "title": f"Because {verb} {s['name']}", "items": items[:24],
                         "see_all": {"seed": k, "seed_label": f"Because {verb} {s['name']}"}})
            made += 1
    if stream:
        rows.append({"id": "stream", "title": "You stream these, but don't own them", "subtitle": "From your listening outside Plex",
                     "items": stream[:24], "see_all": {"view": "stream"}})
    gaps = _gap_groups()
    gap_albums = []
    for rnd in range(3):
        for g in gaps:
            if rnd < len(g["albums"]):
                gap_albums.append({**g["albums"][rnd], "gap": f"{g['owned']} of {g['total']} albums"})
    if len(gap_albums) >= 4:
        rows.append({"id": "gaps", "type": "albums", "title": "Albums you're missing", "subtitle": "From artists you already collect",
                     "items": gap_albums[:24], "see_all": {"view": "gaps"}})
    unplayed = _unplayed()
    if len(unplayed) >= 4:
        rows.append({"id": "unplayed", "type": "albums", "title": "In your library, never played", "subtitle": "Albums you own, ranked for you",
                     "items": [{**a, "gap": a["why"]} for a in unplayed[:24]], "see_all": {"view": "library"}})
    tag_rows = 0
    for t in db.get_meta("taste", [])[:8]:
        items = [r for r in new if t["tag"] in (r.get("tags") or [])[:5]]
        if len(items) >= 8 and tag_rows < 3:
            tag_rows += 1
            rows.append({"id": f"tag:{t['tag']}", "title": f"More {t['tag']}", "items": items[:24], "see_all": {"tags": t["tag"]}})
    deep = [r for r in new if _reach(r) < 100_000]
    if len(deep) >= 8:
        rows.append({"id": "deep", "title": "Deep cuts", "subtitle": "Strong matches with small audiences", "items": deep[:24],
                     "see_all": {"pop": "deep"}})
    for row in rows:
        if row.get("type") != "albums":
            row["items"] = _flags([dict(r) for r in row["items"]])
    return _fast({"rows": rows, "digest": digest})


def _unplayed():
    noseed = db.noseed()
    return [{**a, "cover": f"/api/cover/{a['rk']}", "date": str(a["year"]) if a.get("year") else ""}
            for a in db.get_meta("unplayed", []) if a.get("artist_key") not in noseed and (config.COMP_LIBRARY or not a.get("compilation"))]


@app.get("/api/library")
def your_library(offset: int = 0, limit: int = 120, q: str = ""):
    """Albums you own but have never played, best first."""
    rows = _unplayed()
    if q:
        ql = q.lower()
        rows = [a for a in rows if ql in (a.get("title") or "").lower() or ql in (a.get("artist") or "").lower()]
    return _fast({"total": len(rows), "all": len(_unplayed()), "items": rows[offset:offset + limit], "playlist": config.PLEX_PLAYLIST})


_album_thumbs = {"state": (None, {})}   # (the album list it was built from, rk → thumb), swapped in one step


@app.get("/api/cover/{rk}")
def cover(rk: str):
    """Album art from your media server, fetched with the server's token so the browser never sees it."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", rk):
        raise HTTPException(404, "no cover")
    albums = db.get_meta("plex_albums", [])
    gen, thumbs = _album_thumbs["state"]
    if gen is not albums:
        thumbs = {str(a.get("rk")): a.get("thumb") for a in albums}
        _album_thumbs["state"] = (albums, thumbs)
    path = thumbs.get(rk)
    if not path or not config.configured():
        raise HTTPException(404, "no cover")
    try:
        data, ctype = _media().thumb(path)
    except Exception:
        raise HTTPException(404, "no cover")
    return Response(data, media_type=ctype if ctype.startswith("image/") else "image/jpeg")


class PlaylistBody(BaseModel):
    count: int = 50


@app.post("/api/plex/playlist")
def make_playlist(body: PlaylistBody):
    """Put your top unplayed albums in a Plex playlist (replacing the one made last time)."""
    rks = [a["rk"] for a in _unplayed()[:max(1, min(body.count, 250))]]
    if not rks:
        raise HTTPException(400, "No unplayed albums yet. Run a sync first.")
    try:
        plex = Plex(config.PLEX_URL, config.PLEX_TOKEN, user=config.PLEX_USER, pin=config.PLEX_USER_PIN)
        machine = db.get_meta("plex_machine") or plex.machine_id()
        # Only ever remove the playlist Recordhound made last time, never one that just shares the name.
        mine = db.get_meta("plex_playlist_rk")
        if mine:
            old = [mine]
        elif config.PLEX_PLAYLIST == config.FIELDS["PLEX_PLAYLIST"][1]:   # made before the key was remembered
            old = plex.playlists_titled(config.PLEX_PLAYLIST)
        else:
            old = []
        new = plex.replace_playlist(config.PLEX_PLAYLIST, rks, machine, old)
        if new:
            db.set_meta("plex_playlist_rk", new)
    except Exception as e:
        raise HTTPException(502, f"Plex couldn't make the playlist: {friendly_error(e)}")
    return {"ok": True, "title": config.PLEX_PLAYLIST, "albums": len(rks)}


# ======================================================================= Liked, not owned (Spotify Liked Songs vs Plex)

LIKED_PLAYLIST = "Recordhound: Liked on Spotify"


_owned_rk = owned_track


def _release(t, links):
    """(id, linked album or None) for a liked song: the album a single ended up on, when there is one."""
    link = ((links or {}).get(t.get("id")) or {}).get("album")
    if link:
        return f"dz:{link['id']}", link
    return t.get("album_id") or f"{t.get('album')}|{t.get('album_artist')}", None


def _liked():
    """(liked songs, Plex songs). Either is None until a sync has read it."""
    return db.get_meta("spotify_liked"), db.get_meta("plex_songs")


@app.get("/api/liked")
def liked():
    tracks, songs = _liked()
    out = {"connected": bool(config.SPOTIFY_REFRESH_TOKEN), "ready": tracks is not None and songs is not None,
           "total": 0, "owned": 0, "albums": [], "hidden": 0, "playlist": LIKED_PLAYLIST}
    if not out["ready"]:
        return out
    hidden, added = set(db.get_meta("liked_hidden", [])), set(db.get_meta("liked_lidarr", []))
    links = db.get_meta("single_links") or {}
    lidarr = set(db.get_meta("lidarr_keys", []))
    lid_albs = {(a["artist_key"], a["album_key"]) for a in (db.get_meta("lidarr_albums") or [])}
    groups = {}
    for t in tracks:
        if _owned_rk(t, songs):
            out["owned"] += 1
            continue
        gid, link = _release(t, links)
        if gid in hidden or t.get("id") in hidden or (link and t.get("album_id") in hidden):   # a whole release, or just this song
            out["hidden"] += 1
            continue
        artist = t.get("album_artist") or (t.get("artists") or [""])[0]
        title = link["title"] if link else t.get("album")
        g = groups.setdefault(gid, {"id": gid, "title": title, "artist": artist, "artist_key": artist_key(artist),
                                    "cover": t.get("cover") if not link else (link.get("cover") or t.get("cover")),
                                    "year": (link or t).get("year"), "type": link["type"] if link else t.get("album_type"),
                                    "linked": bool(link),
                                    "added_at": t.get("added_at"), "songs": [], "tracks": [],
                                    "requested": gid in added or (artist_key(artist), album_key(title)) in lid_albs,
                                    "artist_in_lidarr": artist_key(artist) in lidarr})
        g["songs"].append(t.get("title"))
        g["tracks"].append({"id": t.get("id"), "title": t.get("title"), "added_at": t.get("added_at"), "single": t.get("album") if link else None})
    out["total"] = len(tracks)
    out["albums"] = sorted(groups.values(), key=lambda g: g["added_at"] or "", reverse=True)   # newest like first
    return _fast(out)


class LikedHide(BaseModel):
    id: str
    on: bool = True


@app.post("/api/liked/hide")
def liked_hide(body: LikedHide):
    hidden = set(db.get_meta("liked_hidden", []))
    hidden.add(body.id) if body.on else hidden.discard(body.id)
    db.set_meta("liked_hidden", sorted(hidden))
    return {"ok": True}


@app.post("/api/liked/unhide-all")
def liked_unhide_all():
    db.set_meta("liked_hidden", [])
    return {"ok": True}


class LikedLidarr(BaseModel):
    id: str
    quality_id: int
    metadata_id: int
    root: str


@app.post("/api/liked/lidarr")
def liked_lidarr(body: LikedLidarr):
    tracks, _ = _liked()
    links = db.get_meta("single_links") or {}
    t = next((t for t in tracks or [] if _release(t, links)[0] == body.id), None)
    if not t:
        raise HTTPException(404, "That album isn't in your liked songs any more. Refresh the page.")
    artist = t.get("album_artist") or (t.get("artists") or [""])[0]
    link = _release(t, links)[1]
    try:
        title = Lidarr(config.LIDARR_URL, config.LIDARR_API_KEY).add_album(artist, link["title"] if link else t.get("album"),
                                                                            body.quality_id, body.metadata_id, body.root)
    except Exception as e:
        raise HTTPException(502, friendly_error(e))
    added = set(db.get_meta("liked_lidarr", []))
    added.add(body.id)
    db.set_meta("liked_lidarr", sorted(added))
    last = db.get_meta("lidarr_last", {})
    db.set_meta("lidarr_last", {**last, "quality_id": body.quality_id, "metadata_id": body.metadata_id, "root": body.root})
    return {"ok": True, "title": title}


@app.post("/api/plex/liked-playlist")
def liked_playlist():
    """Your Spotify Liked Songs that you own, newest like first, as a Plex playlist (replacing the one made last time)."""
    tracks, songs = _liked()
    rks = list(dict.fromkeys(rk for rk in (_owned_rk(t, songs) for t in tracks or []) if rk)) if songs else []
    if not rks:
        raise HTTPException(400, "None of your liked songs are in Plex yet." if songs else "This works after your next sync.")
    try:
        plex = Plex(config.PLEX_URL, config.PLEX_TOKEN, user=config.PLEX_USER, pin=config.PLEX_USER_PIN)
        machine = db.get_meta("plex_machine") or plex.machine_id()
        mine = db.get_meta("plex_liked_playlist_rk")   # only ever replace the playlist made here
        new = plex.replace_playlist(LIKED_PLAYLIST, rks, machine, [mine] if mine else [])
        if new:
            db.set_meta("plex_liked_playlist_rk", new)
    except Exception as e:
        raise HTTPException(502, f"Plex couldn't make the playlist: {friendly_error(e)}")
    return {"ok": True, "title": LIKED_PLAYLIST, "songs": len(rks)}


def _gap_groups():
    """Albums you're missing, by artist, as your settings want them: studio albums, plus EPs and remix, instrumental,
    live or acoustic releases if you've asked for those. Older syncs only kept studio albums, which still works."""
    out, lib, songs = [], db.library_map(), db.get_meta("plex_songs")
    groups = (db.get_meta("gaps") or {}).get("groups", [])
    # every album's track list in one read, not two queries per album
    tracks = db.cache_get_many({f"dzalb:{a['id']}" for g in groups for a in g["albums"] if a.get("id")}, 30)
    tl = lambda a: tracks.get(f"dzalb:{a['id']}")   # noqa: E731
    for g in groups:
        owned = (lib.get(g["key"]) or {}).get("albums", [])   # checked here too, so older syncs get the newer rules
        special = lambda a: a.get("special") or special_release(a.get("title"), owned)   # noqa: E731
        keep = [a for a in g["albums"] if (a.get("type") != "ep" or config.GAPS_EPS) and (not special(a) or config.GAPS_SPECIAL)
                and not (a.get("id") and guest_spot(tl(a), g["name"]))]   # only a guest on it
        have = [a for a in keep if a.get("id") and _owns_every_track(tl(a), g["name"], a["title"], songs)]
        keep = [a for a in keep if a not in have]   # every track turned up in Plex: not missing after all
        if keep:
            out.append({**g, "albums": keep[:12], "owned": g["owned"] + len(have), "total": g["owned"] + len(have) + len(keep)})
    return out


@app.get("/api/matching-report")
def matching_report(limit: int = 150):
    """Where matching between Plex and Deezer/Spotify is shaky, from data already stored (no lookups): albums you
    nearly have, albums owned by name whose tracks don't all match, and liked songs with a close title in Plex.
    For finding matching rules that need work; open it and share the result."""
    import difflib
    songs = db.get_meta("plex_songs") or {}
    by_artist = {}
    for k in songs:
        if not k.startswith("album:"):
            a, _, s = k.partition("|")
            by_artist.setdefault(a, set()).add(s)

    def close(artist_keys, sk):
        pool = set().union(*(by_artist.get(a, set()) for a in artist_keys)) if artist_keys else set()
        return difflib.get_close_matches(sk, list(pool), n=2, cutoff=0.75)

    def closest(artist_keys, title):
        hits = []
        for sk in sorted(song_keys(title), key=len):
            hits += [h for h in close(artist_keys, sk) if h not in hits]
        return hits[:2]

    nearly, by_name = [], []
    for key, row in db.library_map().items():
        dz = db.cache_get("dz:" + key) or {}
        owned = {album_key(t) for t in row.get("albums", [])}
        for al in dz.get("albums", []):
            tracks = db.cache_get(f"dzalb:{al.get('id')}")
            if not tracks:
                continue
            have = _tracks_owned(tracks, row["name"], al.get("title"), songs)
            n, got = len(have), sum(have)
            entry = {"artist": row["name"], "album": al.get("title"), "tracks": f"{got}/{n}",
                     "unmatched": [{"title": t.get("title"), "closest_in_plex": closest(credit_keys(row["name"]), t.get("title"))}
                                   for t, h in zip(tracks, have) if not h][:8]}
            if album_key(al.get("title")) in owned and got < n:
                by_name.append(entry)
            elif n >= 3 and 0.6 <= got / n < 1:
                nearly.append(entry)
    liked_close = []
    for t in db.get_meta("spotify_liked") or []:
        if owned_track(t, songs):
            continue
        aks = set().union(*(credit_keys(c) for c in (t.get("artists") or []) + [t.get("album_artist") or ""]))
        hits = closest(aks, t.get("title"))
        if hits:
            liked_close.append({"song": t.get("title"), "artist": ", ".join(t.get("artists") or []), "closest_in_plex": hits})
    return _fast({"albums_nearly_complete": nearly[:limit], "owned_by_name_but_tracks_differ": by_name[:limit],
                  "liked_songs_with_a_close_title_in_plex": liked_close[:limit],
                  "counts": {"albums_nearly_complete": len(nearly), "owned_by_name_but_tracks_differ": len(by_name),
                             "liked_songs_with_a_close_title_in_plex": len(liked_close), "plex_song_keys": len(songs)}})


from .clients import _VERSION as _VERSION_TITLE   # noqa: E402


def _name_mismatches(limit=400):
    """Songs on albums you own whose title in Plex differs from how Deezer spells it: likely typos in your tags.
    From stored data only. [{artist, album, elsewhere, plex_key, rk}]"""
    import difflib
    songs = db.get_meta("plex_songs") or {}
    pool = {}
    for k in songs:
        if not k.startswith("album:"):
            a, _, s = k.partition("|")
            pool.setdefault(a, []).append(s)
    out = []
    for key, row in sorted(db.library_map().items(), key=lambda kv: (kv[1].get("name") or "").lower()):
        owned = {album_key(t) for t in row.get("albums", [])}
        aks = credit_keys(row["name"])
        for al in (db.cache_get("dz:" + key) or {}).get("albums", []):
            if album_key(al.get("title")) not in owned:
                continue
            for t in db.cache_get(f"dzalb:{al.get('id')}") or []:
                title, keys = t.get("title") or "", song_keys(t.get("title"))
                if _VERSION_TITLE.search(title) or any(f"{a}|{k}" in songs for a in aks for k in keys):
                    continue   # spelled the same (or a bonus version you may not have)
                main = max(keys, key=len) if keys else ""
                for a in aks:
                    close = difflib.get_close_matches(main, pool.get(a, []), n=1, cutoff=0.8)
                    if close:
                        out.append({"artist": row["name"], "album": al.get("title"), "elsewhere": title,
                                    "plex_key": close[0], "rk": songs.get(f"{a}|{close[0]}")})
                        break
                if len(out) >= limit:
                    return out
    return out


@app.get("/tools/names", response_class=HTMLResponse)
def name_check():
    """Not in the menu on purpose: a list of song titles in your Plex tags that look misspelled, to fix in Plex
    (or in the files). Compares the albums you own with how Deezer spells their tracks."""
    import html as h
    rows = _name_mismatches()
    info = {}
    if rows and config.PLEX_URL and config.PLEX_TOKEN:   # the real title and file for each, from Plex
        try:
            plex = Plex(config.PLEX_URL, config.PLEX_TOKEN, user=config.PLEX_USER, pin=config.PLEX_USER_PIN)
            rks = [r["rk"] for r in rows if r.get("rk")]
            for i in range(0, len(rks), 50):
                for m in plex._get("/library/metadata/" + ",".join(str(x) for x in rks[i:i + 50])).get("Metadata", []):
                    part = ((m.get("Media") or [{}])[0].get("Part") or [{}])[0]
                    info[str(m.get("ratingKey"))] = {"title": m.get("title"), "album": m.get("parentTitle"), "file": part.get("file")}
        except Exception as e:
            log.warning("Name check couldn't read Plex: %s", e)
    machine = db.get_meta("plex_machine")
    link = lambda rk: (f"https://app.plex.tv/desktop/#!/server/{machine}/details?key=" + urllib.parse.quote(f"/library/metadata/{rk}")) if machine and rk else ""
    body = "".join(
        f"<tr><td>{h.escape(r['artist'])}</td><td>{h.escape((info.get(str(r['rk'])) or {}).get('album') or r['album'])}</td>"
        f"<td class=p>{h.escape((info.get(str(r['rk'])) or {}).get('title') or r['plex_key'])}</td><td class=d>{h.escape(r['elsewhere'])}</td>"
        f"<td class=f>{h.escape((info.get(str(r['rk'])) or {}).get('file') or '')}</td>"
        f"<td>{'<a href=' + chr(34) + h.escape(link(r['rk'])) + chr(34) + ' target=_blank rel=noopener>Open in Plex</a>' if link(r['rk']) else ''}</td></tr>"
        for r in rows)
    page = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Name check · Recordhound</title><link rel="icon" href="/static/icon.svg" type="image/svg+xml">
<style>body{{margin:0;padding:24px;background:#0e0d0c;color:#ece6dc;font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}}
h1{{font:600 26px Georgia,serif;margin:0 0 6px}} p{{color:#9a9187;max-width:900px}} table{{border-collapse:collapse;width:100%;margin-top:16px}}
th,td{{text-align:left;padding:7px 10px;border-bottom:1px solid #2a2622;vertical-align:top}} th{{color:#9a9187;font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.06em}}
td.p{{color:#f0a693}} td.d{{color:#a7d7a0}} td.f{{color:#9a9187;font-size:12px;word-break:break-all}} a{{color:#ef6450}}</style></head><body>
<h1>Name check</h1>
<p>Songs on albums you own whose title in Plex looks different from how Deezer spells it, so Recordhound may not match them.
Fix the ones that are typos in Plex (or in the files' tags), then run a full sync. Some differences are just different spellings
of a real title; leave those as they are. {len(rows)} found{' (showing the first 400)' if len(rows) >= 400 else ''}.</p>
<table><tr><th>Artist</th><th>Album</th><th>In Plex</th><th>Deezer spells it</th><th>File</th><th></th></tr>{body}</table>
{'' if rows else '<p>Nothing found. Either your titles match, or the albums you own have not been looked up yet: open a few artists, or run a full sync.</p>'}
</body></html>"""
    return HTMLResponse(page)


@app.get("/api/gaps")
def gaps():
    g = db.get_meta("gaps") or {}
    groups = _gap_groups()
    lid_albs = {(a["artist_key"], a["album_key"]) for a in (db.get_meta("lidarr_albums") or [])}
    if lid_albs:
        groups = [{**grp, "albums": [{**al, "in_lidarr": (grp["key"], album_key(al.get("title"))) in lid_albs}
                                      for al in grp.get("albums", [])]} for grp in groups]
    return _fast({"at": g.get("at"), "groups": groups, "eps": config.GAPS_EPS, "special": config.GAPS_SPECIAL})


@app.get("/api/releases")
def releases():
    r = db.get_meta("releases") or {}
    lid_albs = {(a["artist_key"], a["album_key"]) for a in (db.get_meta("lidarr_albums") or [])}
    items = r.get("items", [])
    if lid_albs:
        items = [{**it, "in_lidarr": (it.get("artist_key"), album_key(it.get("title"))) in lid_albs} for it in items]
    return _fast({"at": r.get("at"), "items": items})


# ======================================================================= one artist

_dz = Deezer()


def _artist_data():
    """(client, cache prefix) for artist lookups: Last.fm with a working key, free sources otherwise."""
    client, prefix, _ = artist_source(config.LASTFM_API_KEY, _dz)
    return client, prefix


def _source_name():
    return db.get_meta("artist_source") or ("lastfm" if config.LASTFM_API_KEY else "open")


def _deezer(key, name, max_age=14):
    hit = db.cache_get("dz:" + key, max_age)
    if hit is None:
        try:
            hit = _dz.find_artist(name)
            if not hit.get("missing"):
                hit["albums"] = _dz.albums(hit["id"])
        except Exception as e:
            log.warning("Deezer lookup failed for %s: %s", name, e)
            return {}
        db.cache_put("dz:" + key, hit)
        db.commit()
    return hit


_liked_index = {"state": (None, frozenset())}   # (the liked list it was built from, its artist|song keys)


def _liked_keys():
    """artist|song keys of your Spotify Liked Songs. Built once per liked list, not on every track list: an artist
    page checks up to 60 albums in the background."""
    rows = db.get_meta("spotify_liked")
    ref, keys = _liked_index["state"]
    if ref is not rows:
        keys = frozenset(f"{ak}|{sk}" for t in rows or [] for sk in song_keys(t.get("title"))
                         for credit in t.get("artists") or [] for ak in credit_keys(credit))
        _liked_index["state"] = (rows, keys)
    return keys


@app.get("/api/album/{album_id}/tracks")
def album_tracks(album_id: int, name: str = "", album: str = ""):
    """A Deezer album's tracks, each marked if you own it in Plex or liked it on Spotify."""
    tracks = db.cache_get(f"dzalb:{album_id}", 30)
    if tracks is None:
        try:
            tracks = _dz.album_tracks(album_id)
        except Exception as e:
            raise HTTPException(502, f"Couldn't get the track list from Deezer: {friendly_error(e)}")
        db.cache_put(f"dzalb:{album_id}", tracks)
        db.commit()
    songs = db.get_meta("plex_songs")
    liked = _liked_keys()
    out = []
    for t, have in zip(tracks, _tracks_owned(tracks, name, album, songs)):
        keys = {f"{ak}|{sk}" for sk in song_keys(t.get("title")) for ak in credit_keys(name) | credit_keys(t.get("artist") or "")}
        out.append({**t, "owned": have, "liked": bool(keys & liked)})
    return {"tracks": out, "checked_plex": songs is not None, "all_owned": len(out) >= 2 and all(t["owned"] for t in out)}


def _every_release_group(key, mbid):
    """All of an artist's MusicBrainz albums and EPs, live albums and compilations included, for the artist
    page's tabs. Looked up the first time the page opens and kept for a month; None when unavailable."""
    hit = db.cache_get("mbrga:" + key, 30)
    if hit is None and mbid:
        try:
            hit = OpenArtists(_dz).release_groups(mbid, every=True)
            db.cache_put("mbrga:" + key, hit)
            db.commit()
        except Exception as e:
            log.warning("MusicBrainz releases for %s: %s", key, e)
    return hit


def _release_groups(key, mbid):
    """An artist's MusicBrainz albums and EPs with their first release dates. The sync keeps these for your top
    artists; anyone else is looked up once (MusicBrainz allows one request a second) and kept for a month."""
    hit = db.cache_get("mbrg:" + key, 30)
    if hit is None and mbid:
        try:
            hit = OpenArtists(_dz).release_groups(mbid)
            db.cache_put("mbrg:" + key, hit)
            db.commit()
        except Exception as e:
            log.warning("MusicBrainz albums for %s: %s", key, e)
    return hit or []


def _name_for(key, name):
    """The spelling to look an artist up by. A name passed in the address only counts when it is that artist
    (the app's own links always are): otherwise any web page could make Recordhound save someone else's photo,
    tags and similar artists under this artist for a month."""
    return name if name and artist_key(name) == key else ""


@app.get("/api/art/{key}")
def art(key: str, name: str = ""):
    """Artist photo from Deezer, looked up once and cached."""
    hit = db.cache_get("dzart:" + key, 60)
    if hit is None:
        nm = _name_for(key, name) or (db.recs_map().get(key) or db.library_map().get(key) or {}).get("name") or key
        try:
            a = _dz.find_artist(nm)
        except Exception:
            raise HTTPException(404, "no picture")
        hit = {"thumb": a.get("thumb"), "picture": a.get("picture")}
        db.cache_put("dzart:" + key, hit)
        db.commit()
    url = hit.get("thumb")
    if not url or "/artist//" in url:
        raise HTTPException(404, "no picture")
    return RedirectResponse(url, status_code=302)


@app.get("/api/artist/{key}")
def artist(key: str, name: str = ""):
    rec = db.recs_map().get(key)
    lib = db.library_map().get(key)
    hist = db.history().get(key)
    nm = _name_for(key, name) or (rec or lib or hist or {}).get("name") or key
    ad, p = _artist_data()
    info = db.cache_get(p + key, config.CACHE_DAYS)
    # Looked up before 0.14.6 under a name spelled differently ("$lave" for "LAVE"): it may be a namesake; look again once
    stale = (p == "ob:" and info and (info.get("v") or 0) < 3 and not (lib or {}).get("mbid") and nm != key
             and (info.get("name") or "").lower() != nm.lower())
    if info is None or stale:
        try:
            info = ad.artist(nm, (lib or {}).get("mbid"))
            db.cache_put(p + key, info)
            db.commit()
        except Exception as e:
            log.warning("Artist lookup failed: %s", e)
    info = info or {}
    if p == "ob:" and info.get("wikidata") and "bio_url" not in info:   # Wikipedia bio, fetched the first time it's opened
        try:
            b = ad.bio(info["wikidata"]) or {}
            info = {**info, "bio": b.get("bio") or "", "bio_url": b.get("bio_url") or ""}
            db.cache_put(p + key, info)
            db.commit()
        except Exception as e:
            log.warning("Wikipedia lookup failed: %s", e)
    dz = _deezer(key, info.get("name") or nm)
    tracks = []
    if dz.get("id"):
        tracks = db.cache_get(f"dztop:{key}", 14)
        if tracks is None:
            try:
                tracks = _dz.top_tracks(dz["id"])
                db.cache_put(f"dztop:{key}", tracks)
                db.commit()
            except Exception:
                tracks = []
    owned_albums = {album_key(t) for t in (lib or {}).get("albums", [])}
    plex_rk = {album_key(a.get("title")): a.get("rk") for a in db.get_meta("plex_albums") or [] if a.get("artist_key") == key} if lib else {}
    # An album counts as yours when every track is in Plex, however Plex files it: under another album artist
    # ("Sun City" with this artist featured), on a compilation, or under other album names.
    songs = db.get_meta("plex_songs") or {}
    has_songs = bool(songs)
    albums, seen = [], set()
    for a in dz.get("albums", []):
        ak = album_key(a["title"])
        if ak in seen or a.get("type") not in ("album", "ep"):
            continue
        seen.add(ak)
        owned = ak in owned_albums
        if not owned and has_songs:   # every track is in Plex, filed under other album names or another album artist
            owned = _owns_every_track(db.cache_get(f"dzalb:{a['id']}", 30), nm, a["title"], songs)
        albums.append({**a, "owned": owned, "plex_rk": plex_rk.get(ak)})
    mbid = info.get("mbid") or (lib or {}).get("mbid")
    every = _every_release_group(key, mbid)
    groups = [g for g in every if not g.get("secondary")] if every else _release_groups(key, mbid)
    for a in albums:
        a["date"] = original_date(a, groups)
        a["kind"] = release_kind(a["title"], a.get("type"), every)
        if a["kind"] in ("album", "ep") and guest_spot(db.cache_get(f"dzalb:{a['id']}", 30), nm):
            a["kind"] = "compilation"   # mostly other artists: they only appear on it
    albums.sort(key=lambda a: a.get("date") or "", reverse=True)
    fb = db.feedback().get(key)
    out = {
        **(rec or {}), "key": key, "name": info.get("name") or nm, "mbid": info.get("mbid") or (lib or {}).get("mbid"),
        "bio": info.get("bio") or (rec or {}).get("bio"), "url": info.get("url"), "bio_url": info.get("bio_url"),
        "tags": (rec or {}).get("tags") or [t for t, _ in info.get("tags", []) if t not in engine.JUNK_TAGS][:8],
        "listeners": info.get("listeners") or (rec or {}).get("listeners"),
        "picture": dz.get("picture"), "deezer_id": dz.get("id"), "fans": dz.get("fans") or info.get("fans"),
        "tracks": tracks or [], "albums": albums,
        "similar": [{"key": artist_key(n), "name": n, "match": m} for n, m in info.get("similar", [])[:24]],
        "owned": bool(lib), "has_songs": has_songs, "plex_key": (lib or {}).get("plex_key"), "plays": (lib or {}).get("plays"),
        "rating": (lib or {}).get("rating"), "owned_albums": len((lib or {}).get("albums", [])),
        "sources": (hist or {}).get("sources", {}), "in_lidarr": key in set(db.get_meta("lidarr_keys", [])),
        "feedback": fb["action"] if fb else None, "saved": key in db.saved(), "noseed": key in db.noseed(),
        "my_rating": (lib or {}).get("rating") or (fb or {}).get("rating"),
        "kind": "stream" if rec and not rec.get("because") and rec.get("sources") else ("new" if rec else None),
    }
    lm = db.library_map()
    for s in out["similar"]:
        s["owned"] = s["key"] in lm
    return out


# ======================================================================= search & more like this

@app.get("/api/search")
def search(q: str):
    if not q.strip():
        return {"items": []}
    ad, p = _artist_data()
    try:
        if p == "lf:":
            d = ad.call("artist.search", artist=q.strip(), limit=30) or {}
            arts = [{"name": a["name"], "listeners": int(a.get("listeners") or 0), "fans": None}
                    for a in ((d.get("results") or {}).get("artistmatches") or {}).get("artist", [])]
        else:
            arts = [{"name": a["name"], "listeners": None, "fans": a.get("fans")} for a in _dz.search_artists(q.strip(), 30)]
    except Exception as e:
        raise HTTPException(502, friendly_error(e))
    rm, seen, out = db.recs_map(), set(), []
    for a in arts:
        k = artist_key(a["name"])
        if k in seen:
            continue
        seen.add(k)
        r = rm.get(k) or {}
        out.append({"key": k, "name": a["name"], "listeners": a["listeners"], "fans": a["fans"], "score": r.get("score"),
                    "tags": r.get("tags", []), "because": r.get("because", []), "matches": r.get("matches", [])})
    return {"items": _flags(out)}


@app.get("/api/like/{key}")
def more_like(key: str, name: str = ""):
    """Artists like this one, ranked by how similar they are and how well they fit your taste."""
    base = artist(key, name)
    sims = base["similar"][:40]
    ad, p = _artist_data()
    have = {k[len(p):]: v for k, v in db.cache_get_many([p + s["key"] for s in sims], config.CACHE_DAYS).items()}
    mbids = (db.cache_get(p + key, config.CACHE_DAYS) or {}).get("similar_mbids") or {}

    def one(s):
        try:
            return s["key"], ad.artist(s["name"], mbids.get(s["key"]))
        except Exception:
            return s["key"], None
    with ThreadPoolExecutor(max_workers=max(1, config.API_WORKERS)) as ex:
        for k, info in ex.map(one, [s for s in sims if s["key"] not in have]):
            if info:
                have[k] = info
                db.cache_put(p + k, info)
                db.commit()   # straight away, so a sync running at the same time isn't locked out
    taste = {t["tag"]: t["w"] for t in db.get_meta("taste", [])}
    seeds = db.get_meta("seeds", {})
    idf = engine.build_idf(list(have.values()))
    out = []
    for i, s in enumerate(sims):
        info = have.get(s["key"]) or {}
        v = engine.tag_vec(info, idf)
        fit = sum(taste.get(t, 0) * x for t, x in v.items())
        r = {"key": s["key"], "name": info.get("name") or s["name"], "listeners": info.get("listeners"), "fans": info.get("fans"),
             "tags": [t for t, _ in info.get("tags", []) if t not in engine.JUNK_TAGS][:8],
             "score": round(0.6 * s["match"] + 0.4 * min(1.0, fit * 1.5), 4), "because": [], "matches": [],
             "known": s["key"] in seeds}
        out.append(r)
    out.sort(key=lambda r: -r["score"])
    return {"name": base["name"], "picture": base.get("picture"), "items": _flags(out)}


# ======================================================================= feedback, saved, don't-learn

# ======================================================================= Rate

def _known_info(key):
    """Whatever we already have on an artist (no lookups): saved artist data, or the pick itself."""
    return db.cache_get("lf:" + key) or db.cache_get("ob:" + key) or {}


@app.get("/api/rate/queue")
def rate_queue(mode: str = "library", limit: int = 40, skip: str = ""):
    """library: artists you play in Plex but haven't rated, most played first.
    picks: your top new picks, in case you already know some of them."""
    skip_keys = {x for x in skip.split("\n") if x}   # one per line: an artist key can contain a comma
    fb, noseed = db.feedback(), db.noseed()
    if mode == "picks":
        rows = [r for r in _visible("new") if r["key"] not in skip_keys]
        return _fast({"items": [{k: r.get(k) for k in ("key", "name", "tags", "because", "score", "listeners", "fans", "bio")}
                                for r in rows[:limit]], "remaining": len(rows)})
    todo = [r for r in db.library() if not r.get("rating") and r["key"] not in noseed and r["key"] not in fb
            and ((r.get("plays") or 0) > 0 or r.get("last_played"))]
    todo.sort(key=lambda r: (-(r.get("plays") or 0), -(r.get("last_played") or 0)))
    remaining = len(todo)
    todo = [r for r in todo if r["key"] not in skip_keys][:limit]
    covers, wanted = {}, {r["key"] for r in todo}
    for a in db.get_meta("plex_albums", []):
        if a.get("artist_key") in wanted and a.get("rk"):
            covers.setdefault(a["artist_key"], []).append(a)
    out = []
    for r in todo:
        info = _known_info(r["key"])
        albums = sorted(covers.get(r["key"], []), key=lambda a: -(a.get("plays") or 0))[:4]
        out.append({"key": r["key"], "name": r["name"], "plays": r.get("plays") or 0, "last_played": r.get("last_played"),
                    "owned_albums": len(r.get("albums") or []),
                    "covers": [{"cover": f"/api/cover/{a['rk']}", "title": a.get("title")} for a in albums],
                    "tags": [t for t, _ in info.get("tags", []) if t not in engine.JUNK_TAGS][:6]})
    return _fast({"items": out, "remaining": remaining})


class RateBody(BaseModel):
    key: str
    name: str = ""
    rating: float | None = None   # 1-10 (stars x2); None = "I know them", no rating


@app.post("/api/rate")
def rate(body: RateBody):
    """An artist in your library: the rating goes to Plex. Anyone else: remembered here, and they stop being suggested."""
    if body.rating is not None and not 1 <= body.rating <= 10:
        raise HTTPException(400, "Ratings go from half a star to five stars")
    lib = db.library_map().get(body.key)
    if lib and lib.get("plex_key"):
        if body.rating is None:
            raise HTTPException(400, "Pick a rating")
        try:
            _media().rate(lib["plex_key"], body.rating)
        except Exception as e:
            raise HTTPException(502, f"Couldn't save the rating to {SERVER_NAMES.get(config.MEDIA_SERVER, 'your media server')}: {friendly_error(e)}")
        db.set_library_rating(body.key, body.rating)
        saved_to = "plex"
    else:
        db.set_feedback(body.key, "known", body.name or (lib or {}).get("name") or body.key, body.rating)
        saved_to = "recordhound"
    schedule_rescore(90)   # rating sessions come in bursts
    return {"ok": True, "saved_to": saved_to}


class Act(BaseModel):
    key: str
    name: str = ""
    action: str = "dismissed"   # dismissed | liked | known
    on: bool = True


@app.post("/api/feedback")
def feedback(body: Act):
    if body.action not in ("dismissed", "liked", "known", "added"):
        raise HTTPException(400, "unknown action")
    db.set_feedback(body.key, body.action, body.name)
    schedule_rescore()
    return {"ok": True}


@app.delete("/api/feedback/{key}")
def feedback_undo(key: str):
    db.clear_feedback(key)
    schedule_rescore()
    return {"ok": True}


@app.get("/api/feedback")
def feedback_list():
    return {"items": [{"key": k, **v} for k, v in db.feedback().items()]}


@app.post("/api/saved")
def saved_set(body: Act):
    db.set_saved(body.key, body.name, body.on)
    return {"ok": True, "saved": body.on}


@app.get("/api/saved")
def saved_list():
    rm = db.recs_map()
    out = []
    for k, v in db.saved().items():
        out.append({**(rm.get(k) or {"key": k, "name": v["name"], "tags": [], "because": [], "matches": []}), "added": v["at"]})
    return {"items": _flags(out)}


@app.post("/api/noseed")
def noseed_set(body: Act):
    db.set_noseed(body.key, body.name, body.on)
    schedule_rescore()
    return {"ok": True}


@app.get("/api/noseed")
def noseed_list():
    return {"items": [{"key": k, "name": v["name"]} for k, v in db.noseed().items()]}


@app.get("/api/noseed/genres")
def noseed_genres():
    """Tags on the artists you own, most common first, for "Genres to leave out". Only what the last sync stored.
    Counts each artist's top tags: those are the ones that leave an artist out (Syncer.compute)."""
    from collections import Counter
    p = "lf:" if _source_name() == "lastfm" else "ob:"
    c, spell = Counter(), {}
    for info in db.cache_get_many([p + r["key"] for r in db.library()]).values():
        top = [t for t, _ in (info or {}).get("tags", []) if t not in engine.JUNK_TAGS][:engine.NOSEED_TAG_DEPTH]
        for k, t in {engine.tag_key(t): t for t in top}.items():
            c[k] += 1
            spell.setdefault(k, Counter())[t] += 1
    # spellings of one tag count together, shown the way most artists have it (like the Genres filter)
    return {"genres": [{"tag": spell[k].most_common(1)[0][0], "n": n} for k, n in c.most_common(150)]}


@app.get("/api/plex/sections")
def plex_sections():
    return {"sections": [{"key": k, **v} for k, v in db.get_meta("plex_sections", {}).items() if v.get("type") == "artist"]}


# ======================================================================= Lidarr

@app.get("/api/lidarr/options")
def lidarr_options():
    try:
        return Lidarr(config.LIDARR_URL, config.LIDARR_API_KEY).options()
    except Exception as e:
        raise HTTPException(502, friendly_error(e))


class LidarrAdd(BaseModel):
    key: str
    name: str
    mbid: str | None = None
    quality_id: int
    metadata_id: int
    root: str
    monitor: str = "all"
    search: bool = True


@app.post("/api/lidarr/add")
def lidarr_add(body: LidarrAdd):
    try:
        Lidarr(config.LIDARR_URL, config.LIDARR_API_KEY).add(body.name, body.mbid, body.quality_id, body.metadata_id,
                                                             body.root, body.monitor, body.search)
    except Exception as e:
        raise HTTPException(502, friendly_error(e))
    keys = set(db.get_meta("lidarr_keys", []))
    keys.add(body.key)
    db.set_meta("lidarr_keys", sorted(keys))
    db.set_feedback(body.key, "added", body.name)
    db.set_meta("lidarr_last", {"quality_id": body.quality_id, "metadata_id": body.metadata_id, "root": body.root, "monitor": body.monitor})
    return {"ok": True}


class LidarrAlbum(BaseModel):
    artist: str
    title: str
    quality_id: int
    metadata_id: int
    root: str


@app.post("/api/lidarr/album")
def lidarr_album(body: LidarrAlbum):
    """One album from an artist's page: only that album is monitored and searched."""
    try:
        title = Lidarr(config.LIDARR_URL, config.LIDARR_API_KEY).add_album(body.artist, body.title, body.quality_id, body.metadata_id, body.root)
    except Exception as e:
        raise HTTPException(502, friendly_error(e))
    db.set_meta("lidarr_last", {**db.get_meta("lidarr_last", {}), "quality_id": body.quality_id, "metadata_id": body.metadata_id, "root": body.root})
    return {"ok": True, "title": title}


@app.get("/api/lidarr/last")
def lidarr_last():
    return db.get_meta("lidarr_last", {})


# ======================================================================= Spotify

_sp = {"client": None, "at": 0, "token": None}


def _spotify_client():
    """A signed-in Spotify client, reused for 50 minutes (Spotify's access tokens last an hour)."""
    if _sp["client"] and _sp["token"] == config.SPOTIFY_REFRESH_TOKEN and time.time() - _sp["at"] < 3000:
        return _sp["client"]
    sp = Spotify(config.SPOTIFY_CLIENT_ID, config.SPOTIFY_REFRESH_TOKEN, lambda t: config.save({"SPOTIFY_REFRESH_TOKEN": t}))
    db.set_meta("spotify_can_play", sp.can_play())
    db.set_meta("spotify_can_playlist", sp.can_playlist())
    _sp.update(client=sp, at=time.time(), token=config.SPOTIFY_REFRESH_TOKEN)
    return sp


def _with_spotify(act):
    """act(client). When Spotify has ended the saved access token early, get a fresh one and try once more,
    instead of failing until the 50 minutes are up."""
    try:
        return act(_spotify_client())
    except SpotifyExpired:
        _sp["client"] = None
        return act(_spotify_client())


class SpotifyPlay(BaseModel):
    kind: str
    id: str
    on: str = "computer"   # what you're using Recordhound on: "computer" or "phone"


@app.post("/api/spotify/play")
def spotify_play(body: SpotifyPlay):
    """Start a song or album in your Spotify app. When that isn't possible, says why, and the page opens the app instead."""
    if body.kind not in ("track", "album") or not (len(body.id) == 22 and body.id.isalnum()):
        raise HTTPException(400, "That isn't a Spotify song or album")
    if not config.SPOTIFY_REFRESH_TOKEN:
        return {"ok": False, "reason": "not_connected"}
    try:
        if not _spotify_client().can_play():
            return {"ok": False, "reason": "reconnect"}
        return {"ok": True, "device": _with_spotify(lambda sp: sp.play(body.kind, body.id, body.on))}
    except SpotifyNoDevice:
        return {"ok": False, "reason": "no_device"}
    except Exception as e:
        return {"ok": False, "reason": "error", "message": friendly_error(e)}


class SpotifyFind(BaseModel):
    kind: str = "track"
    title: str
    artist: str
    isrc: str | None = None
    on: str = "computer"


@app.post("/api/spotify/play-match")
def spotify_play_match(body: SpotifyFind):
    """Play a song or album found by name (from Deezer: artist pages and album panels) in your Spotify app."""
    if body.kind not in ("track", "album"):
        raise HTTPException(400, "That isn't a song or album")
    if not config.SPOTIFY_REFRESH_TOKEN:
        return {"ok": False, "reason": "not_connected"}
    key = f"spfind:{body.kind}:" + (body.isrc or f"{artist_key(body.artist)}|{song_key(body.title) if body.kind == 'track' else album_key(body.title)}")
    try:
        if not _spotify_client().can_play():
            return {"ok": False, "reason": "reconnect"}
        hit = db.cache_get(key, 60)
        if hit is None or (not hit.get("id") and db.cache_get(key, 7) is None):   # misses are tried again after a week
            hit = {"id": _with_spotify(lambda sp: sp.find(body.kind, body.title, body.artist, body.isrc))}
            db.cache_put(key, hit)
            db.commit()
        if not hit["id"]:
            return {"ok": False, "reason": "not_found"}
        return {"ok": True, "device": _with_spotify(lambda sp: sp.play(body.kind, hit["id"], body.on))}
    except SpotifyNoDevice:   # the page opens the app on it instead
        return {"ok": False, "reason": "no_device", "id": hit["id"]}
    except Exception as e:
        return {"ok": False, "reason": "error", "message": friendly_error(e)}


class SpotifyStart(BaseModel):
    back: str = ""   # this page's address, so the helper page knows where to send you back to


SPOTIFY_ATTEMPT_MINUTES = 30


@app.post("/api/spotify/start")
def spotify_start(body: SpotifyStart | None = None):
    if not config.SPOTIFY_CLIENT_ID:
        raise HTTPException(400, "Save your Spotify Client ID first")
    redirect = spotify_redirect(config.SPOTIFY_REDIRECT_URI)
    if urllib.parse.urlparse(redirect).scheme not in ("http", "https"):
        raise HTTPException(400, "The Spotify redirect address in Settings needs to start with https:// or http://")
    state = secrets.token_urlsafe(24)
    url, verifier = spotify_auth_url(config.SPOTIFY_CLIENT_ID, redirect, state)
    db.set_meta("spotify_auth", {"state": state, "verifier": verifier, "redirect": redirect, "at": int(time.time())})
    if redirect != SPOTIFY_HELPER:
        return {"url": url, "redirect": redirect, "helper": False}
    back = urllib.parse.urlparse((body.back if body else "") or "")
    if back.scheme not in ("http", "https") or not back.netloc or "@" in back.netloc:
        raise HTTPException(400, "Couldn't tell this page's address. Reload Settings and try again.")
    back_url = urllib.parse.urlunparse((back.scheme, back.netloc, back.path if back.path.endswith("/") else back.path + "/", "", "", ""))
    return {"url": SPOTIFY_HELPER + "#" + urllib.parse.urlencode({"go": url, "back": back_url}), "redirect": redirect, "helper": True}


def _spotify_attempt(state):
    """The sign-in this server started, if state matches it and it isn't too old. Used once."""
    a = db.get_meta("spotify_auth") or {}
    if not a.get("state") or not state or not secrets.compare_digest(str(state).encode(), str(a["state"]).encode()):
        return None
    if time.time() - a.get("at", 0) > SPOTIFY_ATTEMPT_MINUTES * 60:
        return None
    db.set_meta("spotify_auth", None)
    return a


def _spotify_read(token):
    """First read of a newly connected account. Connected either way: the next sync reads it if this fails."""
    try:
        rows = Spotify(config.SPOTIFY_CLIENT_ID, token, lambda t: config.save({"SPOTIFY_REFRESH_TOKEN": t})).history()
        db.replace_history("spotify", rows)
    except Exception as e:
        log.warning("Spotify connected, but reading it failed: %s", e)
        rows = []
    schedule_rescore(5)
    return rows


def _spotify_connect(code, attempt):
    token = spotify_exchange(config.SPOTIFY_CLIENT_ID, code, attempt["verifier"], attempt["redirect"])
    config.save({"SPOTIFY_REFRESH_TOKEN": token, "SPOTIFY_CONNECTED_AT": int(time.time())})
    db.set_meta("spotify_error", None)
    db.set_meta("spotify_can_play", None)   # known again the next time it signs in
    db.set_meta("spotify_can_playlist", None)
    return token


@app.get("/callback")
def spotify_callback(code: str = "", state: str = "", error: str = ""):
    """Where Spotify (through the helper page, or directly) sends you after you approve. Goes back to Settings."""
    def back(result):   # relative, so it works behind a reverse proxy on a sub-path too
        return RedirectResponse(f"./?spotify={result}#/settings", status_code=303)
    attempt = _spotify_attempt(state)
    if attempt is None:
        return back("expired")
    if error:
        return back("denied")
    try:
        token = _spotify_connect(code, attempt)
    except Exception as e:
        db.set_meta("spotify_error", friendly_error(e))
        return back("failed")

    def read():   # a big account takes a while to page through; don't keep you waiting on a blank page
        try:
            _spotify_read(token)
        finally:
            db.close()
    threading.Thread(target=read, daemon=True).start()
    return back("connected")


class Pasted(BaseModel):
    url: str


@app.post("/api/spotify/finish")
def spotify_finish(body: Pasted):
    """The copy-and-paste way: the address the browser landed on after approving."""
    try:
        code, state = spotify_pasted(body.url)
        a = db.get_meta("spotify_auth") or {}
        attempt = _spotify_attempt(state or a.get("state"))
        if attempt is None:
            raise APIError("That sign-in is too old or came from another attempt. Click Connect Spotify again.")
        rows = _spotify_read(_spotify_connect(code, attempt))
    except Exception as e:
        raise HTTPException(400, friendly_error(e))
    return {"ok": True, "artists": len(rows)}


@app.post("/api/spotify/disconnect")
def spotify_disconnect():
    config.save({"SPOTIFY_REFRESH_TOKEN": "", "SPOTIFY_CONNECTED_AT": 0, "SPOTIFY_PLAYLIST_ID": ""})
    db.replace_history("spotify", [])
    db.set_meta("spotify_liked", None)
    schedule_rescore(5)
    return {"ok": True}


# History uploads: an export is tens of megabytes; this leaves plenty of room without letting one upload use up
# the container's memory.
UPLOAD_LIMIT = 200 * 1024 * 1024


@app.post("/api/import/spotify-export")
async def spotify_export(request: Request):
    data = await security.read_upload(request, UPLOAD_LIMIT, "That file is too big for a Spotify history download. "
                                      "Upload the .zip Spotify emailed you.")
    try:
        rows = await asyncio.to_thread(parse_spotify_export, data)   # unpacking takes a while: keep the app answering
    except APIError as e:
        raise HTTPException(400, str(e))
    except Exception:
        raise HTTPException(400, "Couldn't read that file. Upload the .zip Spotify emailed you.")
    db.replace_history("spotify_export", rows)
    db.set_meta("spotify_export_at", int(time.time()))
    db.set_meta("spotify_export_v", 2)   # 2: counted by listening time. Older uploads counted every play of 30 s or more.
    schedule_rescore(5)
    return {"ok": True, "artists": len(rows), "plays": round(sum(r["plays"] for r in rows))}


@app.post("/api/import/youtube-music")
async def youtube_music_import(request: Request):
    data = await security.read_upload(request, UPLOAD_LIMIT, "That file is too big. In Google Takeout, choose only YouTube history.")
    try:
        rows = await asyncio.to_thread(parse_youtube_music, data)
    except APIError as e:
        raise HTTPException(400, str(e))
    except Exception:
        raise HTTPException(400, "Couldn't read that file. Upload the zip from Google Takeout, or watch-history.json or .html from it.")
    db.replace_history("youtube_music", rows)
    db.set_meta("youtube_music_at", int(time.time()))
    schedule_rescore(5)
    return {"ok": True, "artists": len(rows), "plays": round(sum(r["plays"] for r in rows))}


@app.delete("/api/import/youtube-music")
def youtube_music_remove():
    db.replace_history("youtube_music", [])
    db.set_meta("youtube_music_at", None)
    schedule_rescore(5)
    return {"ok": True}


# ======================================================================= settings

@app.get("/api/settings")
def get_settings():
    return {"values": config.public(), "sources": config.sources(), "configured": config.configured(),
            "stats": {**db.stats(), "last_sync": db.get_meta("last_sync"), "spotify_export_at": db.get_meta("spotify_export_at"),
                      "youtube_music_at": db.get_meta("youtube_music_at"),
                      "spotify_export_old": bool(db.get_meta("spotify_export_at") and not db.get_meta("spotify_export_v"))},
            "spotify_redirect": spotify_redirect(config.SPOTIFY_REDIRECT_URI), "spotify_helper": SPOTIFY_HELPER,
            "spotify_loopback": SPOTIFY_LOOPBACK, "spotify_error": db.get_meta("spotify_error"),
            "spotify_can_play": db.get_meta("spotify_can_play"), "spotify_can_playlist": db.get_meta("spotify_can_playlist")}


def _resolve(values):
    return {n: config.coerce(n, values[n]) if n in values and not config.is_masked(values[n]) else getattr(config, n)
            for n in config.FIELDS}


@app.put("/api/settings")
def put_settings(values: dict):
    _guard_secrets(values)
    updates = {k: v for k, v in values.items() if k in config.FIELDS and not config.is_masked(v)
               and not k.startswith(("AUTH_", "SPOTIFY_REFRESH", "SPOTIFY_CONNECTED"))}
    try:
        changed = config.save(updates)
    except ValueError as e:
        raise HTTPException(400, f"Invalid value: {e}")
    if set(changed) & {"OWNED_WEIGHT", "RECENT_WEIGHT", "MIN_PLAYS", "MIN_LISTENERS", "MIN_FANS", "NOSEED_LIBRARIES", "NOSEED_TAGS", "SEED_ARTISTS", "CANDIDATE_POOL", "MAX_RECS", "COMP_TASTE"}:
        schedule_rescore(5)
    return {"changed": changed, **get_settings()}


@app.post("/api/settings/adopt-env")
def adopt_env():
    src = config.sources()
    config.save({k: getattr(config, k) for k, v in src.items() if v == "env" and not k.startswith("AUTH_")})
    return get_settings()


SECRET_PAIRS = (("PLEX_URL", "PLEX_TOKEN"), ("JELLYFIN_URL", "JELLYFIN_API_KEY"), ("SUBSONIC_URL", "SUBSONIC_PASS"), ("LIDARR_URL", "LIDARR_API_KEY"),)


def _guard_secrets(values):
    bad = security.secret_host_guard(values, {k: getattr(config, k) for k in config.FIELDS}, SECRET_PAIRS)
    if bad:
        what = bad[1].replace("_", " ").title().replace("Api", "API")
        raise HTTPException(400, f"You changed the address, so enter the {what} again. Saved keys are only sent to the address they were saved with.")


def _short_version(v):
    """Plex reports "1.41.0.8992-f63ef7c4a"; people know it as 1.41.0."""
    return ".".join(str(v).split("-")[0].split(".")[:3])


def _home_users(plex):
    """Plex Home users, for picking whose taste to use. Optional: a server without Plex Home, a token that isn't the
    owner's, or plex.tv being unreachable just means an empty list, never a failed connection test."""
    try:
        return plex.home_users()
    except Exception as e:
        log.info("Plex Home users unavailable: %s", security.redact(e))
        return []


@app.post("/api/settings/test/{service}")
def test_service(service: str, values: dict):
    _guard_secrets(values)
    v = _resolve(values)
    try:
        if service == "plex":
            if not v["PLEX_URL"] or not v["PLEX_TOKEN"]:
                raise APIError("Enter the Plex URL and token")
            plex = Plex(v["PLEX_URL"], v["PLEX_TOKEN"], user=v["PLEX_USER"], pin=v["PLEX_USER_PIN"])
            info = plex._get("/")
            libs = [{"title": d.get("title"), "type": d.get("type")} for d in plex.all_sections() if d.get("type") == "artist"]
            users = _home_users(plex)
            who = f"Connected to {info.get('friendlyName') or 'Plex'}{' v' + _short_version(info['version']) if info.get('version') else ''}"
            if not libs:
                return {"ok": False, "message": f"{who} · no music libraries", "users": users}
            return {"ok": True, "message": f"{who} · {len(libs)} music librar{'y' if len(libs) == 1 else 'ies'}", "libraries": libs, "users": users}
        if service == "jellyfin":
            if not v["JELLYFIN_URL"] or not v["JELLYFIN_API_KEY"]:
                raise APIError("Enter the Jellyfin/Emby URL and API key")
            jf = Jellyfin(v["JELLYFIN_URL"], v["JELLYFIN_API_KEY"], user=v["JELLYFIN_USER_ID"])
            info = jf._get("/System/Info")
            libs = [{"title": d["title"], "type": d["type"]} for d in jf.all_sections() if d.get("type") == "artist"]
            return {"ok": bool(libs), "message": f"Connected to {info.get('ServerName', 'Jellyfin')} v{info.get('Version', '?')} · {len(libs)} music librar{'y' if len(libs) == 1 else 'ies'}",
                    "libraries": libs}
        if service == "navidrome":
            if not (v["SUBSONIC_URL"] and v["SUBSONIC_USER"] and v["SUBSONIC_PASS"]):
                raise APIError("Enter the Navidrome/Subsonic URL, username and password")
            sub = Subsonic(v["SUBSONIC_URL"], v["SUBSONIC_USER"], v["SUBSONIC_PASS"])
            p = sub.ping()
            libs = [{"title": d["title"], "type": "artist"} for d in sub.all_sections()]
            return {"ok": True, "message": f"Connected to {p.get('type') or 'Subsonic'} {p.get('serverVersion') or p.get('version') or ''} · {len(libs)} folder{'s' if len(libs) != 1 else ''}",
                    "libraries": libs}
        if service == "lastfm":
            if not v["LASTFM_API_KEY"]:
                if v["LASTFM_USERNAME"]:
                    raise APIError("Reading your scrobbles needs a Last.fm API key, and from December 1, 2026 the key's account needs Last.fm Pro")
                return {"ok": True, "message": "No key: artist data comes from MusicBrainz, ListenBrainz and Deezer"}
            lf = LastFM(v["LASTFM_API_KEY"])
            try:
                lf.call("artist.getInfo", artist="Radiohead")
            except APIError as e:
                if "API key" in str(e):
                    return {"ok": False, "message": LASTFM_PRO_NOTE + " Clear the key to use free sources instead."}
                raise
            msg = "Connected to Last.fm · key works"
            if v["LASTFM_USERNAME"]:
                u = lf.call("user.getInfo", user=v["LASTFM_USERNAME"])
                if not u:
                    return {"ok": False, "message": f"Key works, but there's no Last.fm user '{v['LASTFM_USERNAME']}'"}
                msg = f"Connected to Last.fm · {int(u['user'].get('playcount') or 0):,} scrobbles for {u['user']['name']}"
            return {"ok": True, "message": msg}
        if service == "listenbrainz":
            if not v["LISTENBRAINZ_USERNAME"]:
                raise APIError("Enter your ListenBrainz username")
            rows = listenbrainz_top_artists(v["LISTENBRAINZ_USERNAME"], 5)
            return {"ok": True, "message": f"Connected to ListenBrainz · found {v['LISTENBRAINZ_USERNAME']}" + ("" if rows else " (ListenBrainz hasn't calculated your stats yet)")}
        if service == "lidarr":
            if not v["LIDARR_URL"] or not v["LIDARR_API_KEY"]:
                raise APIError("Enter the Lidarr URL and API key")
            r = security.KeySession().get(v["LIDARR_URL"] + "/api/v1/system/status", headers={**UA, "X-Api-Key": v["LIDARR_API_KEY"]}, timeout=10)
            if r.status_code in (401, 403):
                raise APIError("Lidarr rejected the API key")
            r.raise_for_status()
            o = Lidarr(v["LIDARR_URL"], v["LIDARR_API_KEY"]).options()
            n = lambda k, w: f"{k} {w}{'' if k == 1 else 's'}"   # noqa: E731
            ver = r.json().get("version")
            return {"ok": True, "message": f"Connected to Lidarr{' v' + ver if ver else ''} · {n(len(o['profiles']), 'quality profile')}, {n(len(o['roots']), 'root folder')}"}
        if service == "spotify":
            Spotify(v["SPOTIFY_CLIENT_ID"], config.SPOTIFY_REFRESH_TOKEN,
                    lambda t: config.save({"SPOTIFY_REFRESH_TOKEN": t}))._get("/me")
            return {"ok": True, "message": "Connected to Spotify"}
        if service == "notify":
            from . import notify
            if not (v["NOTIFY_URL"] or (v["NOTIFY_PUSHOVER_TOKEN"] and v["NOTIFY_PUSHOVER_USER"])):
                raise APIError("Enter a Discord, ntfy or webhook URL, or Pushover keys")
            sent = notify.send("Test alert", ["Recordhound alerts are working."],
                               url=v["NOTIFY_URL"], pushover_token=v["NOTIFY_PUSHOVER_TOKEN"],
                               pushover_user=v["NOTIFY_PUSHOVER_USER"])
            return {"ok": True, "message": f"Sent a test alert to {', '.join(sent)}"}
        raise HTTPException(404, "unknown service")
    except HTTPException:
        raise
    except Exception as e:
        return {"ok": False, "message": friendly_error(e)}


@app.post("/api/maintenance/{action}")
def maintenance(action: str):
    c = db.conn()
    if action == "clear-feedback":
        c.execute("DELETE FROM feedback")
        c.commit()
        db.bump()
        schedule_rescore(5)
    elif action == "clear-cache":
        if syncer.state["running"]:
            raise HTTPException(409, "Wait for the current sync to finish")
        c.execute("DELETE FROM cache")
        c.commit()
        db.bump()
    else:
        raise HTTPException(404, "unknown action")
    return {"ok": True}


# ======================================================================= auth

@app.get("/login")
def login_page():
    return auth.login_page()


class LoginBody(BaseModel):
    username: str
    password: str


@app.post("/api/login")
async def login(body: LoginBody, request: Request, response: Response):
    if not auth.enabled():
        return {"ok": True}
    if security.queue_full():   # turned away before counting, so it never counts against you
        raise HTTPException(429, "Too many sign-in attempts right now. Try again in a minute.")
    ip = security.client_ip(request)
    if not security.login_attempt(ip):   # counted before checking, so many at once can't all get a try
        raise HTTPException(429, "Too many wrong passwords. Wait 15 minutes and try again.")
    # the password is always checked, even for a wrong username, so the time taken doesn't reveal the username
    right = await security.check_login(body.password)
    if not (right and hmac.compare_digest(body.username.encode(), config.AUTH_USERNAME.encode())):
        await asyncio.sleep(1)   # slows guessing without holding up the rest of the app
        raise HTTPException(401, "Wrong username or password")
    security.login_ok(ip)
    auth.set_cookie(response, request, body.username)
    return {"ok": True}


@app.post("/api/logout")
def logout(request: Request, response: Response):
    auth.sign_out(request.cookies.get(auth.COOKIE, ""))   # a copy of the cookie stops working too
    response.delete_cookie(auth.COOKIE)
    return {"ok": True}


class AuthBody(BaseModel):
    username: str = ""
    password: str = ""
    current_password: str = ""
    enabled: bool = True


@app.post("/api/auth")
async def set_auth(body: AuthBody, request: Request, response: Response):
    """Turn sign-in on (with a new username/password), change it, or turn it off. Once it's on, any change needs the
    current password, so someone using a signed-in browser (or a page acting through it) can't take the app over.
    The current password gets the same limits as signing in, plus one for the account whatever address is claimed."""
    if auth.enabled():
        if security.queue_full():   # turned away before counting, so it never counts against you
            raise HTTPException(429, "Too many sign-in attempts right now. Try again in a minute.")
        ip = security.client_ip(request)
        allowed, slow = security.change_attempt(ip)
        if not allowed:
            raise HTTPException(429, "Too many wrong passwords. Wait 15 minutes and try again.")
        if not await security.check_login(body.current_password, slow=slow):
            await asyncio.sleep(1)
            raise HTTPException(403, "Enter your current password to change sign-in")
        security.change_ok(ip)
    if not body.enabled:
        await run_in_threadpool(config.save, {"AUTH_USERNAME": "", "AUTH_PASSWORD_HASH": ""})
        return {"ok": True, "auth": False}
    if not body.username.strip() or len(body.password) < 8:
        raise HTTPException(400, "Pick a username and a password of at least 8 characters")
    hashed = await run_in_threadpool(auth.hash_password, body.password)
    await run_in_threadpool(config.save, {"AUTH_USERNAME": body.username.strip(), "AUTH_PASSWORD_HASH": hashed})
    auth.set_cookie(response, request, body.username.strip())
    return {"ok": True, "auth": True}


# ======================================================================= Plex Home users, Your Taste, Spotify Playlist, Webhooks

@app.get("/api/plex/users")
def plex_home_users():
    if not (config.PLEX_URL and config.PLEX_TOKEN):
        return {"users": []}
    return {"users": _home_users(Plex(config.PLEX_URL, config.PLEX_TOKEN))}


@app.get("/api/taste")
def taste_profile():
    taste = db.get_meta("taste") or []
    seeds = db.get_meta("seeds") or {}
    if isinstance(seeds, dict):   # saved by the sync as {key: seed}, strongest first
        seeds = [{"key": k, "name": s.get("name") or k, "w": s.get("w")} for k, s in list(seeds.items())[:20]]
    tags = []
    for item in taste[:40]:
        if isinstance(item, dict):
            name = item.get("tag") or item.get("label") or item.get("f") or ""
            if name:
                tags.append({"f": name, "label": name, "w": round(item.get("w") or 0, 5)})
        elif isinstance(item, (list, tuple)) and item:
            tags.append({"f": item[0], "label": item[0], "w": round(item[1] if len(item) > 1 else 0, 5)})
        elif isinstance(item, str):
            tags.append({"f": item, "label": item, "w": 0})
    return _fast({"tags": tags, "seeds": seeds[:20],
                  "muted": list(config.TASTE_MUTE), "boosted": list(config.TASTE_BOOST)})


class TasteAdjust(BaseModel):
    feature: str
    action: str   # mute | boost | reset


@app.post("/api/taste/adjust")
def taste_adjust(body: TasteAdjust):
    f = (body.feature or "").strip().lower()
    if not f or body.action not in ("mute", "boost", "reset"):
        raise HTTPException(400, "Invalid taste adjustment")
    muted = [x for x in config.TASTE_MUTE if x.lower() != f]
    boosted = [x for x in config.TASTE_BOOST if x.lower() != f]
    if body.action == "mute":
        muted.append(f)
    elif body.action == "boost":
        boosted.append(f)
    config.save({"TASTE_MUTE": muted, "TASTE_BOOST": boosted})
    schedule_rescore(1)
    return {"ok": True, "muted": muted, "boosted": boosted}


@app.post("/api/spotify/playlist")
def spotify_discovery_playlist():
    """Create or update a private Spotify discovery playlist with 2 top tracks from your top 25 picks."""
    if not config.SPOTIFY_REFRESH_TOKEN:
        raise HTTPException(400, "Connect your Spotify account in Settings first")
    fb = db.feedback()
    picks = [r for r in db.recs("new") if r["key"] not in fb][:25]
    if not picks:
        raise HTTPException(400, "No picks yet. Run a sync first.")
    try:
        if not _spotify_client().can_playlist():
            db.set_meta("spotify_can_playlist", False)
            raise HTTPException(400, "Reconnect Spotify once so Recordhound can make playlists")
        uris, artists = [], 0
        for r in picks:
            got = _with_spotify(lambda sp, n=r["name"]: sp.artist_top_track_uris(n, limit=2))
            if got:
                uris.extend(got)
                artists += 1
        res = _with_spotify(lambda sp: sp.make_playlist("Recordhound: Top Picks", uris, config.SPOTIFY_PLAYLIST_ID))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, friendly_error(e))
    if res["id"] != config.SPOTIFY_PLAYLIST_ID:
        config.save({"SPOTIFY_PLAYLIST_ID": res["id"]})
    return {"ok": True, "url": res["url"], "tracks": res["tracks"], "artists": artists}


@app.post("/api/settings/webhook-token")
def rotate_webhook_token():
    import secrets as _sec
    tok = _sec.token_urlsafe(24)
    config.save({"WEBHOOK_TOKEN": tok})
    return {"ok": True, "token": tok}


def _webhook_is_mine(payload):
    """Plex sends webhooks for everyone who plays from your server. Only your own plays and ratings (or those of the
    Plex Home user chosen in Settings) should shape your picks. Plex marks events from the account that set up the
    webhook with "user": true. Payloads without Plex's fields (Tautulli's are whatever you configure) are trusted."""
    acct = payload.get("Account") or {}
    if not acct and "user" not in payload:
        return True
    if config.PLEX_USER:
        want = config.PLEX_USER.strip().lower()
        return want in (str(acct.get("id", "")).strip().lower(), str(acct.get("title", "")).strip().lower())
    return payload.get("user") is True


def _webhook_rating(payload):
    """Plex's 0-10 rating, or None if it isn't a real number in range."""
    try:
        r = float(payload.get("rating"))
    except (TypeError, ValueError):
        return None
    return r if math.isfinite(r) and 0 <= r <= 10 else None


@app.post("/api/webhook/{token}")
async def incoming_webhook(token: str, request: Request):
    """Receive Plex, Tautulli or Lidarr webhooks to update plays/ratings/Lidarr badges between nightly syncs."""
    if not config.WEBHOOK_TOKEN or not hmac.compare_digest(token.encode(), config.WEBHOOK_TOKEN.encode()):
        raise HTTPException(403, "Invalid webhook token")
    ctype = (request.headers.get("content-type") or "").lower()
    raw = await security.read_upload(request, 2 * 1024 * 1024, "Webhook payload too large")
    payload = {}
    if "multipart/form-data" in ctype:
        m = re.search(rb'name="payload"[^\r\n]*(?:\r?\n[^\r\n]+)*\r?\n\r?\n(.*?)\r?\n--', raw, re.S)
        if m:
            try:
                payload = json.loads(m.group(1).decode("utf-8", "replace"))
            except ValueError:
                payload = {}
    else:
        try:
            payload = json.loads(raw.decode("utf-8", "replace")) if raw else {}
        except ValueError:
            payload = {}
    event = (payload.get("event") or payload.get("eventType") or "").lower()
    changed = False
    meta = payload.get("Metadata") or {}
    if meta and event in ("media.scrobble", "media.rate") and _webhook_is_mine(payload):
        aname = meta.get("grandparentTitle") or meta.get("parentTitle") or meta.get("title") or ""
        ak = artist_key(aname)
        if ak and ak in db.library_map():
            if event == "media.scrobble":
                db.conn().execute("UPDATE library SET plays = COALESCE(plays, 0) + 1, last_played = ? WHERE key = ?",
                                  (int(time.time()), ak))
                db.commit(); db.bump(); changed = True
            elif event == "media.rate" and meta.get("type") == "artist" and _webhook_rating(payload) is not None:
                db.set_library_rating(ak, _webhook_rating(payload)); changed = True   # an album's or track's rating isn't the artist's
    if event in ("artistadd", "download", "albumdownload", "grab"):
        aname = (payload.get("artist") or {}).get("name") or ""
        if aname:
            ak = artist_key(aname)
            keys = set(db.get_meta("lidarr_keys", []))
            if ak not in keys:
                keys.add(ak)
                db.set_meta("lidarr_keys", sorted(keys)); changed = True
            al = payload.get("album") or {}
            if al.get("title"):
                albs = list(db.get_meta("lidarr_albums") or [])
                entry = {"artist_key": ak, "album_key": album_key(al["title"]), "title": al["title"], "mbid": al.get("foreignAlbumId")}
                if not any(x["artist_key"] == ak and x["album_key"] == entry["album_key"] for x in albs):
                    albs.append(entry)
                    db.set_meta("lidarr_albums", albs); changed = True
    if changed:
        schedule_rescore(15)
    return {"ok": True, "event": event, "updated": changed}


@app.get("/api/backup")
def export_backup():
    """Export human-curated data (non-secret settings, feedback, saved artists, don't-learn) as a small JSON file."""
    saved = config._saved()
    safe_settings = {k: v for k, v in saved.items() if k in config.FIELDS and not config.FIELDS[k][2]}
    payload = {
        "app": config.APP_NAME, "version": __version__, "exported_at": int(time.time()),
        "settings": safe_settings,
        "feedback": list(db.feedback().values()),
        "saved": list(db.saved().values()),
        "noseed": list(db.noseed().values()),
    }
    return Response(json.dumps(payload, indent=2), media_type="application/json",
                    headers={"Content-Disposition": 'attachment; filename="recordhound-backup.json"'})


NOT_RESTORED = ("AUTH_", "ALLOWED_HOSTS", "SPOTIFY_", "TRAKT_", "WEBHOOK_")


@app.post("/api/backup/restore")
async def restore_backup(request: Request):
    raw = await security.read_upload(request, 10 * 1024 * 1024, "Backup file is too large")
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except Exception:
        raise HTTPException(400, "That doesn't look like a valid backup file")
    if not isinstance(data, dict) or data.get("app") != config.APP_NAME:
        raise HTTPException(400, "That backup wasn't created by Recordhound")
    # Sign-in, the addresses the app answers on, and account connections are never taken from a file
    sets = {k: v for k, v in (data.get("settings") or {}).items()
            if k in config.FIELDS and not config.FIELDS[k][2] and not k.startswith(NOT_RESTORED)}
    # A backup can't move a saved key to another server: an address whose key isn't in the file is left as it is
    current = {k: getattr(config, k) for k in config.FIELDS}
    for pair in SECRET_PAIRS:
        if pair[0] in sets and security.secret_host_guard({pair[0]: sets[pair[0]]}, current, (pair,)):
            sets.pop(pair[0])
    if sets:
        try:
            config.save(sets)
        except ValueError as e:
            raise HTTPException(400, f"Invalid value in the backup: {e}")
    restored = {"settings": len(sets), "feedback": 0, "saved": 0, "noseed": 0}
    for row in data.get("feedback") or []:
        if isinstance(row, dict) and row.get("key") and row.get("action"):
            db.set_feedback(str(row["key"]), str(row["action"]), row.get("name") or "", row.get("rating"))
            restored["feedback"] += 1
    for row in data.get("saved") or []:
        if isinstance(row, dict) and row.get("key"):
            db.set_saved(str(row["key"]), row.get("name") or "", on=True)
            restored["saved"] += 1
    for row in data.get("noseed") or []:
        if isinstance(row, dict) and row.get("key"):
            db.set_noseed(str(row["key"]), row.get("name") or "", on=True)
            restored["noseed"] += 1
    schedule_rescore(2)
    return {"ok": True, "restored": restored}
