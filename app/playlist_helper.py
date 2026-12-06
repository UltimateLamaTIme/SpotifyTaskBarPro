"""
Spotify Playlist Helper Script
Spawned on-demand by Spotify Mini Bar so the
Spotify Web API code, HTTP connections and JSON payloads never stay resident in
the bar's own process. Uses only the Python standard library.

Commands (each prints exactly one JSON line to stdout, then exits):
  login                         One-time browser sign-in (OAuth PKCE, no client secret)
  list  <title> <artist>        Current track + playlists the user can add to
  add   <playlist_id> <uri>     Adds the track URI to the playlist
  source                        Is the current song a Smart Shuffle pick or from the playlist?
  watch                         Phone mode: long-running while the toggle is on. Prints
                                playback state of the account (any device) every few
                                seconds and reads control commands from stdin
                                (toggle_play / next / prev / seek <sec>).

The Client ID is read from config.json ("spotify_client_id").
Tokens are stored next to this script in spotify_token.json.
"""

import sys
import os
import json
import time
import base64
import hashlib
import secrets
import threading
import urllib.parse

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(APP_DIR, "config.json")
TOKEN_FILE = os.path.join(APP_DIR, "spotify_token.json")
PLAYLIST_CACHE_FILE = os.path.join(APP_DIR, "playlist_cache.json")

REDIRECT_HOST = "127.0.0.1"
REDIRECT_PORT = 8888
REDIRECT_URI = f"http://{REDIRECT_HOST}:{REDIRECT_PORT}/callback"
SCOPES = " ".join([
    "user-read-currently-playing",
    "user-read-playback-state",
    "user-modify-playback-state",  # Phone mode play/pause/next/previous/seek
    "playlist-read-private",
    "playlist-read-collaborative",
    "playlist-modify-public",
    "playlist-modify-private",
])
AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
API = "https://api.spotify.com/v1"


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def out(obj):
    data = json.dumps(obj, ensure_ascii=False)
    try:
        sys.stdout.buffer.write((data + "\n").encode("utf-8"))
        sys.stdout.buffer.flush()
    except Exception:
        print(data)


def get_client_id():
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return (json.load(f).get("spotify_client_id") or "").strip()
    except Exception:
        return ""


def load_token():
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def save_token(tok):
    with open(TOKEN_FILE, "w", encoding="utf-8") as f:
        json.dump(tok, f, indent=2)


def _post_form(url, fields):
    import urllib.request
    import urllib.error
    body = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode("utf-8"))
            msg = detail.get("error_description") or detail.get("error") or str(e)
        except Exception:
            msg = str(e)
        raise ApiError(e.code, msg)


def _store_token_response(data, old_refresh=None, old_scope=None):
    tok = {
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token") or old_refresh,
        "expires_at": time.time() + int(data.get("expires_in", 3600)) - 60,
        "scope": data.get("scope") or (old_scope or ""),
    }
    save_token(tok)
    return tok


def get_access_token(client_id):
    tok = load_token()
    if not tok or not tok.get("refresh_token"):
        return None
    # A sign-in from an older version may lack permissions added since (e.g. playback control):
    # Spotify answers those calls with 401 "Permissions missing", so ask for a fresh sign-in once.
    granted = set((tok.get("scope") or "").split())
    if not set(SCOPES.split()) <= granted:
        return None
    if time.time() < tok.get("expires_at", 0):
        return tok["access_token"]
    try:
        data = _post_form(TOKEN_URL, {
            "grant_type": "refresh_token",
            "refresh_token": tok["refresh_token"],
            "client_id": client_id,
        })
    except ApiError as e:
        if e.status in (400, 401):
            return None  # Refresh token revoked/expired: needs a new sign-in
        raise
    return _store_token_response(data, tok["refresh_token"], tok.get("scope"))["access_token"]


_API_HOST = "api.spotify.com"
_conn = None


def _api_conn():
    # One kept-alive HTTPS connection: phone mode polls reuse it instead of
    # paying a fresh TCP + TLS handshake (the bulk of the CPU cost) every time.
    global _conn
    if _conn is None:
        import http.client
        _conn = http.client.HTTPSConnection(_API_HOST, timeout=10)
    return _conn


def _drop_conn():
    global _conn
    if _conn is not None:
        try:
            _conn.close()
        except Exception:
            pass
    _conn = None


