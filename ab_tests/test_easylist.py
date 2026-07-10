"""
test_easylist.py — easylist/export feature tests (Spotify mocked)
===============================================================
Covers the two features added on the `developing` branch, offline:

    Test 1 — test_parse()
        The shared "Artist - Track [EP].ext" filename contract
        (export.parse_artist_title, mirror of enrich._parse / UI parseLabel).

    Test 2 — test_export_formats()
        export.tracks_to_file round-trips through all four formats
        (csv/tsv/xlsx/json) with the artist/track/ep/label/bpm/key columns,
        keeps easylist's positional artist/track prefix, rejects unknown
        formats, sanitises attachment names.

    Test 3 — test_spotify_playlist()
        spotify.playlist_from_filenames against a FAKE spotipy client:
        playlist order preserved, not_found reported (never aborts),
        unparseable filenames counted as skipped.

    Test 4 — test_spotify_rate_limited()
        A search that keeps hitting 429 degrades that row to
        not_found + rate_limited=True instead of failing the batch.

    Test 5 — test_spotify_not_configured()
        Without SPOTIFY_* credentials the module degrades loudly
        (is_configured() False, RuntimeError) — never at import time.

    Test 6 — test_mcp_tools()            [skips without the DB]
        easylist_playlist + export_tracks MCP tools: RETURN-SHAPE contract
        (errors as {"success": false}), not-configured gate, real export
        file written, fake playlist created from the active crate.

    Test 7 — test_api_routes()           [skips without the DB]
        TestClient over api.py: /spotify/status, crate/session export
        downloads (+422 bad format), easylist 503 gate without credentials,
        201 + report with the fake client, 404 on unknown ids.

Usage
-----
    uv run python ab_tests/test_easylist.py

NO network: Spotify is always the in-file FakeSp. Files are written only
under ab_tests/output_tests/ and removed afterwards.
"""

import asyncio
import contextlib
import csv
import io
import json
import os
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import export
import spotify

OUT_DIR = Path(__file__).resolve().parent / "output_tests"


# ── Fake spotipy client (offline stand-in) ───────────────────────────────────
class FakeSp:
    """Matches every strict query except artist ZZUNFINDABLE; records adds."""

    def __init__(self):
        self.added = []
        self.created = None

    def search(self, q, type="track", limit=1, offset=0, market=None):
        if "ZZUNFINDABLE" in q:
            return {"tracks": {"items": []}}
        return {"tracks": {"items": [{
            "uri": f"spotify:track:{abs(hash(q)) % 10 ** 10}",
            "id": "t1", "name": q,
            "artists": [{"name": "Fake Artist"}],
            "external_urls": {"spotify": "https://open.spotify.com/track/t"},
        }]}}

    def current_user_playlist_create(self, name, public=False, description=""):
        self.created = {"id": "PL1", "name": name, "public": public,
                        "external_urls":
                            {"spotify": "https://open.spotify.com/playlist/PL1"}}
        return self.created

    def playlist_add_items(self, playlist_id, uris):
        assert playlist_id == "PL1"
        self.added.extend(uris)


class FakeSp429(FakeSp):
    """One artist's searches always answer 429 with an hours-long Retry-After
    (the daily dev-mode quota shape) — must degrade, never sleep/raise."""

    def search(self, q, **kwargs):
        if "Limited" in q:
            import spotipy
            raise spotipy.SpotifyException(
                429, -1, "rate limited", headers={"Retry-After": "3600"})
        return super().search(q, **kwargs)


@contextlib.contextmanager
def _spotify_env(configured=True, sp=None):
    """Force the Spotify config state + inject a fake client; always restore.

    BOTH accepted prefixes (SPOTIPY_* canonical, SPOTIFY_* alias) are saved and
    cleared, so the test outcome never depends on real credentials in .env."""
    keys = ("SPOTIPY_CLIENT_ID", "SPOTIPY_CLIENT_SECRET",
            "SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET")
    saved = {k: os.environ.get(k) for k in keys}
    old_sp = spotify._sp
    try:
        for k in keys:
            os.environ.pop(k, None)
        if configured:
            os.environ["SPOTIPY_CLIENT_ID"] = "test-id"
            os.environ["SPOTIPY_CLIENT_SECRET"] = "test-secret"
        spotify._sp = sp
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        spotify._sp = old_sp


FILENAMES = [
    "Regis - Blood Witness [Downwards].wav",
    "Surgeon - Magneze.flac",
    "ZZUNFINDABLE - Ghost Record.mp3",
    "Untitled Dubplate.wav",
]


