"""Fixes from the January 2027 review: names in addresses can't poison the artist cache, ratings must be numbers,
the nightly sync can't be skipped by a re-score starting at the same moment, uploads, files that start with a
byte-order mark, Spotify's top artists counted once, keys kept on their own server, and steadier lookups."""
import io
import json
import os
import sys
import tempfile
import threading
import time
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import clients, config, db, security, sync  # noqa: E402
import app.main as m  # noqa: E402

db.init()
c = TestClient(m.app)


class Answer:
    def __init__(self, status, body=None, text=None):
        self.status_code, self._body, self.text = status, body, text or ""
        self.ok = status < 400
        self.headers = {}

    def json(self):
        if self._body is None:
            raise ValueError("not JSON")
        return self._body

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError(self.status_code)


# ------------------------------------------------------------------ 1. names in addresses

def test_a_name_in_the_address_only_counts_when_it_is_that_artist(monkeypatch):
    asked = []

    class Dz:
        def find_artist(self, name):
            asked.append(name)
            return {"thumb": "https://img.example/" + name.replace(" ", "_") + ".jpg", "picture": None}
    monkeypatch.setattr(m, "_dz", Dz())
    # a page elsewhere tries to save someone else's photo under Radiohead
    r = c.get("/api/art/radiohead?name=Someone%20Else", follow_redirects=False)
    assert asked == ["radiohead"] and "Someone_Else" not in r.headers.get("location", "")
    # the app's own links: the name is that artist, spelled the way it should be looked up
    c.get("/api/art/sigurros?name=Sigur%20R%C3%B3s", follow_redirects=False)
    assert asked[-1] == "Sigur Rós"
    assert m._name_for("beatles", "The Beatles") == "The Beatles" and m._name_for("radiohead", "Muse") == ""


# ------------------------------------------------------------------ 2. ratings

def test_ratings_must_be_real_numbers_in_range():
    for raw in (b'{"key": "x", "rating": NaN}', b'{"key": "x", "rating": Infinity}', b'{"key": "x", "rating": 11}',
                b'{"key": "x", "rating": 0}'):
        assert c.post("/api/rate", content=raw, headers={"content-type": "application/json"}).status_code in (400, 422), raw


# ------------------------------------------------------------------ 3. starting a sync

def test_start_reports_started_only_when_a_sync_really_starts():
    s = sync.Syncer()
    gate, ran = threading.Event(), []
    s._run_locked = lambda full=True: (ran.append(full), gate.wait(5), s.lock.release())
    assert s.start(full=False) is True
    # a second start while the first is still getting going (before it has marked itself running)
    assert s.state["running"] is False and s.start(full=True) is False, "the nightly sync would think it had started"
    gate.set()
    for _ in range(100):
        if not s.lock.locked():
            break
        time.sleep(0.02)
    assert ran == [False] and s.start(full=True) is True
    gate.set()


def test_a_rescore_that_finds_a_sync_starting_tries_again(monkeypatch):
    calls, closed = [], []
    monkeypatch.setattr(m.syncer, "start", lambda full=True: calls.append(full) or False)
    monkeypatch.setattr(m, "schedule_rescore", m.schedule_rescore)
    monkeypatch.setattr(config, "configured", lambda: True)
    monkeypatch.setattr(db, "library", lambda: [{"key": "a"}])
    monkeypatch.setattr(db, "close", lambda: closed.append(True))
    again = []
    real = m.schedule_rescore

    def spy(delay=45):
        if calls:   # the timer's own retry
            again.append(delay)
            return
        real(delay)
    monkeypatch.setattr(m, "schedule_rescore", spy)
    real(0)
    for _ in range(100):
        if again:
            break
        time.sleep(0.02)
    assert calls == [False] and again == [30] and closed, "the timer thread's database connection was left open"


# ------------------------------------------------------------------ 5, 6. uploads

def _zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for n, data in files.items():
            z.writestr(n, data)
    return buf.getvalue()


def test_spotify_history_with_a_byte_order_mark():
    plays = [{"master_metadata_album_artist_name": "Radiohead", "ms_played": 200000}]
    data = _zip({"Spotify Extended Streaming History/Streaming_History_Audio_2020.json": b"\xef\xbb\xbf" + json.dumps(plays).encode()})
    rows = clients.parse_spotify_export(data)
    assert rows[0]["key"] == "radiohead" and rows[0]["plays"] == 1.0


def test_spotify_history_has_one_size_budget(monkeypatch):
    monkeypatch.setattr(security, "MAX_UNZIPPED", 1000)
    big = json.dumps([{"artistName": "A" * 50, "msPlayed": 40000}] * 40).encode()
    with pytest.raises(ValueError):
        clients.parse_spotify_export(_zip({"StreamingHistory0.json": big}))   # over 1000 bytes unpacked: refused
    assert m.UPLOAD_LIMIT == 200 * 1024 * 1024


def test_youtube_history_html_with_a_byte_order_mark_is_read_as_html():
    cell = ('<div class="outer-cell"><div class="mdl-typography--title">YouTube Music<br></div>'
            '<div class="content-cell">Watched <a href="https://music.youtube.com/watch?v=x">Song</a><br>'
            '<a href="https://www.youtube.com/channel/y">Radiohead - Topic</a></div><div class="content-cell"></div></div>')
    page = b"\xef\xbb\xbf<html><body>" + (cell * 3).encode() + b"</body></html>"
    rows = clients.parse_youtube_music(page)
    assert rows and rows[0]["name"] == "Radiohead" and rows[0]["plays"] == 3


