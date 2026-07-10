"""
spotify.py — isolated client for the Spotify Web API (playlist creation).

Everything that talks to Spotify lives here and NOWHERE else (same rule as
discogs.py), so the rest of The Crate never imports spotipy or knows the wire
format. One job: turn an ordered tracklist (crate or session) into a Spotify
playlist — search each "Artist - Title" on Spotify, create the playlist, add
the matches in the original order, and report what was not found instead of
failing the batch.

The search/matching/ordering/429 logic is ported from easylist
(github.com/borjacasilda/easylist), where it is battle-tested against the 2026
Spotify API: strict field-filtered search (`track:X artist:Y`), one short
retry on 429 (longer Retry-After values mean the daily dev-mode quota — fail
fast, never sleep for hours inside a request thread), adds batched at 100 URIs,
and `retries=0` on the client for the same reason.

Auth is the spotipy Authorization Code Flow: SPOTIPY_CLIENT_ID /
SPOTIPY_CLIENT_SECRET / SPOTIPY_REDIRECT_URI in .env (see .env.example) —
spotipy's own variable names, so the exact same .env block works for easylist;
the SPOTIFY_* spelling is accepted as an alias. The FIRST playlist creation
opens the browser once to authorize; the token is then cached at
config.SPOTIFY_TOKEN_CACHE and refreshed silently. When credentials are absent
every call degrades to "not configured" instead of raising at import, so the
app runs fine without Spotify (the API returns 503, the UI disables the button).
"""
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import config
import export

logger = logging.getLogger("thecrate.spotify")

# Scopes to create/modify playlists (easylist default). The read scopes are
# required by the 2026 API even for /me/playlists reads. Widening the scope
# invalidates the cached token (one browser re-authorize on the next call).
DEFAULT_SCOPE = (
    "playlist-modify-public playlist-modify-private "
    "playlist-read-private playlist-read-collaborative"
)
DEFAULT_REDIRECT_URI = "http://127.0.0.1:8888/callback"

# Spotify limits playlist adds to 100 URIs per request.
_ADD_TRACKS_BATCH = 100
# Bulk search tuning (easylist values): 4 workers stays under the burst rate
# limit; a 429 with Retry-After above the cap degrades that row to "not found"
# (reported) instead of blocking the request thread.
_MAX_WORKERS = 4
_RETRY_AFTER_CAP_S = 3
# Fail fast on a dead network — a stuck Spotify call blocks an API request.
_HTTP_TIMEOUT_S = 10

NOT_CONFIGURED_MSG = (
    "Spotify is not configured. Create an app at "
    "https://developer.spotify.com/dashboard and set SPOTIPY_CLIENT_ID / "
    "SPOTIPY_CLIENT_SECRET (see .env.example). File export works without it."
)


class SpotifyError(Exception):
    """Normalised Spotify failure, so callers never import spotipy.

    `status` carries the upstream HTTP status when there is one (429 quota,
    403 scope, …) — the API layer forwards it; None means auth/transport."""

    def __init__(self, message: str, status: "int | None" = None):
        super().__init__(message)
        self.status = status


def _env(name: str) -> str:
    """Read a Spotify setting lazily (import order never decides if it is set —
    .env is loaded by database.py at import, same pattern as discogs.py).

    SPOTIPY_<name> is canonical (spotipy's native names, so the same .env block
    drives easylist too); SPOTIFY_<name> is accepted as an alias."""
    return (os.environ.get(f"SPOTIPY_{name}", "").strip()
            or os.environ.get(f"SPOTIFY_{name}", "").strip())


def _credentials() -> tuple:
    """Client id/secret pair (empty strings when unset)."""
    return (_env("CLIENT_ID"), _env("CLIENT_SECRET"))


def is_configured() -> bool:
    """True when Spotify credentials are available (playlist creation can run)."""
    cid, secret = _credentials()
    return bool(cid and secret)


# One authenticated client per process (single-user, local-first app — same
# shape as easylist's web layer). Guarded: the first build runs the OAuth flow.
_lock = threading.Lock()
_sp = None


def _client():
    """Return the shared spotipy client, creating it on first use.

    The first call may open the browser once to authorize; afterwards the token
    cached at config.SPOTIFY_TOKEN_CACHE is reused/refreshed silently.
    Raises RuntimeError("spotify-not-configured") when credentials are absent.
    """
    global _sp
    if not is_configured():
        raise RuntimeError("spotify-not-configured")
    with _lock:
        if _sp is None:
            import spotipy
            from spotipy.oauth2 import SpotifyOAuth
            cid, secret = _credentials()
            config.SPOTIFY_TOKEN_CACHE.parent.mkdir(parents=True, exist_ok=True)
            auth = SpotifyOAuth(
                client_id=cid,
                client_secret=secret,
                redirect_uri=_env("REDIRECT_URI") or DEFAULT_REDIRECT_URI,
                scope=_env("SCOPE") or DEFAULT_SCOPE,
                cache_path=str(config.SPOTIFY_TOKEN_CACHE),
            )
            # retries=0: on 429 Spotify may answer with a Retry-After of HOURS
            # (daily dev-mode quota) and spotipy would sleep through it, hanging
            # the caller. Failing fast surfaces the 429 to the UI instead.
            _sp = spotipy.Spotify(auth_manager=auth, retries=0,
                                  requests_timeout=_HTTP_TIMEOUT_S)
        return _sp