# ── Test 1: filename contract ────────────────────────────────────────────────
def test_parse():
    assert export.parse_artist_title("Regis - Blood Witness [Downwards].wav") \
        == ("Regis", "Blood Witness")
    assert export.parse_artist_title("Untitled Dubplate.wav") \
        == ("", "Untitled Dubplate")
    assert export.parse_artist_title("A - B - C.mp3") == ("A", "B - C")
    assert export.parse_artist_title("") == ("", "")
    assert export.parse_artist_title(None) == ("", "")
    print("  ✓ parse: artist/title/[EP] contract matches enrich._parse")


# ── Test 2: export formats ───────────────────────────────────────────────────
# DB-shaped rows (what database.list_tracks returns) + a Discogs label map.
TRACK_ROWS = [
    {"track_id": "id1", "filename": FILENAMES[0],
     "features": {"bpm": 139.9812, "camelot": "8A"}},
    {"track_id": "id2", "filename": FILENAMES[1],
     "features": {"bpm": 132.44, "camelot": "5B"}},
    {"track_id": "id3", "filename": FILENAMES[2], "features": None},
    {"track_id": None, "filename": FILENAMES[3]},
    {"track_id": "gone", "filename": None},        # deleted-session slot
]
LABELS = {"id1": {"label": "Downwards"}}


def test_export_formats():
    cols = list(export.EXPORT_COLUMNS)
    assert cols[:2] == ["artist", "track"]          # easylist positional prefix
    rows = export.rows_from_tracks(TRACK_ROWS, LABELS)
    assert len(rows) == 4                           # nameless slot skipped
    assert rows[0] == {"artist": "Regis", "track": "Blood Witness",
                       "ep": "Downwards", "label": "Downwards",
                       "bpm": 140.0, "key": "8A"}
    assert rows[2] == {"artist": "ZZUNFINDABLE", "track": "Ghost Record",
                       "ep": "", "label": "", "bpm": "", "key": ""}

    parsed = list(csv.reader(io.StringIO(
        export.tracks_to_file(rows, "csv").decode("utf-8"))))
    assert parsed[0] == cols                        # header row
    assert parsed[1] == ["Regis", "Blood Witness", "Downwards", "Downwards",
                         "140.0", "8A"]
    assert parsed[4][:2] == ["", "Untitled Dubplate"]

    tsv = list(csv.reader(io.StringIO(
        export.tracks_to_file(rows, "tsv").decode("utf-8")), delimiter="\t"))
    assert tsv[2][:2] == ["Surgeon", "Magneze"] and tsv[2][5] == "5B"

    assert json.loads(export.tracks_to_file(rows, "json")) == rows

    from openpyxl import load_workbook
    ws = load_workbook(io.BytesIO(export.tracks_to_file(rows, "xlsx"))).active
    cells = [[c.value for c in r] for r in ws.iter_rows()]
    assert cells[0] == cols and cells[1][0] == "Regis" and cells[1][4] == 140.0

    try:
        export.tracks_to_file(rows, "pdf")
        raise AssertionError("unknown format must raise ValueError")
    except ValueError as e:
        assert "pdf" in str(e)

    assert export.export_filename("Mí Sesión! 2026", "csv").endswith(".csv")
    assert "/" not in export.export_filename("a/b", "json")
    print("  ✓ export: 6-column csv/tsv/xlsx/json round-trip, ValueError, safe names")


# ── Test 3: playlist creation (fake client) ──────────────────────────────────
def test_spotify_playlist():
    fake = FakeSp()
    with _spotify_env(configured=True, sp=fake):
        assert spotify.is_configured()
        r = spotify.playlist_from_filenames(
            "Test Crate", FILENAMES + [""], public=False)
    assert r["playlist"]["url"].startswith("https://open.spotify.com/")
    assert r["added_count"] == 3 and r["not_found_count"] == 1
    assert r["skipped"] == 1                                 # the "" filename
    assert r["not_found"][0] == {"artist": "ZZUNFINDABLE", "track": "Ghost Record"}
    # Playlist order == input order (the whole point of the feature).
    assert fake.added == [m["uri"] for m in r["added"]]
    assert [m["track"] for m in r["added"]] == \
        ["Blood Witness", "Magneze", "Untitled Dubplate"]
    print("  ✓ spotify: order preserved, not_found reported, skipped counted")


# ── Test 4: 429 degradation ──────────────────────────────────────────────────
def test_spotify_rate_limited():
    with _spotify_env(configured=True, sp=FakeSp429()):
        r = spotify.playlist_from_filenames(
            "Quota", ["Limited - Doomed.wav", "Surgeon - Magneze.flac"])
    assert r["added_count"] == 1
    assert r["not_found"] == [{"artist": "Limited", "track": "Doomed",
                               "rate_limited": True}]
    print("  ✓ spotify: long 429 degrades the row (rate_limited), batch survives")


