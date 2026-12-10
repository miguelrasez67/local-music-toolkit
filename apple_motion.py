"""Portada animada de Apple Music (motion art) como fallback de Canvas."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from ytdlp_config import _http_get, _ssl_contexts, limpiar_nombre_carpeta

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0.0.0 Safari/537.36"
)
_lock = threading.Lock()
_token_cache: dict = {"token": "", "expira": 0.0}
_isrc_cache: dict[str, str] = {}
_ISRC_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{3}\d{7}$", re.I)


def _urlopen(req: urllib.request.Request, timeout: int = 20):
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


def _http_json(url: str, headers: dict | None = None, timeout: int = 20) -> dict:
    h = {
        "User-Agent": _UA,
        "Accept": "application/json",
        "Origin": "https://music.apple.com",
        "Referer": "https://music.apple.com/",
    }
    if headers:
        h.update(headers)
    last_err: Exception | None = None
    for intento in range(5):
        req = urllib.request.Request(url, headers=h)
        try:
            with _urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last_err = e
            # 429 / 503: Apple corta en playlists largas
            if e.code in (429, 500, 502, 503):
                time.sleep(0.8 * (2**intento))
                continue
            raise
        except Exception as e:
            last_err = e
            time.sleep(0.4 * (intento + 1))
    if last_err:
        raise last_err
    raise RuntimeError("Apple Music API sin respuesta")


def _obtener_token_apple() -> str:
    with _lock:
        if _token_cache["token"] and time.time() < _token_cache["expira"]:
            return _token_cache["token"]

    # Token embebido en el JS del web player
    html = _http_get("https://music.apple.com/us/browse", timeout=20).decode("utf-8", "replace")
    m = re.search(r'crossorigin src="(/assets/index[^"]+\.js)"', html)
    if not m:
        raise RuntimeError("No se pudo localizar el JS de Apple Music")
    js = _http_get("https://music.apple.com" + m.group(1), timeout=30).decode("utf-8", "replace")
    jwts = re.findall(
        r"eyJ[A-Za-z0-9\-_]+\.[A-Za-z0-9\-_]+\.[A-Za-z0-9\-_]+",
        js,
    )
    token = ""
    for jwt in jwts:
        try:
            header_b64 = jwt.split(".")[0]
            pad = "=" * (-len(header_b64) % 4)
            header = json.loads(base64.urlsafe_b64decode(header_b64 + pad))
            if header.get("kid") == "WebPlayKid":
                token = jwt
                break
        except Exception:
            continue
    if not token and jwts:
        token = jwts[0]
    if not token:
        raise RuntimeError("No se obtuvo token de Apple Music")

    with _lock:
        _token_cache["token"] = token
        _token_cache["expira"] = time.time() + 3500
    return token


def _auth_headers() -> dict:
    return {"Authorization": f"Bearer {_obtener_token_apple()}"}


def _norm(s: str) -> str:
    s = (s or "").lower().strip()
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"\[[^\]]*\]", " ", s)
    # DJ's → djs (no "dj s")
    s = re.sub(r"['’`]", "", s)
    s = re.sub(r"[^\w\s]", " ", s, flags=re.UNICODE)
    return re.sub(r"\s+", " ", s).strip()


def _titulo_sin_feat(s: str) -> str:
    t = (s or "").strip()
    t = re.sub(
        r"[\(\[]\s*(feat\.?|ft\.?|with)\s+.*?[\)\]]",
        "",
        t,
        flags=re.I,
    )
    return t.strip(" -")


def _es_reissue_sin_preferir(nombre_album: str) -> bool:
    n = _norm(nombre_album)
    return bool(
        re.search(
            r"\b(anniversary|deluxe|expanded|remaster(ed)?|edition|bonus)\b",
            n,
        )
    )


def _score_album_match(artista: str, album: str, item: dict) -> int:
    attrs = item.get("attributes") or {}
    a = _norm(attrs.get("artistName") or "")
    n = _norm(attrs.get("name") or "")
    na, nal = _norm(artista), _norm(album)
    score = 0
    if nal and (nal == n or nal in n or n in nal):
        score += 50
    if na and (na == a or na in a or a in na):
        score += 40
    for tok in nal.split():
        if len(tok) > 2 and tok in n:
            score += 3
    for tok in na.split():
        if len(tok) > 2 and tok in a:
            score += 2
    # Prefiere el álbum original frente a 10th Anniversary / deluxe sin motion
    if _es_reissue_sin_preferir(attrs.get("name") or ""):
        score -= 15
    return score


def buscar_albumes_apple(
    artista: str,
    album: str,
    storefront: str = "us",
    limit: int = 8,
) -> list[dict]:
    """Lista de álbumes candidatos ordenados por score."""
    artista = (artista or "").strip()
    album = (album or "").strip()
    if not artista and not album:
        return []
    term = " ".join(p for p in (artista, album) if p)
    params = urllib.parse.urlencode({
        "term": term,
        "types": "albums",
        "limit": max(1, min(int(limit or 8), 15)),
    })
    url = f"https://amp-api.music.apple.com/v1/catalog/{storefront}/search?{params}"
    try:
        data = _http_json(url, headers=_auth_headers())
    except Exception:
        return []
    items = (((data.get("results") or {}).get("albums") or {}).get("data")) or []
    if not items:
        return []
    puntuados = [(_score_album_match(artista, album, it), it) for it in items]
    puntuados.sort(key=lambda x: x[0], reverse=True)
    return [it for sc, it in puntuados if sc >= 10] or [items[0]]


def buscar_album_apple(
    artista: str,
    album: str,
    storefront: str = "us",
) -> dict | None:
    """Busca un álbum en el catálogo de Apple Music."""
    cands = buscar_albumes_apple(artista, album, storefront=storefront)
    return cands[0] if cands else None


def _m3u8_desde_album_json(album_json: dict) -> str:
    try:
        attrs = album_json["data"][0]["attributes"]
        editorial = attrs.get("editorialVideo") or {}
    except (KeyError, IndexError, TypeError):
        return ""
    for key in (
        "motionDetailSquare",
        "motionSquareVideo1x1",
        "motionDetailTall",
        "motionTallVideo3x4",
    ):
        node = editorial.get(key) or {}
        url = (node.get("video") or "").strip()
        if url:
            return url
    return ""


def _m3u8_por_album_id(album_id: str, storefront: str = "us") -> str:
    aid = (album_id or "").strip()
    if not aid:
        return ""
    params = urllib.parse.urlencode({"extend": "editorialVideo"})
    url = f"https://amp-api.music.apple.com/v1/catalog/{storefront}/albums/{aid}?{params}"
    try:
        data = _http_json(url, headers=_auth_headers())
    except Exception:
        return ""
    return _m3u8_desde_album_json(data)


def url_motion_album_apple(
    artista: str = "",
    album: str = "",
    storefront: str = "us",
) -> str:
    """Devuelve URL m3u8 del motion art, o ''. Prueba varios candidatos (evita reissues sin video)."""
    cands = buscar_albumes_apple(artista, album, storefront=storefront, limit=10)
    for it in cands[:6]:
        m3u8 = _m3u8_por_album_id(it.get("id") or "", storefront=storefront)
        if m3u8:
            return m3u8
    return ""


def buscar_cancion_apple(
    artista: str,
    cancion: str,
    storefront: str = "us",
) -> dict | None:
    """Busca una canción y devuelve {song, album_name, album_id}."""
    artista = (artista or "").strip()
    cancion = (cancion or "").strip()
    if not artista and not cancion:
        return None
    cancion_q = _titulo_sin_feat(cancion) or cancion
    term = " ".join(p for p in (cancion_q, artista) if p)
    params = urllib.parse.urlencode({
        "term": term,
        "types": "songs",
        "limit": 12,
        "include[songs]": "albums",
    })
    url = f"https://amp-api.music.apple.com/v1/catalog/{storefront}/search?{params}"
    try:
        data = _http_json(url, headers=_auth_headers())
    except Exception:
        return None
    items = (((data.get("results") or {}).get("songs") or {}).get("data")) or []
    if not items:
        return None

    na, nc = _norm(artista), _norm(cancion_q)
    mejor = None
    mejor_score = -1
    for it in items:
        attrs = it.get("attributes") or {}
        a = _norm(attrs.get("artistName") or "")
        n = _norm(attrs.get("name") or "")
        score = 0
        if nc and (nc == n or nc in n or n in nc):
            score += 50
        if na and (na == a or na in a or a in na):
            score += 40
        # Penaliza mixes DJ (no canciones cuyo título empieza con DJ's)
        album_n = _norm(attrs.get("albumName") or "")
        if "dj mix" in album_n or album_n.endswith(" mixed"):
            score -= 25
        if n.startswith("mixed ") or " continuous mix" in n:
            score -= 25
        for tok in nc.split():
            if len(tok) > 2 and tok in n:
                score += 3
        # Evita elegir single de otra versión si hay feat distinto
        if score > mejor_score:
            mejor_score = score
            mejor = it
    if not mejor or mejor_score < 25:
        return None
    attrs = mejor.get("attributes") or {}
    album_name = (attrs.get("albumName") or "").strip()
    album_id = ""
    rel = ((mejor.get("relationships") or {}).get("albums") or {}).get("data") or []
    if rel and isinstance(rel[0], dict):
        album_id = (rel[0].get("id") or "").strip()
    isrc = _normalizar_isrc(attrs.get("isrc") or "")
    return {
        "song": mejor,
        "album_name": album_name,
        "album_id": album_id,
        "artista": (attrs.get("artistName") or "").strip(),
        "cancion": (attrs.get("name") or "").strip(),
        "isrc": isrc,
        "duracion": int(round(int(attrs.get("durationInMillis") or 0) / 1000.0))
        if attrs.get("durationInMillis")
        else 0,
    }


def _normalizar_isrc(valor: str) -> str:
    s = (valor or "").strip().strip('"').strip("'").upper()
    return s if _ISRC_RE.fullmatch(s) else ""


def obtener_isrc_apple(
    artista: str = "",
    cancion: str = "",
    storefront: str = "us",
) -> str:
    """
    ISRC vía catálogo Apple Music (search songs).
    Útil si Spotify no tiene sp_dc / falló el metadata.
    """
    artista = (artista or "").strip()
    cancion = (cancion or "").strip()
    if not artista and not cancion:
        return ""
    key = f"{artista.casefold()}|{cancion.casefold()}|{storefront}"
    with _lock:
        if key in _isrc_cache:
            return _isrc_cache[key]
    try:
        found = buscar_cancion_apple(artista, cancion, storefront=storefront)
    except Exception:
        found = None
    isrc = _normalizar_isrc((found or {}).get("isrc") or "")
    with _lock:
        _isrc_cache[key] = isrc
    return isrc


def url_motion_para_pista_apple(
    artista: str = "",
    cancion: str = "",
    album: str = "",
    storefront: str = "us",
) -> str:
    """
    Motion art para una pista.
    Si hay canción, el álbum lo decide la búsqueda de la canción (evita
    meter motion de otro disco / anniversary equivocado).
    El parámetro album solo es fallback si no hay canción o no se encuentra.
    """
    cancion = (cancion or "").strip()
    album = (album or "").strip()

    if cancion:
        found = buscar_cancion_apple(artista, cancion, storefront=storefront)
        if found:
            album_id = found.get("album_id") or ""
            if album_id:
                m3u8 = _m3u8_por_album_id(album_id, storefront=storefront)
                if m3u8:
                    return m3u8
            album_name = found.get("album_name") or ""
            if album_name:
                m3u8 = url_motion_album_apple(
                    artista=found.get("artista") or artista,
                    album=album_name,
                    storefront=storefront,
                )
                if m3u8:
                    return m3u8

    if album:
        return url_motion_album_apple(
            artista=artista, album=album, storefront=storefront
        )
    return ""


def _ffmpeg_bin() -> str:
    return shutil.which("ffmpeg") or "ffmpeg"


def descargar_motion_apple_a_archivo(
    destino_mp4: str,
    artista: str = "",
    album: str = "",
    cancion: str = "",
) -> str | None:
    """
    Descarga la portada animada de Apple Music a destino_mp4.
    Si hay canción (playlists/singles), busca el álbum de esa pista.
    Devuelve la ruta o None.
    """
    if (cancion or "").strip():
        m3u8_url = url_motion_para_pista_apple(
            artista=artista, cancion=cancion, album=album
        )
    else:
        m3u8_url = url_motion_album_apple(artista=artista, album=album)
    if not m3u8_url:
        return None

    os.makedirs(os.path.dirname(os.path.abspath(destino_mp4)) or ".", exist_ok=True)
    # Preferir variante de calidad media automáticamente (-map 0:v:0 suele ser la primera)
    cmd = [
        _ffmpeg_bin(),
        "-y",
        "-loglevel", "error",
        "-i", m3u8_url,
        "-c", "copy",
        "-bsf:a", "aac_adtstoasc",
        destino_mp4,
    ]
    try:
        subprocess.run(cmd, check=True, timeout=180)
    except Exception:
        # Reintento sin bitstream filter
        cmd2 = [
            _ffmpeg_bin(),
            "-y",
            "-loglevel", "error",
            "-i", m3u8_url,
            "-c", "copy",
            destino_mp4,
        ]
        try:
            subprocess.run(cmd2, check=True, timeout=180)
        except Exception:
            return None

    if not os.path.isfile(destino_mp4) or os.path.getsize(destino_mp4) < 1000:
        try:
            os.remove(destino_mp4)
        except OSError:
            pass
        return None
    return destino_mp4


def aplicar_motion_apple_a_carpetas(
    carpetas: list[str],
    artista: str = "",
    album: str = "",
    nombre_archivo: str = "canvas.mp4",
) -> list[str]:
    """
    Descarga una vez el motion de Apple y lo copia a cada carpeta de canción.
    Devuelve lista de rutas escritas.
    """
    carpetas = [c for c in carpetas if c]
    if not carpetas:
        return []

    with tempfile.TemporaryDirectory(prefix="apple_motion_") as tmp:
        tmp_mp4 = os.path.join(tmp, "motion.mp4")
        fuente = descargar_motion_apple_a_archivo(
            tmp_mp4, artista=artista, album=album
        )
        if not fuente:
            return []
        escritos = []
        for carpeta in carpetas:
            try:
                os.makedirs(carpeta, exist_ok=True)
                dest = os.path.join(carpeta, nombre_archivo)
                shutil.copy2(fuente, dest)
                escritos.append(dest)
            except OSError:
                continue
        return escritos
