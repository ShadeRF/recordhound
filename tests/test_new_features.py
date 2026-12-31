"""Tests for new features: plex_songs table & cache pruning, Plex Home users, Your Taste mute/boost,
incoming webhooks, release alerts, Spotify discovery playlist, and Lidarr album sync."""
import os
import sys
import tempfile
import time
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())

from fastapi.testclient import TestClient  # noqa: E402

from app import auth, config, db, engine, notify  # noqa: E402
from app.clients import Plex  # noqa: E402
import app.main as m  # noqa: E402

db.init()
c = TestClient(m.app, base_url="http://tower:8789")
APP = {"x-hound": "1"}


def test_plex_songs_table_and_prune_cache():
    db.replace_plex_songs({"radiohead|creep": "101", "album:pablohoney|creep": "101"})
    assert db.plex_songs()["radiohead|creep"] == "101"
    assert db.get_meta("plex_songs")["radiohead|creep"] == "101"
    old = int(time.time()) - 120 * 86400
    db.conn().execute("INSERT OR REPLACE INTO cache(k, json, at) VALUES (?, ?, ?)", ("old:key", "{}", old))
    db.commit()
    assert db.prune_cache(max_age_days=90) >= 1
    assert db.cache_get("old:key") is None


def test_taste_mute_and_boost_affect_profile():
    seeds = {"radiohead": {"w": 1.0}}
    infos = {"radiohead": {"tags": [("alternative rock", 100), ("electronic", 80)]}}
    idf = engine.build_idf(list(infos.values()))
    config.save({"TASTE_MUTE": ["electronic"], "TASTE_BOOST": ["alternative rock"]})
    try:
        pos, _ = engine.build_profile(seeds, infos, idf)
        assert "electronic" not in pos and "alternative rock" in pos
    finally:
        config.save({"TASTE_MUTE": [], "TASTE_BOOST": []})


def test_taste_route_and_adjust():
    db.set_meta("taste", [{"tag": "shoegaze", "w": 0.7}, {"tag": "ambient", "w": 0.3}])
    db.set_meta("seeds", {"radiohead": {"name": "Radiohead", "w": 1.0}})
    r = c.get("/api/taste")
    assert r.status_code == 200 and r.json()["tags"][0]["label"] == "shoegaze"
    r2 = c.post("/api/taste/adjust", json={"feature": "shoegaze", "action": "boost"}, headers=APP)
    assert r2.status_code == 200 and "shoegaze" in r2.json()["boosted"]
    c.post("/api/taste/adjust", json={"feature": "shoegaze", "action": "reset"}, headers=APP)


def test_webhook_token_and_lidarr_event():
    assert c.post("/api/webhook/wrong", json={"eventType": "ArtistAdd"}).status_code == 403
    tok = c.post("/api/settings/webhook-token", headers=APP).json()["token"]
    r = c.post(f"/api/webhook/{tok}", json={"eventType": "AlbumDownload", "artist": {"name": "Boards of Canada"}, "album": {"title": "Geogaddi"}})
    assert r.status_code == 200 and r.json()["updated"] is True
    assert "boardsofcanada" in db.get_meta("lidarr_keys", [])
    assert any(a["album_key"] == "geogaddi" for a in db.get_meta("lidarr_albums", []))
    config.save({"WEBHOOK_TOKEN": ""})


def test_releases_lidarr_badge():
    db.set_meta("lidarr_albums", [{"artist_key": "radiohead", "album_key": "inrainbows", "title": "In Rainbows", "mbid": "m1"}])
    db.set_meta("releases", {"at": int(time.time()), "items": [{"artist": "Radiohead", "artist_key": "radiohead", "title": "In Rainbows", "date": "2027-03-10", "type": "album"}]})
    r = c.get("/api/releases")
    assert r.status_code == 200 and r.json()["items"][0]["in_lidarr"] is True


def test_notify_targets():
    fake_resp = MagicMock(status_code=200)
    with patch("app.notify.requests.post", return_value=fake_resp) as post:
        assert notify.send("New album", ["Artist — Title"], url="https://discord.com/api/webhooks/1/abc") == ["Discord"]
        assert post.called
        assert notify.send("New album", ["Artist — Title"], url="https://ntfy.sh/music") == ["ntfy"]
        assert notify.send("New album", ["Artist — Title"], url="", pushover_token="t", pushover_user="u") == ["Pushover"]


def test_plex_home_user_switch():
    with patch("app.clients.requests.get") as g, patch("app.clients.requests.post") as p:
        g.return_value = MagicMock(status_code=200, json=lambda: {"users": [{"id": 9, "title": "Sam", "admin": False, "protected": False}]})
        p.return_value = MagicMock(status_code=200, json=lambda: {"authToken": "sam-token"})
        plex = Plex("http://plex:32400", "admin-token", user="Sam")
        assert plex.s.headers["X-Plex-Token"] == "sam-token"


def test_webhooks_only_count_your_own_plays_and_ratings():
    """Plex sends webhooks for everyone who plays from your server; only yours (or the chosen Home user's) count."""
    keep = config.PLEX_USER
    try:
        config.save({"PLEX_USER": ""})
        assert m._webhook_is_mine({"user": True, "Account": {"id": 1, "title": "me"}})
        assert not m._webhook_is_mine({"user": False, "Account": {"id": 7, "title": "flatmate"}})
        assert m._webhook_is_mine({"event": "custom"}), "payloads without Plex's fields (Tautulli) are trusted"
        config.save({"PLEX_USER": "Kid"})
        assert m._webhook_is_mine({"user": False, "Account": {"id": 9, "title": "kid"}})
        assert not m._webhook_is_mine({"user": True, "Account": {"id": 1, "title": "me"}})
    finally:
        config.save({"PLEX_USER": keep})
    assert m._webhook_rating({"rating": 8}) == 8.0
    for bad in (float("nan"), float("inf"), -1, 11, "x", None):
        assert m._webhook_rating({"rating": bad}) is None, bad


def test_secrets_stay_out_of_alert_and_plex_home_errors():
    from app import security
    from app.clients import APIError
    with patch("app.notify.requests.post", return_value=MagicMock(ok=False, status_code=404)):
        try:
            notify.send("Hello", ["x"], url="https://discord.com/api/webhooks/123/secret-webhook-token")
            raise AssertionError("a failed alert looked sent")
        except APIError as e:
            assert "secret-webhook-token" not in str(e) and "Discord answered 404" in str(e)
    import requests
    with patch("app.notify.requests.post", side_effect=requests.ConnectionError("POST https://ntfy.sh/private-topic failed")):
        try:
            notify.send("Hello", ["x"], url="https://ntfy.sh/private-topic")
        except APIError as e:
            assert "private-topic" not in str(e) and e.__cause__ is None
    assert "1234" not in security.redact("POST https://plex.tv/api/v2/home/users/5/switch?pin=1234 failed")