# ── Test 5: not-configured gate ──────────────────────────────────────────────
def test_spotify_not_configured():
    with _spotify_env(configured=False):
        assert not spotify.is_configured()
        try:
            spotify.playlist_from_filenames("X", ["A - B.wav"])
            raise AssertionError("must raise without credentials")
        except RuntimeError as e:
            assert "not-configured" in str(e)
    print("  ✓ spotify: degrades loudly without SPOTIFY_* (no import-time break)")


# ── Test 6: MCP tools (needs the DB) ─────────────────────────────────────────
def test_mcp_tools():
    import database
    if not database.DB_AVAILABLE:
        print("  ─ SKIP mcp tools: library database unavailable")
        return
    import mcp_server

    # Not-configured gate first: error envelope, never an exception.
    with _spotify_env(configured=False):
        r = asyncio.run(mcp_server.easylist_playlist())
        assert r["success"] is False and "SPOTIPY_CLIENT_ID" in r["error"]

    fake = FakeSp()
    with _spotify_env(configured=True, sp=fake):
        r = asyncio.run(mcp_server.easylist_playlist(name="MCP Test"))
    assert r["success"] is True and r["playlist"]["name"] == "MCP Test"
    assert r["added_count"] == len(fake.added)

    out = OUT_DIR / f"mcp_export_{uuid.uuid4().hex[:8]}.csv"
    try:
        r = asyncio.run(mcp_server.export_tracks(format="csv",
                                                 output_path=str(out)))
        assert r["success"] is True and Path(r["path"]) == out
        head = out.read_text(encoding="utf-8").splitlines()[0]
        assert head == ",".join(export.EXPORT_COLUMNS)
        assert r["columns"] == list(export.EXPORT_COLUMNS)
        assert r["tracks"] == len(database.list_tracks(
            crate_id=database.active_crate_id()))
    finally:
        out.unlink(missing_ok=True)

    r = asyncio.run(mcp_server.export_tracks(format="pdf"))
    assert r["success"] is False and "pdf" in r["error"]

    r = asyncio.run(mcp_server.export_tracks(crate="no-such-crate-xyz"))
    assert r["success"] is False                     # typo rejected loudly
    print("  ✓ mcp: RETURN-SHAPE respected, export file written, crate arg honoured")


# ── Test 7: HTTP routes (needs the DB) ───────────────────────────────────────
def test_api_routes():
    import database
    if not database.DB_AVAILABLE:
        print("  ─ SKIP api routes: library database unavailable")
        return
    from fastapi.testclient import TestClient
    import api

    with TestClient(api.app) as client:
        with _spotify_env(configured=False):
            assert client.get("/spotify/status").json() == {"configured": False}

        crates = client.get("/crates",
                            headers={"Accept": "application/json"}).json()
        assert crates, "no crates to test against"
        cid = crates[0]["crate_id"]

        r = client.get(f"/crates/{cid}/export?format=csv")
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
        assert "attachment" in r.headers["content-disposition"]
        assert r.text.splitlines()[0] == ",".join(export.EXPORT_COLUMNS)
        assert client.get(f"/crates/{cid}/export?format=pdf").status_code == 422
        assert client.get(f"/crates/{uuid.uuid4()}/export").status_code == 404

        with _spotify_env(configured=False):
            r = client.post(f"/crates/{cid}/easylist", json={})
            assert r.status_code == 503 and "SPOTIPY_CLIENT_ID" in r.json()["detail"]

        fake = FakeSp()
        with _spotify_env(configured=True, sp=fake):
            assert client.get("/spotify/status").json() == {"configured": True}
            r = client.post(f"/crates/{cid}/easylist", json={"name": "API Test"})
            assert r.status_code == 201, r.text
            body = r.json()
            assert body["playlist"]["name"] == "API Test"
            assert body["added_count"] == len(fake.added)
        assert client.post(f"/crates/{uuid.uuid4()}/easylist",
                           json={}).status_code in (404, 503)

        sessions = client.get("/sessions",
                              headers={"Accept": "application/json"}).json()
        if sessions:
            sid = sessions[0]["session_id"]
            r = client.get(f"/sessions/{sid}/export?format=json")
            assert r.status_code == 200 and isinstance(r.json(), list)
        else:
            print("  ─ (no saved sessions — session export smoke skipped)")
        assert client.get(f"/sessions/{uuid.uuid4()}/export").status_code == 404
    print("  ✓ api: status/export/easylist routes behave (gates, formats, 404s)")


if __name__ == "__main__":
    print("\nThe Crate easylist/export tests (Spotify mocked)\n" + "─" * 48)
    test_parse()
    test_export_formats()
    test_spotify_playlist()
    test_spotify_rate_limited()
    test_spotify_not_configured()
    test_mcp_tools()
    test_api_routes()
    print("─" * 48 + "\nAll easylist/export tests passed.\n")