def api(method, path, token, body=None, query=None):
    if path.startswith("http"):
        parsed = urllib.parse.urlparse(path)  # "next" page links are absolute URLs
        target = parsed.path + ("?" + parsed.query if parsed.query else "")
    else:
        target = "/v1" + path
    if query:
        target += ("&" if "?" in target else "?") + urllib.parse.urlencode(query)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Authorization": f"Bearer {token}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    elif method in ("PUT", "POST"):
        headers["Content-Length"] = "0"

    import http.client
    for attempt in (0, 1):
        try:
            conn = _api_conn()
            conn.request(method, target, body=data, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
            break
        except (http.client.HTTPException, OSError):
            _drop_conn()  # Server closed the idle connection: reconnect once
            if attempt:
                raise
    if status >= 400:
        try:
            detail = json.loads(raw.decode("utf-8"))
            msg = (detail.get("error") or {}).get("message") or f"HTTP {status}"
        except Exception:
            msg = f"HTTP {status}"
        raise ApiError(status, msg)
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        return None  # Some player endpoints answer with a non-JSON body


# ------------------------------------------------------------------ login

def cmd_login(client_id):
    import webbrowser
    from http.server import BaseHTTPRequestHandler, HTTPServer

    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
    state = secrets.token_urlsafe(16)
    result = {}
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            qs = urllib.parse.parse_qs(parsed.query)
            if qs.get("state", [""])[0] != state:
                result["error"] = "State mismatch"
            elif "error" in qs:
                result["error"] = qs["error"][0]
            else:
                result["code"] = qs.get("code", [""])[0]
            ok = "code" in result
            page = ("<h2>Spotify Mini Bar is connected. You can close this tab.</h2>" if ok
                    else "<h2>Sign-in was cancelled or failed. You can close this tab.</h2>")
            body = f"<html><body style='background:#121212;color:#fff;font-family:Segoe UI;padding:40px'>{page}</body></html>".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            done.set()

        def log_message(self, *args):
            pass

    try:
        server = HTTPServer((REDIRECT_HOST, REDIRECT_PORT), Handler)
    except OSError:
        return {"success": False, "message": f"Port {REDIRECT_PORT} is busy"}

    server.timeout = 1
    params = {
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": REDIRECT_URI,
        "code_challenge_method": "S256",
        "code_challenge": challenge,
        "scope": SCOPES,
        "state": state,
    }
    webbrowser.open(AUTH_URL + "?" + urllib.parse.urlencode(params))

    deadline = time.time() + 180
    try:
        while not done.is_set() and time.time() < deadline:
            server.handle_request()
    finally:
        server.server_close()

    if "code" not in result:
        return {"success": False, "message": result.get("error", "Sign-in timed out")}

    data = _post_form(TOKEN_URL, {
        "grant_type": "authorization_code",
        "code": result["code"],
        "redirect_uri": REDIRECT_URI,
        "client_id": client_id,
        "code_verifier": verifier,
    })
    _store_token_response(data)
    return {"success": True, "message": "Signed in to Spotify"}


# ------------------------------------------------------------------ list

def _current_track(token, title, artist):
    # 1. Exact: ask Spotify what is playing right now
    try:
        cur = api("GET", "/me/player/currently-playing", token)
        item = (cur or {}).get("item") or {}
        if item.get("uri", "").startswith("spotify:track:"):
            return {
                "uri": item["uri"],
                "name": item.get("name", ""),
                "artist": ", ".join(a.get("name", "") for a in item.get("artists", [])),
            }
    except ApiError:
        pass
    # 2. Fallback: search using the title/artist the bar already shows
    if title:
        q = f"track:{title}" + (f" artist:{artist.split(',')[0].strip()}" if artist else "")
        try:
            res = api("GET", "/search", token, query={"q": q, "type": "track", "limit": 1})
            items = ((res or {}).get("tracks") or {}).get("items") or []
            if items:
                it = items[0]
                return {
                    "uri": it["uri"],
                    "name": it.get("name", ""),
                    "artist": ", ".join(a.get("name", "") for a in it.get("artists", [])),
                }
        except ApiError:
            pass
    return None


def cmd_list(token, title, artist):
    track = _current_track(token, title, artist)
    if not track:
        return {"success": False, "message": "Couldn't identify the current song"}

    me = api("GET", "/me", token) or {}
    my_id = me.get("id")
    playlists = []
    url = "/me/playlists"
    query = {"limit": 50}
    while url and len(playlists) < 500:
        page = api("GET", url, token, query=query) or {}
        for p in page.get("items") or []:
            if not p:
                continue
            owner = (p.get("owner") or {}).get("id")
            if owner == my_id or p.get("collaborative"):
                playlists.append({"id": p["id"], "name": p.get("name") or "Untitled"})
        url = page.get("next")
        query = None
    return {"success": True, "track": track, "playlists": playlists}


# ------------------------------------------------------------------ add

def cmd_add(token, playlist_id, uri):
    pid = urllib.parse.quote(playlist_id, safe="")
    body = {"uris": [uri]}
    try:
        api("POST", f"/playlists/{pid}/items", token, body=body)
    except ApiError as e:
        if e.status != 404:
            raise
        # Older route, in case /items is not available for this app
        api("POST", f"/playlists/{pid}/tracks", token, body=body)
    return {"success": True, "message": "Added to playlist"}


# ------------------------------------------------------------------ watch (phone mode)

def _fetch_art(url):
    try:
        import urllib.request
        req = urllib.request.Request(url, headers={"User-Agent": "SpotifyMiniBar/1.0"})
        with urllib.request.urlopen(req, timeout=6) as resp:
            return base64.b64encode(resp.read()).decode("ascii")
    except Exception:
        return None


# ------------------------------------------------------------------ smart shuffle source

def _load_playlist_cache():
    try:
        with open(PLAYLIST_CACHE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _playlist_uris(token, playlist_id):
    """Track URIs of a playlist, cached on disk per playlist version (snapshot_id), so a playlist
    is only re-read after it has been edited. Returns None if Spotify won't share its contents."""
    pid = urllib.parse.quote(playlist_id, safe="")
    try:
        meta = api("GET", f"/playlists/{pid}", token, query={"fields": "snapshot_id"}) or {}
    except ApiError:
        return None
    snap = meta.get("snapshot_id")
    cache = _load_playlist_cache()
    entry = cache.get(playlist_id)
    if entry and snap and entry.get("snapshot") == snap:
        return set(entry.get("uris") or [])
    uris = []
    url, query = f"/playlists/{pid}/items", {"fields": "items(track(uri),item(uri)),next", "limit": 100}
    try:
        while url and len(uris) < 10000:
            page = api("GET", url, token, query=query) or {}
            query = None
            for it in page.get("items") or []:
                tr = (it or {}).get("track") or (it or {}).get("item") or {}
                if tr.get("uri"):
                    uris.append(tr["uri"])
            url = page.get("next")
    except ApiError:
        return None
    cache[playlist_id] = {"snapshot": snap, "uris": uris}
    try:
        with open(PLAYLIST_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, separators=(",", ":"))
    except Exception:
        pass
    return set(uris)


def _track_source(token, st):
    """'smart' if Smart Shuffle added the current song, 'playlist' if it is from the playlist,
    None when unknown or not applicable. Spotify has no per-song flag, so with Smart Shuffle on
    a song that isn't in the playing playlist must be a recommendation."""
    if not st or not st.get("smart_shuffle"):
        return None
    ctx = st.get("context") or {}
    uri = (st.get("item") or {}).get("uri")
    if ctx.get("type") != "playlist" or not uri:
        return None
    playlist_id = ctx.get("uri", "").split(":")[-1]
    members = _playlist_uris(token, playlist_id)
    if members is None:
        return None
    return "playlist" if uri in members else "smart"


def cmd_source(token):
    st = api("GET", "/me/player", token)
    if not st or not st.get("item"):
        return {"success": True, "source": None, "title": ""}
    return {"success": True, "source": _track_source(token, st), "title": st["item"].get("name", "")}


def _player_state(token, art_cache):
    st = api("GET", "/me/player", token)  # None (204) when nothing is active anywhere
    if not st or not st.get("item"):
        art_cache.clear()
        return {"type": "state", "active": False}
    item = st["item"]
    # Smart Shuffle source: worked out once per song (and when shuffle mode changes)
    src_key = (item.get("uri"), st.get("smart_shuffle"), (st.get("context") or {}).get("uri"))
    if art_cache.get("src_key") != src_key:
        art_cache["src_key"] = src_key
        art_cache["source"] = _track_source(token, st)
    device = st.get("device") or {}
    images = (item.get("album") or {}).get("images") or []
    # Smallest image that is still at least 64px (the bar shows art at 44-52px)
    img = None
    for im in sorted(images, key=lambda i: i.get("width") or 0):
        if (im.get("width") or 0) >= 64:
            img = im
            break
    if not img and images:
        img = images[0]
    url = img["url"] if img else None
    art_changed = art_cache.get("url") != url
    if art_changed:
        art_cache["url"] = url
    state = {
        "type": "state",
        "active": True,
        "is_playing": bool(st.get("is_playing")),
        "title": item.get("name", ""),
        "artist": ", ".join(a.get("name", "") for a in item.get("artists", [])),
        "album": (item.get("album") or {}).get("name", ""),
        "position_sec": (st.get("progress_ms") or 0) / 1000.0,
        "duration_sec": (item.get("duration_ms") or 0) / 1000.0,
        "device_name": device.get("name", ""),
        "device_type": device.get("type", ""),
        "volume_percent": device.get("volume_percent"),
        "supports_volume": device.get("supports_volume", False),
        "source": art_cache.get("source"),
    }
    if art_changed:
        # Cover bytes cross the pipe only when the album art actually changes
        state["art_b64"] = _fetch_art(url) if url else None
    return state


def _send_control(token, cmd, arg, last_playing):
    if cmd == "toggle_play":
        api("PUT", "/me/player/pause" if last_playing else "/me/player/play", token)
    elif cmd == "next":
        api("POST", "/me/player/next", token)
    elif cmd == "prev":
        api("POST", "/me/player/previous", token)
    elif cmd == "volume" and arg is not None:
        api("PUT", "/me/player/volume", token, query={"volume_percent": max(0, min(100, int(arg)))})
    elif cmd == "seek" and arg is not None:
        api("PUT", "/me/player/seek", token, query={"position_ms": int(float(arg) * 1000)})


def _trim_memory():
    try:
        import ctypes
        ctypes.windll.psapi.EmptyWorkingSet(ctypes.windll.kernel32.GetCurrentProcess())
    except Exception:
        pass


def _next_delay(state, interval):
    """Check every `interval` s, but come back ~1.5 s after the current song should end."""
    if state.get("active") and state.get("is_playing"):
        remaining = state.get("duration_sec", 0) - state.get("position_sec", 0)
        if remaining > 0:
            return max(1.0, min(interval, remaining + 1.5))
    return interval


def cmd_watch(client_id, interval=10.0):
    import queue as _queue
    cmds = _queue.Queue()

    def stdin_reader():
        # Parent closes stdin (or dies) -> EOF -> stop watching
        for line in sys.stdin:
            parts = line.strip().split()
            if parts:
                cmds.put((parts[0], parts[1] if len(parts) > 1 else None))
        cmds.put(("quit", None))

    threading.Thread(target=stdin_reader, daemon=True).start()
    art_cache = {}
    last_playing = False
    next_poll = 0.0
    while True:
        timeout = max(0.0, next_poll - time.time())
        try:
            cmd, arg = cmds.get(timeout=timeout)
        except _queue.Empty:
            cmd, arg = None, None
        if cmd == "quit":
            return
        try:
            token = get_access_token(client_id)
            if not token:
                out({"type": "error", "need_login": True, "message": "Spotify sign-in needed"})
                return
            if cmd:
                _send_control(token, cmd, arg, last_playing)
                next_poll = time.time() + 0.6  # Refresh soon so the bar reflects the change
                continue
            state = _player_state(token, art_cache)
            last_playing = state.get("is_playing", False)
            out(state)
            next_poll = time.time() + _next_delay(state, interval)
            _trim_memory()
        except ApiError as e:
            if e.status == 401:
                out({"type": "error", "need_login": True, "message": "Spotify sign-in expired"})
                return
            if e.status == 429:
                next_poll = time.time() + 15
            else:
                out({"type": "error", "message": f"Spotify error {e.status}"})
                next_poll = time.time() + interval * 2
        except Exception:
            next_poll = time.time() + interval * 2


def main():
    args = sys.argv[1:]
    cmd = args[0] if args else ""
    client_id = get_client_id()
    if not client_id:
        out({"success": False, "need_client_id": True, "message": "Add spotify_client_id to config.json"})
        return
    try:
        if cmd == "login":
            out(cmd_login(client_id))
            return
        if cmd == "watch":
            cmd_watch(client_id)
            return

        token = get_access_token(client_id)
        if not token:
            out({"success": False, "need_login": True, "message": "Spotify sign-in needed"})
            return

        if cmd == "list":
            title = args[1] if len(args) > 1 else ""
            artist = args[2] if len(args) > 2 else ""
            out(cmd_list(token, title, artist))
        elif cmd == "source":
            out(cmd_source(token))
        elif cmd == "add" and len(args) >= 3:
            out(cmd_add(token, args[1], args[2]))
        else:
            out({"success": False, "message": "Unknown command"})
    except ApiError as e:
        if e.status == 401:
            out({"success": False, "need_login": True, "message": "Spotify sign-in expired"})
        elif e.status == 403:
            out({"success": False, "message": "Spotify refused (Premium/app access?)"})
        elif e.status == 429:
            out({"success": False, "message": "Spotify rate limit, try again soon"})
        else:
            out({"success": False, "message": f"Spotify error {e.status}: {e.message}"[:60]})
    except Exception as e:
        out({"success": False, "message": str(e)[:60]})


if __name__ == "__main__":
    main()