def _with_one_retry_on_429(call):
    """Run `call`; on a short 429 wait once and retry, otherwise re-raise."""
    import spotipy
    try:
        return call()
    except spotipy.SpotifyException as exc:
        if exc.http_status != 429:
            raise
        try:
            retry_after = int((exc.headers or {}).get("Retry-After", "1"))
        except (TypeError, ValueError):
            retry_after = 1
        if retry_after > _RETRY_AFTER_CAP_S:
            raise
        time.sleep(max(retry_after, 1))
        return call()


def _search_track(sp, artist: str, title: str) -> "dict | None":
    """Best strict match for artist/title, or None.

    Field-filtered query (`track:X artist:Y`) — precise on purpose: for an
    unattended bulk add we would rather report "not found" than add a fuzzy
    wrong record (easylist's interactive candidate picker has no place here).
    Both fields are optional; at least one is guaranteed by the caller.
    """
    parts = []
    if title:
        parts.append(f"track:{title}")
    if artist:
        parts.append(f"artist:{artist}")
    results = sp.search(q=" ".join(parts), type="track", limit=1)
    items = results.get("tracks", {}).get("items", [])
    if not items:
        return None
    item = items[0]
    return {
        "uri": item["uri"],
        "name": item.get("name", ""),
        "artists": [a.get("name", "") for a in item.get("artists", [])],
        "url": item.get("external_urls", {}).get("spotify", ""),
    }


def _resolve_parallel(sp, queries: list) -> tuple:
    """Resolve [(artist, title)] into (matched, not_found), order preserved.

    `matched` rows carry the Spotify summary; `not_found` rows carry the query
    plus rate_limited=True when the search kept hitting 429 (so the caller can
    tell "no such record on Spotify" apart from "quota exhausted, retry later").
    """
    import spotipy

    def task(q):
        artist, title = q
        try:
            return _with_one_retry_on_429(
                lambda: _search_track(sp, artist, title)), False
        except spotipy.SpotifyException as exc:
            if exc.http_status == 429:
                return None, True
            raise

    with ThreadPoolExecutor(max_workers=_MAX_WORKERS) as pool:
        results = list(pool.map(task, queries))
    matched, not_found = [], []
    for (artist, title), (match, limited) in zip(queries, results):
        if match is None:
            row = {"artist": artist, "track": title}
            if limited:
                row["rate_limited"] = True
            not_found.append(row)
        else:
            matched.append({"artist": artist, "track": title, **match})
    return matched, not_found


def playlist_from_filenames(name: str, filenames: list, *,
                            public: bool = False, description: str = "") -> dict:
    """Create a Spotify playlist from crate/session filenames, in that order.

    Filenames are split with the shared "Artist - Track [EP]" contract
    (export.parse_artist_title); unparseable/empty ones are skipped and counted.
    Never aborts on a missed match — the report says what was added and what
    was not found, and the playlist keeps the input order for every match.

    Returns a JSON-serialisable dict:
        {"playlist": {...}, "added": [...], "not_found": [...],
         "added_count": n, "not_found_count": n, "skipped": n}
    Raises RuntimeError("spotify-not-configured") without credentials, and
    SpotifyError for upstream failures (status attached when Spotify sent one).
    """
    import spotipy
    sp = _client()
    queries, skipped = [], 0
    for fn in filenames:
        artist, title = export.parse_artist_title(fn) if fn else ("", "")
        if not (artist or title):
            skipped += 1
            continue
        queries.append((artist, title))
    try:
        matched, not_found = _resolve_parallel(sp, queries)
        data = sp.current_user_playlist_create(
            name=name, public=public, description=description)
        playlist_id = data["id"]
        uris = [m["uri"] for m in matched]
        for start in range(0, len(uris), _ADD_TRACKS_BATCH):
            sp.playlist_add_items(playlist_id,
                                  uris[start:start + _ADD_TRACKS_BATCH])
    except spotipy.SpotifyException as exc:
        raise SpotifyError(exc.msg or str(exc), exc.http_status) from exc
    except spotipy.oauth2.SpotifyOauthError as exc:
        raise SpotifyError(f"Spotify authorization failed: {exc}") from exc
    logger.info("spotify playlist '%s': %d added, %d not found, %d skipped",
                name, len(matched), len(not_found), skipped)
    return {
        "playlist": {
            "playlist_id": playlist_id,
            "name": data.get("name", name),
            "url": data.get("external_urls", {}).get("spotify", ""),
            "public": bool(data.get("public")),
        },
        "added": matched,
        "not_found": not_found,
        "added_count": len(matched),
        "not_found_count": len(not_found),
        "skipped": skipped,
    }
