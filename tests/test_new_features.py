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
    # Real Plex multipart webhook with Content-Type: application/json on the payload part
    db.replace_library([{"key": "radiohead", "name": "Radiohead", "mbid": None, "plex_key": "1", "thumb": None,
                         "section": "1", "plays": 2, "tracks": 10, "albums": [], "rating": None, "last_played": None, "added_at": None}])
    body = (b'--b\r\nContent-Disposition: form-data; name="payload"\r\nContent-Type: application/json\r\n\r\n'
            b'{"event":"media.scrobble","user":true,"Metadata":{"grandparentTitle":"Radiohead"}}\r\n--b--\r\n')
    r2 = c.post(f"/api/webhook/{tok}", content=body, headers={"Content-Type": "multipart/form-data; boundary=b"})
    assert r2.status_code == 200 and r2.json()["updated"] is True and db.library_map()["radiohead"]["plays"] == 3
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


def test_backup_and_restore():
    db.set_saved("portishead", "Portishead", on=True)
    r = c.get("/api/backup")
    assert r.status_code == 200 and r.json()["app"] == "Recordhound"
    data = r.content
    db.set_saved("portishead", "Portishead", on=False)
    r2 = c.post("/api/backup/restore", content=data, headers={"Content-Type": "application/json", **APP})
    assert r2.status_code == 200 and "portishead" in db.saved()
    db.set_saved("portishead", "Portishead", on=False)


def test_jellyfin_and_subsonic_clients():
    from app.clients import Jellyfin, Subsonic
    jf = Jellyfin("http://jf:8096", "key")
    def jf_get(p, **kw):
        if p == "/Users":
            return [{"Id": "u1", "Name": "Matt", "Policy": {"IsAdministrator": True}}]
        if p == "/Users/u1/Views":
            return {"Items": [{"Id": "v1", "Name": "Music", "CollectionType": "music"}]}
        if kw.get("IncludeItemTypes") == "MusicAlbum":
            return {"TotalRecordCount": 1, "Items": [{"Id": "al1", "Name": "Dummy", "AlbumArtist": "Portishead", "ProductionYear": 1994, "UserData": {"IsFavorite": True}}]}
        return {"TotalRecordCount": 1, "Items": [{"Id": "t1", "Name": "Glory Box", "Album": "Dummy", "AlbumId": "al1", "AlbumArtist": "Portishead", "UserData": {"PlayCount": 5}}]}
    with patch.object(jf, "_get", side_effect=jf_get):
        arts = jf.artists()
        assert len(arts) == 1 and arts[0]["key"] == "portishead" and arts[0]["plays"] == 5 and "portishead|glorybox" in jf.songs

    sub = Subsonic("http://navi:4533", "matt", "pw")
    def sub_get(ep, **kw):
        if ep == "getArtists.view":
            return {"artists": {"index": [{"artist": [{"id": "a1", "name": "Portishead", "userRating": 5}]}]}}
        if ep == "getArtist.view":
            return {"artist": {"album": [{"id": "al1", "name": "Dummy", "year": 1994, "playCount": 4, "songCount": 1}]}}
        return {"album": {"song": [{"id": "s1", "title": "Glory Box"}]}}
    with patch.object(sub, "_get", side_effect=sub_get):
        arts = sub.artists()
        assert len(arts) == 1 and arts[0]["key"] == "portishead" and arts[0]["rating"] == 10.0 and "portishead|glorybox" in sub.songs


def test_restore_cannot_move_a_saved_key_and_subsonic_errors_hide_the_token():
    import requests
    from app.clients import APIError, Subsonic
    config.save({"PLEX_URL": "http://tower:32400", "PLEX_TOKEN": "tok-keep"})
    try:
        bk = {"app": "Recordhound", "settings": {"PLEX_URL": "http://evil.example:32400", "PLEX_LIBRARIES": ["Music"]}}
        r = c.post("/api/backup/restore", json=bk, headers=APP)
        assert r.status_code == 200 and config.PLEX_URL == "http://tower:32400" and config.PLEX_LIBRARIES == ["Music"]
    finally:
        config.save({"PLEX_URL": "", "PLEX_TOKEN": "", "PLEX_LIBRARIES": []})
    sub = Subsonic("http://navi:4533", "matt", "pw")
    with patch.object(sub.s, "get", side_effect=requests.ConnectionError("GET http://navi:4533/rest/ping.view?u=matt&t=abc123&s=salt")):
        try:
            sub.ping()
            assert False
        except APIError as e:
            assert "abc123" not in str(e) and e.__cause__ is None


def test_cover_from_jellyfin_without_plex():
    db.set_meta("plex_albums", [{"rk": "a1b2c3d4e5f6", "thumb": "/Items/a1b2c3d4e5f6/Images/Primary"}])
    config.save({"MEDIA_SERVER": "jellyfin", "JELLYFIN_URL": "http://jf:8096", "JELLYFIN_API_KEY": "k"})
    try:
        fake = MagicMock()
        fake.thumb.return_value = (b"img", "image/jpeg")
        with patch.object(m, "media_client", return_value=fake):
            r = c.get("/api/cover/a1b2c3d4e5f6")
        assert r.status_code == 200 and r.content == b"img"
        fake.thumb.assert_called_once_with("/Items/a1b2c3d4e5f6/Images/Primary")
        assert c.get("/api/cover/..%2Fetc").status_code == 404
    finally:
        config.save({"MEDIA_SERVER": "plex", "JELLYFIN_URL": "", "JELLYFIN_API_KEY": ""})
        db.set_meta("plex_albums", [])


def test_restore_skips_access_settings_and_jellyfin_covers_stay_on_the_server():
    from app.clients import APIError, Jellyfin
    before = (config.ALLOWED_HOSTS, config.SPOTIFY_REDIRECT_URI)
    bk = {"app": "Recordhound", "settings": {"ALLOWED_HOSTS": "evil.example", "SPOTIFY_REDIRECT_URI": "https://evil.example/cb", "MIN_PLAYS": 4}}
    old_min = config.MIN_PLAYS
    try:
        assert c.post("/api/backup/restore", json=bk, headers=APP).status_code == 200
        assert (config.ALLOWED_HOSTS, config.SPOTIFY_REDIRECT_URI) == before and config.MIN_PLAYS == 4
    finally:
        config.save({"MIN_PLAYS": old_min})
    jf = Jellyfin("http://jf:8096", "key")
    for bad in ("@evil.example/x", "/Items/x/../../System/Info", "/library/metadata/1/thumb"):
        try:
            jf.thumb(bad)
            assert False, bad
        except APIError:
            pass