def test_uploads_are_read_off_the_main_loop(monkeypatch):
    seen = []

    def parse(data):
        seen.append(threading.current_thread() is threading.main_thread())
        return [{"key": "a", "name": "A", "plays": 1.0, "rank": 1}]
    monkeypatch.setattr(m, "parse_spotify_export", parse)
    monkeypatch.setattr(m, "schedule_rescore", lambda *a, **k: None)
    r = c.post("/api/import/spotify-export", content=b"PK....")
    assert r.status_code == 200 and seen and not any(seen)


# ------------------------------------------------------------------ 7. Spotify top artists

def test_spotify_top_artists_count_number_50_once():
    sp = object.__new__(clients.Spotify)
    artists = [{"id": f"id{i}", "name": f"Artist {i}"} for i in range(1, 100)]

    class S:
        def get(self, url, params=None, timeout=None):
            if "/me/top/artists" in url:
                off = params["offset"]
                return Answer(200, {"items": artists[off:off + params["limit"]]})
            if "following" in url:
                return Answer(200, {"artists": {"items": [], "next": None}})
            return Answer(200, {"items": [], "next": None})
    sp.s = S()
    rows = {r["key"]: r for r in sp.history()}
    assert len(rows) == 99
    fifty, fiftyone = rows[clients.artist_key("Artist 50")], rows[clients.artist_key("Artist 51")]
    assert fifty["rank"] == 50 and fifty["plays"] == 50 * 6, "number 50 was counted on both pages"
    assert fiftyone["rank"] == 51 and fiftyone["plays"] == 49 * 6


# ------------------------------------------------------------------ 8. keys stay on their server

def test_sessions_with_a_saved_key_drop_it_on_a_redirect_elsewhere():
    assert isinstance(clients.Plex("http://tower:32400", "tok").s, security.KeySession)
    assert isinstance(clients.Lidarr("http://tower:8686", "key").s, security.KeySession)
    pool = clients.Deezer().s.get_adapter("https://api.deezer.com")
    assert pool._pool_maxsize >= 2 * config.API_WORKERS


# ------------------------------------------------------------------ 10. database file

@pytest.mark.skipif(os.name == "nt", reason="Windows has no such file permissions")
def test_database_file_is_only_readable_by_the_app():
    db.close()
    db.conn()
    assert os.stat(db.path()).st_mode & 0o777 == 0o600


# ------------------------------------------------------------------ 11. steadier lookups

def test_a_spotify_sign_in_ended_early_is_renewed_once(monkeypatch):
    made = []

    class Sp:
        def __init__(self, *a, **k):
            made.append(self)
            self.first = len(made) == 1

        def can_play(self):
            return True

        def can_playlist(self):
            return True

        def play(self, kind, sid, on):
            if self.first:
                raise clients.SpotifyExpired("ended")
            return "Laptop"
    monkeypatch.setattr(m, "Spotify", Sp)
    monkeypatch.setattr(config, "SPOTIFY_REFRESH_TOKEN", "refresh")
    m._sp.update(client=None, at=0, token=None)
    r = c.post("/api/spotify/play", json={"kind": "track", "id": "a" * 22})
    assert r.json() == {"ok": True, "device": "Laptop"} and len(made) == 2
    m._sp.update(client=None, at=0, token=None)


def test_deezer_waits_and_retries_when_busy(monkeypatch):
    dz = clients.Deezer()
    answers = iter([Answer(429), Answer(503), Answer(200, {"data": []})])
    monkeypatch.setattr(dz.s, "get", lambda *a, **k: next(answers))
    monkeypatch.setattr(clients.time, "sleep", lambda s: None)
    assert dz._get("/search/artist", q="x") == {"data": []}
    monkeypatch.setattr(dz.s, "get", lambda *a, **k: Answer(500))
    with pytest.raises(clients.APIError):
        dz._get("/search/artist", q="x")


def test_lastfm_error_pages_are_errors_not_empty_answers(monkeypatch):
    lf = clients.LastFM("key")
    monkeypatch.setattr(lf.s, "get", lambda *a, **k: Answer(403, None, "<html>Forbidden</html>"))
    with pytest.raises(clients.APIError, match="403"):
        lf.call("artist.getinfo", artist="x")


def test_gap_albums_are_read_in_one_go(monkeypatch):
    db.set_meta("gaps", {"groups": [{"key": f"a{i}", "name": f"A{i}", "owned": 1,
                                    "albums": [{"id": i * 10 + j, "title": f"T{j}", "type": "album"} for j in range(5)]}
                                   for i in range(20)]})
    monkeypatch.setattr(db, "cache_get", lambda *a, **k: pytest.fail("one query per album"))
    groups = m._gap_groups()
    assert len(groups) == 20 and all(len(g["albums"]) == 5 for g in groups)
    db.set_meta("gaps", None)


def test_liked_songs_index_is_built_once_per_liked_list(monkeypatch):
    db.set_meta("spotify_liked", [{"title": "Karma Police", "artists": ["Radiohead"]}])
    first = m._liked_keys()
    assert "radiohead|karmapolice" in first and m._liked_keys() is first
    db.set_meta("spotify_liked", [{"title": "Creep", "artists": ["Radiohead"]}])
    assert "radiohead|creep" in m._liked_keys()
    db.set_meta("spotify_liked", None)


def test_albums_named_alive_are_not_sorted_as_live():
    s = sync.Syncer()
    db.cache_put("dz:x", {"id": 1, "albums": [{"id": 1, "title": "Alive", "type": "album", "date": "2010"},
                                              {"id": 2, "title": "Live at Leeds", "type": "album", "date": "2000"},
                                              {"id": 3, "title": "Zebra", "type": "album", "date": "2012"}]})
    db.commit()
    order = [a["title"] for a in s._dz_albums(None, "x", "X")]
    assert order == ["Alive", "Zebra", "Live at Leeds"]
