"""Descarga del Canvas de Spotify (animación en loop) si la pista lo tiene."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import struct
import threading
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request

from ytdlp_config import _http_get, _ssl_contexts


def _urlopen(req: urllib.request.Request, timeout: int = 15):
    """urlopen con fallback si falla el certificado SSL local."""
    last_error = None
    for ctx in _ssl_contexts():
        try:
            return urllib.request.urlopen(req, timeout=timeout, context=ctx)
        except urllib.error.URLError as e:
            last_error = e
            msg = str(e).upper()
            if "CERTIFICATE" not in msg and "SSL" not in msg:
                raise
    raise last_error  # type: ignore[misc]

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0.0.0 Safari/537.36"
)
_SECRETS_URLS = (
    "https://git.gay/thereallo/totp-secrets/raw/branch/main/secrets/secretDict.json",
    "https://raw.githubusercontent.com/xyloflake/spot-secrets-go/main/secrets/secretDict.json",
)
# Fallback embebido (web player ~ene 2026). Spotify rota esto de vez en cuando.
_FALLBACK_SECRET = [
    44, 55, 47, 42, 70, 40, 34, 114, 76, 74, 50, 111, 120, 97, 75, 76,
    94, 102, 43, 69, 49, 120, 118, 80, 64, 78,
]
_FALLBACK_VER = "61"

_lock = threading.Lock()
_token_cache: dict = {
    "token": "",
    "expira": 0.0,
    "sp_dc": "",
    "client_id": "",
    "client_token": "",
    "client_token_expira": 0.0,
}
_totp_cache: dict = {"secret_b32": "", "ver": "", "fetched": 0.0}
# Hash Pathfinder searchTracks (rota con el web player; si falla se puede actualizar)
_SEARCH_TRACKS_HASH = "b02683192a98dde7966b5e6655a79eeb62713eab703eda9902c932818dd52751"
_B62 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
_ISRC_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{3}\d{7}$", re.I)
_isrc_cache: dict[str, str] = {}
_isrc_lock = threading.Lock()


def _ruta_base() -> str:
    return os.path.dirname(os.path.abspath(__file__))


def _extraer_sp_dc(texto: str) -> str:
    """Acepta solo el valor, 'sp_dc=...' o un Cookie header completo."""
    s = (texto or "").strip().strip('"').strip("'")
    if not s:
        return ""
    # Cookie header: sp_t=...; sp_dc=XXXX; sp_key=...
    m = re.search(r"(?:^|[;\s])sp_dc=([^;\s]+)", s, re.I)
    if m:
        return m.group(1).strip()
    if s.lower().startswith("sp_dc="):
        return s.split("=", 1)[1].strip()
    # Valor suelto (no parece otra cookie sp_*)
    if "=" not in s and "sp_t=" not in s.lower():
        return s
    return ""


def leer_sp_dc() -> str:
    """Lee SP_DC desde env, sp_dc.txt o .env local."""
    for key in ("SP_DC", "SP_DC_COOKIE"):
        v = _extraer_sp_dc(os.environ.get(key) or "")
        if v:
            return v

    for nombre in ("sp_dc.txt", ".sp_dc", ".env"):
        ruta = os.path.join(_ruta_base(), nombre)
        if not os.path.isfile(ruta):
            continue
        try:
            with open(ruta, encoding="utf-8") as f:
                contenido = f.read()
            # Primero intenta extraer sp_dc de todo el archivo
            v = _extraer_sp_dc(contenido.replace("\n", "; "))
            if v:
                return v
            for line in contenido.splitlines():
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                v = _extraer_sp_dc(s)
                if v:
                    return v
        except OSError:
            continue
    return ""


def canvas_disponible_config() -> bool:
    return bool(leer_sp_dc())


def _xor_secret(data: list[int]) -> str:
    mapped = [value ^ ((index % 33) + 9) for index, value in enumerate(data)]
    hex_data = "".join(map(str, mapped)).encode("utf-8").hex()
    return base64.b32encode(bytes.fromhex(hex_data)).decode("utf-8").rstrip("=")


def _totp(secret_b32: str, timestamp_s: int, digits: int = 6, interval: int = 30) -> str:
    pad = "=" * ((8 - len(secret_b32) % 8) % 8)
    key = base64.b32decode(secret_b32 + pad, casefold=True)
    counter = int(timestamp_s) // interval
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10**digits)
    return f"{code:0{digits}d}"


def _asegurar_totp() -> tuple[str, str]:
    now = time.time()
    with _lock:
        if _totp_cache["secret_b32"] and now - _totp_cache["fetched"] < 3600:
            return _totp_cache["secret_b32"], _totp_cache["ver"]

    secret_b32 = _xor_secret(_FALLBACK_SECRET)
    ver = _FALLBACK_VER
    for url in _SECRETS_URLS:
        try:
            raw = _http_get(url, timeout=12)
            secrets = json.loads(raw.decode("utf-8"))
            if isinstance(secrets, dict) and secrets:
                newest = str(max(int(k) for k in secrets.keys()))
                data = secrets.get(newest)
                if isinstance(data, list) and data:
                    secret_b32 = _xor_secret([int(x) for x in data])
                    ver = newest
                    break
        except Exception:
            continue

    with _lock:
        _totp_cache["secret_b32"] = secret_b32
        _totp_cache["ver"] = ver
        _totp_cache["fetched"] = now
    return secret_b32, ver


def _server_time_ms(sp_dc: str) -> int:
    req = urllib.request.Request(
        "https://open.spotify.com/api/server-time",
        headers={
            "User-Agent": _UA,
            "Accept": "application/json",
            "Origin": "https://open.spotify.com",
            "Referer": "https://open.spotify.com/",
            "Cookie": f"sp_dc={sp_dc}",
        },
    )
    try:
        with _urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        st = int(data.get("serverTime") or 0)
        if st:
            return st * 1000
    except Exception:
        pass
    return int(time.time() * 1000)


def _obtener_sesion(sp_dc: str) -> dict:
    """Devuelve accessToken + clientId (y cachea)."""
    with _lock:
        if (
            _token_cache["token"]
            and _token_cache["sp_dc"] == sp_dc
            and time.time() < _token_cache["expira"] - 60
        ):
            return {
                "token": _token_cache["token"],
                "client_id": _token_cache["client_id"],
            }

    secret_b32, ver = _asegurar_totp()
    local_ms = int(time.time() * 1000)
    server_ms = _server_time_ms(sp_dc)
    params = {
        "reason": "init",
        "productType": "web-player",
        "totp": _totp(secret_b32, local_ms // 1000),
        "totpVer": ver,
        "totpServer": _totp(secret_b32, server_ms // 1000),
    }
    url = "https://open.spotify.com/api/token?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _UA,
            "Accept": "application/json",
            "Origin": "https://open.spotify.com",
            "Referer": "https://open.spotify.com/",
            "Cookie": f"sp_dc={sp_dc}",
        },
    )
    with _urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    token = (data.get("accessToken") or "").strip()
    client_id = (data.get("clientId") or "").strip()
    if not token:
        raise RuntimeError("Spotify no devolvió accessToken (revisa sp_dc)")
    expira_ms = float(data.get("accessTokenExpirationTimestampMs") or 0)
    expira = (expira_ms / 1000.0) if expira_ms else time.time() + 3300
    with _lock:
        _token_cache["token"] = token
        _token_cache["expira"] = expira
        _token_cache["sp_dc"] = sp_dc
        _token_cache["client_id"] = client_id
        _token_cache["client_token"] = ""
        _token_cache["client_token_expira"] = 0.0
    return {"token": token, "client_id": client_id}


def _obtener_access_token(sp_dc: str) -> str:
    return _obtener_sesion(sp_dc)["token"]


def _obtener_client_token(sp_dc: str) -> str:
    ses = _obtener_sesion(sp_dc)
    with _lock:
        if (
            _token_cache["client_token"]
            and _token_cache["sp_dc"] == sp_dc
            and time.time() < _token_cache["client_token_expira"] - 60
        ):
            return _token_cache["client_token"]

    body = json.dumps({
        "client_data": {
            "client_version": "1.2.70.0",
            "client_id": ses.get("client_id") or "",
            "js_sdk_data": {
                "device_brand": "unknown",
                "device_model": "unknown",
                "os": "windows",
                "os_version": "10",
                "device_id": str(uuid.uuid4()),
                "device_type": "computer",
            },
        }
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://clienttoken.spotify.com/v1/clienttoken",
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": _UA,
        },
    )
    with _urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    token = ((data.get("granted_token") or {}).get("token") or "").strip()
    if not token:
        raise RuntimeError("No se obtuvo client-token de Spotify")
    expires = int((data.get("granted_token") or {}).get("expires_after_seconds") or 3600)
    with _lock:
        _token_cache["client_token"] = token
        _token_cache["client_token_expira"] = time.time() + max(300, expires)
    return token


def _norm_txt(s: str) -> str:
    s = (s or "").lower().strip()
    s = s.replace("&", " and ")
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"\[[^\]]*\]", " ", s)
    s = re.sub(r"[^\w\s]", " ", s, flags=re.UNICODE)
    return re.sub(r"\s+", " ", s).strip()


def buscar_spotify_track(
    artista: str = "",
    cancion: str = "",
    duracion: int | float | None = None,
) -> dict | None:
    """
    Busca un track en Spotify por artista/canción (Pathfinder).
    Devuelve {id, uri, nombre, artista, duracion, album} o None.
    Requiere sp_dc.
    """
    artista = (artista or "").strip()
    cancion = (cancion or "").strip()
    if not artista and not cancion:
        return None
    sp_dc = leer_sp_dc()
    if not sp_dc:
        return None

    try:
        access = _obtener_access_token(sp_dc)
        client_tok = _obtener_client_token(sp_dc)
    except Exception:
        return None

    term = " ".join(p for p in (cancion, artista) if p)
    variables = {
        "searchTerm": term,
        "offset": 0,
        "limit": 10,
        "numberOfTopResults": 5,
        "includeAudiobooks": False,
    }
    payload = {
        "variables": variables,
        "operationName": "searchTracks",
        "extensions": {
            "persistedQuery": {
                "version": 1,
                "sha256Hash": _SEARCH_TRACKS_HASH,
            }
        },
    }
    req = urllib.request.Request(
        "https://api-partner.spotify.com/pathfinder/v2/query",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {access}",
            "client-token": client_tok,
            "Content-Type": "application/json;charset=UTF-8",
            "Accept": "application/json",
            "App-Platform": "WebPlayer",
            "User-Agent": _UA,
            "Origin": "https://open.spotify.com",
            "Referer": "https://open.spotify.com/",
        },
    )
    try:
        with _urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None

    items = (
        (((data.get("data") or {}).get("searchV2") or {}).get("tracksV2") or {}).get("items")
        or []
    )
    if not items:
        return None

    na, nc = _norm_txt(artista), _norm_txt(cancion)
    objetivo = float(duracion or 0)
    mejor = None
    mejor_score = -10_000
    for it in items:
        d = ((it.get("item") or {}).get("data") or {})
        if (d.get("__typename") or "") not in ("Track", ""):
            # a veces viene TrackResponseWrapper ya desempaquetado arriba
            pass
        nombre = d.get("name") or ""
        uri = d.get("uri") or ""
        if not uri.startswith("spotify:track:"):
            continue
        arts = ((d.get("artists") or {}).get("items")) or []
        art_names = [
            ((a.get("profile") or {}).get("name") or "").strip()
            for a in arts
        ]
        art_join = ", ".join(p for p in art_names if p)
        dur_ms = 0
        dur_node = d.get("duration")
        if isinstance(dur_node, dict):
            dur_ms = int(dur_node.get("totalMilliseconds") or 0)
        elif isinstance(dur_node, (int, float)):
            dur_ms = int(dur_node)
        dur_sec = int(round(dur_ms / 1000.0)) if dur_ms else 0
        album = ((d.get("albumOfTrack") or {}).get("name") or "").strip()

        score = 0
        nn, nart = _norm_txt(nombre), _norm_txt(art_join)
        if nc and (nc == nn or nc in nn or nn in nc):
            score += 50
        if na and (na == nart or na in nart or nart in na or any(na in _norm_txt(a) for a in art_names)):
            score += 40
        if objetivo > 0 and dur_sec > 0:
            diff = abs(dur_sec - objetivo)
            if diff <= 2:
                score += 30
            elif diff <= 5:
                score += 18
            elif diff <= 12:
                score += 5
            else:
                score -= 25
        if score > mejor_score:
            mejor_score = score
            mejor = {
                "id": uri.split(":")[-1],
                "uri": uri,
                "nombre": nombre,
                "artista": art_names[0] if art_names else art_join,
                "duracion": dur_sec,
                "album": album,
                "isrc": "",
            }

    if not mejor or mejor_score < 30:
        return None
    # ISRC para búsqueda exacta en YouTube
    try:
        mejor["isrc"] = obtener_isrc_spotify(mejor.get("id") or "") or ""
    except Exception:
        mejor["isrc"] = ""
    return mejor


def buscar_spotify_track_id(
    artista: str = "",
    cancion: str = "",
    duracion: int | float | None = None,
) -> str:
    info = buscar_spotify_track(artista=artista, cancion=cancion, duracion=duracion)
    return (info or {}).get("id") or ""


def _spotify_track_id_a_gid(track_id: str) -> str:
    """Convierte spotify track id (base62) a GID hex de 32 chars."""
    tid = (track_id or "").strip()
    if tid.startswith("spotify:track:"):
        tid = tid.split(":")[-1]
    if not tid:
        return ""
    n = 0
    for c in tid:
        idx = _B62.find(c)
        if idx < 0:
            return ""
        n = n * 62 + idx
    return n.to_bytes(16, "big").hex()


def normalizar_isrc(valor: str) -> str:
    s = (valor or "").strip().strip('"').strip("'").upper()
    return s if _ISRC_RE.fullmatch(s) else ""


def obtener_isrc_spotify(track_id: str, sp_dc: str | None = None) -> str:
    """
    ISRC de una pista vía metadata spclient (no Web API).
    Requiere sp_dc. Cachea por track_id.
    """
    tid = (track_id or "").strip()
    if tid.startswith("spotify:track:"):
        tid = tid.split(":")[-1]
    if not tid:
        return ""

    with _isrc_lock:
        if tid in _isrc_cache:
            return _isrc_cache[tid]

    cookie = (sp_dc or "").strip() or leer_sp_dc()
    if not cookie:
        return ""

    gid = _spotify_track_id_a_gid(tid)
    if not gid:
        return ""

    try:
        access = _obtener_access_token(cookie)
    except Exception:
        return ""

    url = f"https://spclient.wg.spotify.com/metadata/4/track/{gid}"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {access}",
            "Accept": "application/json",
            "App-Platform": "WebPlayer",
            "User-Agent": _UA,
            "Origin": "https://open.spotify.com",
            "Referer": "https://open.spotify.com/",
        },
    )
    try:
        with _urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return ""

    isrc = ""
    for ext in data.get("external_id") or []:
        if not isinstance(ext, dict):
            continue
        if str(ext.get("type") or "").lower() == "isrc":
            isrc = normalizar_isrc(str(ext.get("id") or ""))
            if isrc:
                break

    with _isrc_lock:
        _isrc_cache[tid] = isrc
    return isrc


def _protobuf_canvas_request(track_uri: str) -> bytes:
    """EntityCanvazRequest / CanvasRequest mínimo: tracks { track_uri }."""
    uri_b = track_uri.encode("utf-8")
    inner = bytes([0x0A, len(uri_b)]) + uri_b  # field 1 string
    return bytes([0x0A, len(inner)]) + inner  # field 1 message


def _extraer_urls_canvas(data: bytes) -> list[str]:
    urls = re.findall(rb"https://canvaz\.scdn\.co/[^\x00-\x1f\"'<>]+", data)
    out = []
    for u in urls:
        s = u.decode("utf-8", "ignore").rstrip(").,;")
        if s not in out:
            out.append(s)
    return out


def url_canvas_pista(track_id: str, sp_dc: str | None = None) -> str:
    """Devuelve URL MP4 del canvas o '' si no hay / no se puede."""
    tid = (track_id or "").strip()
    if not tid:
        return ""
    if tid.startswith("spotify:track:"):
        uri = tid
        tid = tid.split(":")[-1]
    else:
        uri = f"spotify:track:{tid}"

    cookie = (sp_dc if sp_dc is not None else leer_sp_dc()).strip()
    if not cookie:
        return ""

    try:
        token = _obtener_access_token(cookie)
    except Exception:
        return ""

    body = _protobuf_canvas_request(uri)
    req = urllib.request.Request(
        "https://spclient.wg.spotify.com/canvaz-cache/v0/canvases",
        data=body,
        method="POST",
        headers={
            "User-Agent": "Spotify/9.0.34.593 iOS/18.4 (iPhone15,3)",
            "Accept": "application/protobuf",
            "Content-Type": "application/x-protobuf",
            "Accept-Language": "en",
            "Authorization": f"Bearer {token}",
        },
    )
    try:
        with _urlopen(req, timeout=15) as resp:
            data = resp.read()
    except urllib.error.HTTPError:
        return ""
    except Exception:
        return ""

    urls = _extraer_urls_canvas(data)
    # Preferir .mp4 / .cnvs
    for u in urls:
        low = u.lower()
        if ".mp4" in low or ".cnvs" in low:
            return u
    return urls[0] if urls else ""


def descargar_canvas_pista(
    carpeta: str,
    spotify_track_id: str = "",
    nombre_base: str = "canvas",
    sp_dc: str | None = None,
) -> str | None:
    """
    Si la canción tiene Canvas, lo guarda como canvas.mp4 en la carpeta.
    Devuelve ruta o None.
    """
    tid = (spotify_track_id or "").strip()
    if not tid:
        return None
    url = url_canvas_pista(tid, sp_dc=sp_dc)
    if not url:
        return None

    os.makedirs(carpeta, exist_ok=True)
    try:
        data = _http_get(url, timeout=30)
    except Exception:
        return None
    if not data or len(data) < 100:
        return None

    ext = ".mp4"
    low = url.lower().split("?", 1)[0]
    if low.endswith(".webm"):
        ext = ".webm"
    elif low.endswith(".gif"):
        ext = ".gif"
    elif low.endswith(".webp"):
        ext = ".webp"

    ruta = os.path.join(carpeta, f"{nombre_base}{ext}")
    with open(ruta, "wb") as f:
        f.write(data)
    return ruta
