"""Opciones compartidas de yt-dlp y resolución de links/búsquedas."""

import html as html_lib
import json
import re
import shutil
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed


def _js_runtimes():
    # yt-dlp usa Deno por defecto; en Windows suele estar Node instalado.
    if shutil.which("node"):
        return {"node": {}}
    return None


def opciones_base(**extra):
    """Devuelve opciones base recomendadas para YouTube."""
    opts = {
        "retries": 10,
        "fragment_retries": 10,
        "noplaylist": True,
        # Acelera descargas DASH/HLS sin cambiar calidad
        "concurrent_fragment_downloads": 4,
        "http_chunk_size": 10 * 1024 * 1024,
    }
    js = _js_runtimes()
    if js:
        opts["js_runtimes"] = js
    opts.update(extra)
    return opts


def es_url_youtube(texto: str) -> bool:
    """True si el texto es un enlace/ID de YouTube usable por yt-dlp."""
    t = (texto or "").strip()
    if not t:
        return False
    if t.startswith(("ytsearch:", "ytsearch1:", "ytsearchdate:")):
        return True
    low = t.lower()
    if "youtube.com/" in low or "youtu.be/" in low or "music.youtube.com/" in low:
        return True
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", t):
        return True
    return False


def es_url_spotify(texto: str) -> bool:
    """True si el texto parece un enlace de Spotify."""
    t = (texto or "").strip().lower()
    if not t:
        return False
    return (
        "open.spotify.com/" in t
        or "spotify.link/" in t
        or "spotify.app.link/" in t
        or t.startswith("spotify:")
    )


def consulta_busqueda(artista: str = "", cancion: str = "", texto: str = "") -> str:
    """Arma el texto de búsqueda a partir de artista/canción o un texto libre."""
    artista = (artista or "").strip()
    cancion = (cancion or "").strip()
    texto = (texto or "").strip()

    if artista and cancion:
        return f"{artista} - {cancion}"
    if cancion:
        return cancion if not artista else f"{artista} {cancion}"
    if artista:
        return artista
    return texto


_ISRC_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{3}\d{7}$", re.I)


def normalizar_isrc(valor: str) -> str:
    s = (valor or "").strip().strip('"').strip("'").upper()
    return s if _ISRC_RE.fullmatch(s) else ""


def es_query_isrc(query: str) -> bool:
    """True si el query es un ISRC (con o sin comillas)."""
    return bool(normalizar_isrc(query or ""))


def consulta_isrc(isrc: str) -> str:
    """Query de YouTube para ISRC exacto: \"CODE\"."""
    code = normalizar_isrc(isrc)
    return f'"{code}"' if code else ""


def obtener_isrc_para_track(
    isrc: str = "",
    spotify_track_id: str = "",
    artista: str = "",
    cancion: str = "",
) -> str:
    """
    ISRC: valor dado → Spotify (track id) → Apple Music (artista/canción).
    """
    code = normalizar_isrc(isrc)
    if code:
        return code
    tid = (spotify_track_id or "").strip()
    if tid:
        try:
            from canvas import obtener_isrc_spotify

            code = normalizar_isrc(obtener_isrc_spotify(tid) or "")
            if code:
                return code
        except Exception:
            pass
    if (artista or "").strip() or (cancion or "").strip():
        try:
            from apple_motion import obtener_isrc_apple

            return normalizar_isrc(
                obtener_isrc_apple(
                    artista=(artista or "").strip(),
                    cancion=(cancion or "").strip(),
                )
                or ""
            )
        except Exception:
            return ""
    return ""


def consulta_youtube_pista(
    artista: str = "",
    cancion: str = "",
    texto: str = "",
    isrc: str = "",
    spotify_track_id: str = "",
) -> tuple[str, str]:
    """
    Prefiere ISRC entre comillas (match de master en YT).
    Devuelve (query, isrc_normalizado).
    """
    code = obtener_isrc_para_track(
        isrc=isrc,
        spotify_track_id=spotify_track_id,
        artista=artista,
        cancion=cancion,
    )
    if code:
        return consulta_isrc(code), code
    return consulta_busqueda(artista, cancion, texto), ""


def origen_busqueda_youtube_pista(
    artista: str = "",
    cancion: str = "",
    texto: str = "",
    isrc: str = "",
    spotify_track_id: str = "",
    candidatos: int | None = None,
) -> tuple[str, str, str]:
    """
    Devuelve (origen yt-dlp, query, isrc).
    Con ISRC usa ytsearch1 por defecto (el primer hit suele ser el master).
    """
    query, code = consulta_youtube_pista(
        artista=artista,
        cancion=cancion,
        texto=texto,
        isrc=isrc,
        spotify_track_id=spotify_track_id,
    )
    if not query:
        return "", "", ""
    n = candidatos
    if n is None:
        n = 1 if code else 5
    return origen_busqueda_youtube(query, candidatos=n), query, code


def duracion_a_segundos(valor) -> int:
    """Normaliza duración Spotify (ms) o segundos a enteros en segundos."""
    try:
        n = float(valor or 0)
    except (TypeError, ValueError):
        return 0
    if n <= 0:
        return 0
    # Spotify embed suele venir en milisegundos
    if n >= 1000:
        return int(round(n / 1000.0))
    return int(round(n))


def origen_busqueda_youtube(query: str, candidatos: int = 5) -> str:
    """ytsearchN: para poder elegir audio oficial vs music video."""
    q = (query or "").strip()
    if not q:
        return ""
    n = max(1, min(int(candidatos or 5), 10))
    return f"ytsearch{n}:{q}"


def _ssl_contexts():
    """Primero intenta SSL normal; si falla el cert, reintenta sin verificación."""
    yield None
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    yield ctx


def _http_get(url: str, timeout: int = 20) -> bytes:
    # User-Agent simple: con Chrome largo Spotify a veces sirve un shell sin og:tags.
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    last_error = None
    for ctx in _ssl_contexts():
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                return resp.read()
        except urllib.error.URLError as e:
            last_error = e
            # Solo reintentar ante problemas de certificado.
            if "CERTIFICATE" not in str(e).upper() and "SSL" not in str(e).upper():
                raise
    raise last_error  # type: ignore[misc]


def _http_final_url(url: str, timeout: int = 20) -> str:
    """Sigue redirecciones (p. ej. spotify.link) y devuelve la URL final."""
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0"},
        method="HEAD",
    )
    last_error = None
    for ctx in _ssl_contexts():
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                return resp.geturl()
        except urllib.error.HTTPError as e:
            # Algunos hosts no aceptan HEAD; caer a GET.
            if e.code in (403, 405):
                break
            raise
        except urllib.error.URLError as e:
            last_error = e
            if "CERTIFICATE" not in str(e).upper() and "SSL" not in str(e).upper():
                break

    # Fallback GET (lee poco: solo necesitamos la URL final)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    for ctx in _ssl_contexts():
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                return resp.geturl()
        except urllib.error.URLError as e:
            last_error = e
            if "CERTIFICATE" not in str(e).upper() and "SSL" not in str(e).upper():
                raise
    if last_error:
        raise last_error
    return url


_TRACK_ID_RE = re.compile(
    r"(?:open\.spotify\.com/(?:intl-[a-z]{2}/)?track/|spotify:track:)([A-Za-z0-9]+)",
    re.I,
)
_ALBUM_ID_RE = re.compile(
    r"(?:open\.spotify\.com/(?:intl-[a-z]{2}/)?album/|spotify:album:)([A-Za-z0-9]+)",
    re.I,
)
_PLAYLIST_ID_RE = re.compile(
    r"(?:open\.spotify\.com/(?:intl-[a-z]{2}/)?playlist/|spotify:playlist:)([A-Za-z0-9]+)",
    re.I,
)


def _spotify_track_id(url: str) -> str | None:
    m = _TRACK_ID_RE.search(url or "")
    return m.group(1) if m else None


def _spotify_album_id(url: str) -> str | None:
    m = _ALBUM_ID_RE.search(url or "")
    return m.group(1) if m else None


def _spotify_playlist_id(url: str) -> str | None:
    m = _PLAYLIST_ID_RE.search(url or "")
    return m.group(1) if m else None


def es_coleccion_spotify(fuente: str) -> bool:
    return fuente in ("spotify_album", "spotify_playlist")


def limpiar_nombre_carpeta(nombre: str) -> str:
    nombre = (nombre or "album").strip() or "album"
    nombre = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", nombre)
    return nombre[:120].rstrip(" .")


def _expandir_url_spotify(url: str, debe_contener: str) -> str:
    final = url
    low = url.lower()
    if "spotify.link/" in low or "spotify.app.link/" in low or debe_contener not in low:
        try:
            final = _http_final_url(url)
        except Exception:
            final = url
    return final


def _embed_next_data(kind: str, spotify_id: str) -> tuple[dict, str]:
    """
    Devuelve (entity, access_token_anonimo).
    kind: 'album' | 'playlist' | 'track'
    """
    embed_url = f"https://open.spotify.com/embed/{kind}/{spotify_id}"
    html = _http_get(embed_url).decode("utf-8", "replace")
    m = re.search(
        r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>',
        html,
        re.S | re.I,
    )
    if not m:
        raise ValueError(f"No se pudo leer el tracklist de Spotify ({kind})")
    data = json.loads(m.group(1))
    try:
        entity = data["props"]["pageProps"]["state"]["data"]["entity"]
    except (KeyError, TypeError) as e:
        raise ValueError(f"Formato inesperado al leer Spotify ({kind})") from e
    token = ""
    tm = re.search(r'"accessToken":"([^"]+)"', html)
    if tm:
        token = tm.group(1)
    if not token:
        try:
            token = (
                data["props"]["pageProps"]["state"]["settings"]["session"].get(
                    "accessToken"
                )
                or ""
            )
        except (KeyError, TypeError, AttributeError):
            token = ""
    return entity, token


def _entity_desde_embed(kind: str, spotify_id: str) -> dict:
    """kind: 'album' | 'playlist' | 'track'."""
    entity, _token = _embed_next_data(kind, spotify_id)
    return entity


def _http_json_auth(url: str, token: str, timeout: int = 30) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0",
        },
    )
    last_error = None
    for ctx in _ssl_contexts():
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.URLError as e:
            last_error = e
            if "CERTIFICATE" not in str(e).upper() and "SSL" not in str(e).upper():
                raise
    raise last_error  # type: ignore[misc]


def _playlist_uris_spclient(playlist_id: str, token: str) -> list[str]:
    """Lista ordenada de spotify:track:... (playlist completa, sin tope ~100)."""
    if not playlist_id or not token:
        return []
    url = f"https://spclient.wg.spotify.com/playlist/v2/playlist/{playlist_id}"
    try:
        data = _http_json_auth(url, token, timeout=45)
    except Exception:
        return []
    items = (data.get("contents") or {}).get("items") or []
    uris = []
    for item in items:
        if not isinstance(item, dict):
            continue
        uri = (item.get("uri") or "").strip()
        if uri.startswith("spotify:track:"):
            uris.append(uri)
    return uris


def _track_dict_desde_embed_item(
    item: dict,
    indice: int,
    fallback_artista: str = "",
    portada_compartida: str = "",
) -> dict | None:
    cancion = (item.get("title") or item.get("name") or "").strip()
    artista = (item.get("subtitle") or fallback_artista or "").strip()
    if isinstance(item.get("artists"), list):
        nombres = [
            (a.get("name") or "").strip()
            for a in item["artists"]
            if isinstance(a, dict) and a.get("name")
        ]
        if nombres:
            artista = ", ".join(nombres)
    if not cancion:
        return None
    artista_busqueda = re.split(r"\s*,\s*", artista, maxsplit=1)[0].strip() or artista
    uri = item.get("uri") or ""
    tid = uri.split(":")[-1] if uri.startswith("spotify:track:") else ""
    if not tid and item.get("id"):
        tid = str(item.get("id")).strip()
        uri = f"spotify:track:{tid}"
    # ISRC se resuelve lazy en preview (paralelo); aquí solo artista-canción
    query = consulta_busqueda(artista_busqueda, cancion)
    duracion_sec = duracion_a_segundos(item.get("duration") or item.get("duration_ms"))
    portada = portada_compartida or _portada_url_desde_entity(item) or ""
    return {
        "artista": artista_busqueda,
        "artista_completo": artista,
        "cancion": cancion,
        "query": query,
        "origen": origen_busqueda_youtube(query),
        "spotify_track_id": tid,
        "spotify_url": f"https://open.spotify.com/track/{tid}" if tid else "",
        "isrc": "",
        "duracion": duracion_sec,
        "indice": indice,
        "portada_url": portada,
    }


def _meta_desde_og_track(track_id: str, indice: int) -> dict | None:
    """
    Fallback si el embed falla (rate limit): og:title / og:description
    de la página pública del track.
    """
    tid = (track_id or "").strip()
    if not tid:
        return None
    try:
        html = _http_get(f"https://open.spotify.com/track/{tid}", timeout=20).decode(
            "utf-8", "replace"
        )
    except Exception:
        return None

    def _og(prop: str) -> str:
        m = re.search(
            rf'(?:property|name)="{re.escape(prop)}"\s+content="([^"]+)"',
            html,
            re.I,
        )
        if not m:
            return ""
        return html_lib.unescape(m.group(1)).strip()

    titulo = _og("og:title") or _og("twitter:title")
    desc = _og("og:description") or _og("twitter:description")
    if not titulo:
        return None

    # "Artista1, Artista2 · Álbum · song · ..."
    artista = ""
    if desc:
        artista = re.split(r"\s*[·•|]\s*", desc, maxsplit=1)[0].strip()
    artista_busqueda = re.split(r"\s*,\s*", artista, maxsplit=1)[0].strip() or artista or "Unknown"
    query = consulta_busqueda(artista_busqueda, titulo)
    portada = _og("og:image") or _og("twitter:image") or ""
    return {
        "artista": artista_busqueda,
        "artista_completo": artista or artista_busqueda,
        "cancion": titulo,
        "query": query,
        "origen": origen_busqueda_youtube(query),
        "spotify_track_id": tid,
        "spotify_url": f"https://open.spotify.com/track/{tid}",
        "isrc": "",
        "duracion": 0,
        "indice": indice,
        "portada_url": portada,
    }


def _meta_track_por_id(track_id: str, indice: int) -> dict | None:
    """
    Metadata de un track por ID. Reintenta embed; si rate-limitea, cae a og:tags.
    Nunca debería devolver Unknown salvo fallo total de red.
    """
    tid = (track_id or "").strip()
    if not tid:
        return None

    last_err = None
    for intento in range(4):
        try:
            entity = _entity_desde_embed("track", tid)
            entity = dict(entity)
            if not entity.get("uri"):
                entity["uri"] = f"spotify:track:{tid}"
            meta = _track_dict_desde_embed_item(
                entity, indice=indice, portada_compartida=""
            )
            if meta and (meta.get("cancion") or "").strip():
                return meta
        except Exception as e:
            last_err = e
        # 429 / fallos transitorios: espera creciente
        time.sleep(0.4 * (intento + 1))

    og = _meta_desde_og_track(tid, indice=indice)
    if og:
        return og

    # Último recurso (evitar perder el slot de la playlist)
    _ = last_err
    return {
        "artista": "Unknown",
        "artista_completo": "Unknown",
        "cancion": f"Track {tid}",
        "query": tid,
        "origen": origen_busqueda_youtube(tid),
        "spotify_track_id": tid,
        "spotify_url": f"https://open.spotify.com/track/{tid}",
        "isrc": "",
        "duracion": 0,
        "indice": indice,
        "portada_url": "",
    }


def _portada_url_desde_entity(entity: dict) -> str:
    """Extrae la mejor URL de portada del entity del embed."""
    if not entity:
        return ""
    cover = entity.get("coverArt")
    if isinstance(cover, dict):
        sources = cover.get("sources") or []
        if sources:
            try:
                mejor = max(sources, key=lambda x: x.get("width") or 0)
                if mejor.get("url"):
                    return mejor["url"]
            except Exception:
                if sources[0].get("url"):
                    return sources[0]["url"]
    imgs = (entity.get("visualIdentity") or {}).get("image") or []
    if imgs:
        try:
            mejor = max(imgs, key=lambda x: x.get("maxWidth") or x.get("width") or 0)
            return (mejor.get("url") or "").strip()
        except Exception:
            return (imgs[0].get("url") or "").strip()
    return ""


def _tracks_desde_entity(
    entity: dict,
    fallback_artista: str = "",
    portada_compartida: str = "",
) -> list[dict]:
    track_list = entity.get("trackList") or []
    tracks = []
    for i, item in enumerate(track_list, start=1):
        if not isinstance(item, dict):
            continue
        tr = _track_dict_desde_embed_item(
            item,
            indice=i,
            fallback_artista=fallback_artista,
            portada_compartida=portada_compartida,
        )
        if tr:
            tracks.append(tr)
    return tracks


def _completar_playlist_con_spclient(
    playlist_id: str,
    token: str,
    tracks: list[dict],
) -> list[dict]:
    """
    Si el embed truncó (~100), completa el resto con spclient + embed por track.
    """
    uris = _playlist_uris_spclient(playlist_id, token)
    if not uris:
        return tracks

    por_id = {
        (t.get("spotify_track_id") or ""): t
        for t in tracks
        if t.get("spotify_track_id")
    }
    # Reordena según spclient y rellena faltantes
    ordenados: list[dict | None] = [None] * len(uris)
    faltantes: list[tuple[int, str]] = []
    for i, uri in enumerate(uris):
        tid = uri.split(":")[-1]
        if tid in por_id:
            tr = dict(por_id[tid])
            tr["indice"] = i + 1
            ordenados[i] = tr
        else:
            faltantes.append((i, tid))

    if faltantes:
        def _uno(pair: tuple[int, str]):
            idx, tid = pair
            # Menos paralelo + jitter: el embed casca a Unknown por 429
            time.sleep(0.05 * (idx % 7))
            return idx, _meta_track_por_id(tid, indice=idx + 1)

        n_workers = max(1, min(3, len(faltantes)))
        with ThreadPoolExecutor(max_workers=n_workers) as pool:
            futs = [pool.submit(_uno, p) for p in faltantes]
            for fut in as_completed(futs):
                idx, meta = fut.result()
                if meta:
                    ordenados[idx] = meta

        # Segunda pasada solo para los que quedaron Unknown
        reintentos = [
            (i, (ordenados[i] or {}).get("spotify_track_id") or uris[i].split(":")[-1])
            for i in range(len(ordenados))
            if ordenados[i]
            and (
                (ordenados[i].get("artista") or "") == "Unknown"
                or str(ordenados[i].get("cancion") or "").startswith("Track ")
            )
        ]
        if reintentos:
            time.sleep(1.0)
            with ThreadPoolExecutor(max_workers=2) as pool:
                futs = [pool.submit(_uno, p) for p in reintentos]
                for fut in as_completed(futs):
                    idx, meta = fut.result()
                    if meta and (meta.get("artista") or "") != "Unknown":
                        ordenados[idx] = meta

    out = [t for t in ordenados if t]
    return out if out else tracks


def info_album_spotify(url: str) -> dict:
    """Lee el tracklist de un álbum de Spotify (metadatos públicos vía embed)."""
    url = (url or "").strip()
    if not url:
        raise ValueError("Falta el link del álbum de Spotify")

    final = _expandir_url_spotify(url, "/album/")
    album_id = _spotify_album_id(final) or _spotify_album_id(url)
    if not album_id:
        raise ValueError("No se pudo leer el ID del álbum de Spotify")

    entity = _entity_desde_embed("album", album_id)
    album = (entity.get("title") or entity.get("name") or "Album").strip()
    artista_album = (entity.get("subtitle") or "").strip()
    portada = _portada_url_desde_entity(entity)
    tracks = _tracks_desde_entity(
        entity,
        fallback_artista=artista_album,
        portada_compartida=portada,
    )
    if not tracks:
        raise ValueError("Ese álbum no tiene canciones visibles")

    return {
        "fuente": "spotify_album",
        "spotify_url": f"https://open.spotify.com/album/{album_id}",
        "album": album,
        "artista": artista_album,
        "portada_url": portada,
        "query": f"{artista_album} - {album}".strip(" -"),
        "origen": "",
        "tracks": tracks,
        "total": len(tracks),
    }


def info_playlist_spotify(url: str) -> dict:
    """
    Lee el tracklist de una playlist pública de Spotify.
    El embed trae ~100; si hay más, completa con spclient + embed por pista.
    Las portadas de canción se resuelven por track_id (no usa el cover de la playlist).
    """
    url = (url or "").strip()
    if not url:
        raise ValueError("Falta el link de la playlist de Spotify")

    final = _expandir_url_spotify(url, "/playlist/")
    playlist_id = _spotify_playlist_id(final) or _spotify_playlist_id(url)
    if not playlist_id:
        raise ValueError("No se pudo leer el ID de la playlist de Spotify")

    entity, token = _embed_next_data("playlist", playlist_id)
    nombre = (entity.get("title") or entity.get("name") or "Playlist").strip()
    # subtitle suele ser el dueño ("Spotify", usuario, etc.)
    dueno = (entity.get("subtitle") or "").strip()
    if not dueno:
        authors = entity.get("authors") or []
        if authors and isinstance(authors, list):
            dueno = (authors[0].get("name") if isinstance(authors[0], dict) else str(authors[0])) or ""
            dueno = str(dueno).strip()
    if not dueno:
        dueno = "Playlist"

    # Nunca propagar el cover de la playlist a cada pista
    tracks = _tracks_desde_entity(entity, portada_compartida="")
    if token:
        tracks = _completar_playlist_con_spclient(playlist_id, token, tracks)
    # Asegura portada_url vacía: se resuelve por spotify_track_id al descargar
    for tr in tracks:
        tr["portada_url"] = ""
        tr["portada_compartida"] = False

    if not tracks:
        raise ValueError(
            "Esa playlist no tiene canciones visibles o no es pública."
        )

    return {
        "fuente": "spotify_playlist",
        "spotify_url": f"https://open.spotify.com/playlist/{playlist_id}",
        "album": nombre,  # reutilizamos campo para carpeta/UI de colección
        "artista": dueno,
        "portada_url": _portada_url_desde_entity(entity),  # solo meta de colección
        "query": f"{dueno} - {nombre}".strip(" -"),
        "origen": "",
        "tracks": tracks,
        "total": len(tracks),
    }


def info_desde_spotify(url: str) -> dict:
    """
    Lee un link de Spotify (track, álbum o playlist pública).
    No descarga audio de Spotify: solo metadatos públicos.
    """
    url = (url or "").strip()
    if not url:
        raise ValueError("Falta el link de Spotify")

    final = url
    low = url.lower()
    if "spotify.link/" in low or "spotify.app.link/" in low or (
        "/track/" not in low and "/album/" not in low and "/playlist/" not in low
    ):
        try:
            final = _http_final_url(url)
        except Exception:
            final = url

    if _spotify_playlist_id(final) or _spotify_playlist_id(url):
        return info_playlist_spotify(final if _spotify_playlist_id(final) else url)

    if _spotify_album_id(final) or _spotify_album_id(url):
        return info_album_spotify(final if _spotify_album_id(final) else url)

    track_id = _spotify_track_id(final) or _spotify_track_id(url)
    if not track_id:
        raise ValueError(
            "Ese link de Spotify no es de canción, álbum ni playlist pública. "
            "Pega un link de track, album o playlist."
        )

    page_url = f"https://open.spotify.com/track/{track_id}"
    html = _http_get(page_url).decode("utf-8", "replace")

    og_title = re.search(
        r'property="og:title"\s+content="([^"]+)"|content="([^"]+)"\s+property="og:title"',
        html,
    )
    og_desc = re.search(
        r'property="og:description"\s+content="([^"]+)"|content="([^"]+)"\s+property="og:description"',
        html,
    )

    cancion = ""
    if og_title:
        cancion = urllib.parse.unquote(next(g for g in og_title.groups() if g)).strip()

    artista = ""
    if og_desc:
        # Ej: "The Killers · Hot Fuss · Song · 2004"
        desc = urllib.parse.unquote(next(g for g in og_desc.groups() if g)).strip()
        artista = re.split(r"\s*[·•|]\s*", desc, maxsplit=1)[0].strip()

    if not cancion or not artista:
        # Fallback: JSON embebido
        m_art = re.search(r'artists":\[\{"name":"([^"]+)"', html)
        if m_art and not artista:
            artista = m_art.group(1).encode("utf-8").decode("unicode_escape")
        if not cancion:
            m_name = re.search(
                r'"name":"([^"]+)","uri":"spotify:track:',
                html,
            )
            if m_name:
                cancion = m_name.group(1).encode("utf-8").decode("unicode_escape")

    if not artista:
        # <title>Mr. Brightside - Song... by The Killers | Spotify</title>
        m_title = re.search(
            r"<title>([^<]+)</title>",
            html,
            re.I,
        )
        if m_title:
            title_txt = urllib.parse.unquote(m_title.group(1))
            m_by = re.search(r"\bby\s+(.+?)\s*\|\s*Spotify", title_txt, re.I)
            if m_by:
                artista = m_by.group(1).strip()
            if not cancion:
                cancion = re.split(r"\s+-\s+", title_txt, maxsplit=1)[0].strip()

    if not cancion:
        # oEmbed suele traer solo el título
        oembed = (
            "https://open.spotify.com/oembed?url="
            + urllib.parse.quote(page_url, safe="")
        )
        data = json.loads(_http_get(oembed).decode("utf-8"))
        cancion = (data.get("title") or "").strip()
        artista = (data.get("author_name") or artista or "").strip()

    if not cancion:
        raise ValueError("No se pudo leer el nombre de la canción en Spotify")

    portada = ""
    og_img = re.search(r'property="og:image"\s+content="([^"]+)"', html)
    if og_img:
        portada = og_img.group(1).strip()
    duracion_sec = 0
    try:
        entity = _entity_desde_embed("track", track_id)
        if not portada:
            portada = _portada_url_desde_entity(entity)
        duracion_sec = duracion_a_segundos(entity.get("duration"))
    except Exception:
        if not portada:
            try:
                portada = _portada_url_desde_entity(_entity_desde_embed("track", track_id))
            except Exception:
                portada = ""

    origen, query, isrc = origen_busqueda_youtube_pista(
        artista=artista,
        cancion=cancion,
        spotify_track_id=track_id,
    )
    return {
        "fuente": "spotify",
        "spotify_url": page_url,
        "artista": artista,
        "cancion": cancion,
        "query": query,
        "origen": origen,
        "spotify_track_id": track_id,
        "isrc": isrc,
        "portada_url": portada,
        "duracion": duracion_sec,
    }


def resolver_entrada(
    url: str = "",
    artista: str = "",
    cancion: str = "",
    busqueda: str = "",
) -> dict:
    """
    Resuelve qué descargar.
    Devuelve dict con: origen, fuente, query, artista, cancion.
    """
    url = (url or "").strip()
    artista = (artista or "").strip()
    cancion = (cancion or "").strip()
    busqueda = (busqueda or "").strip()

    if url and es_url_spotify(url):
        return info_desde_spotify(url)

    if url and es_url_youtube(url):
        return {
            "fuente": "youtube",
            "origen": url,
            "query": "",
            "artista": "",
            "cancion": "",
        }

    # Texto libre en el campo URL (sin ser link) → búsqueda
    query = consulta_busqueda(artista, cancion, busqueda or url)
    if not query:
        return {
            "fuente": "",
            "origen": "",
            "query": "",
            "artista": "",
            "cancion": "",
        }

    if es_url_spotify(query):
        return info_desde_spotify(query)

    if es_url_youtube(query):
        return {
            "fuente": "youtube",
            "origen": query,
            "query": "",
            "artista": "",
            "cancion": "",
        }

    # Intenta resolver track de Spotify para ISRC/Canvas/portada del single
    spotify_track_id = ""
    portada_url = ""
    duracion = 0
    isrc = ""
    try:
        from canvas import buscar_spotify_track
        info = buscar_spotify_track(artista=artista, cancion=cancion)
        if info:
            spotify_track_id = info.get("id") or ""
            duracion = int(info.get("duracion") or 0)
            isrc = normalizar_isrc(info.get("isrc") or "")
            if spotify_track_id:
                try:
                    portada_url = _portada_url_desde_entity(
                        _entity_desde_embed("track", spotify_track_id)
                    )
                except Exception:
                    portada_url = ""
    except Exception:
        pass

    origen, query_final, isrc = origen_busqueda_youtube_pista(
        artista=artista,
        cancion=cancion,
        texto=query,
        isrc=isrc,
        spotify_track_id=spotify_track_id,
    )
    return {
        "fuente": "busqueda",
        "origen": origen,
        "query": query_final,
        "artista": artista,
        "cancion": cancion,
        "spotify_track_id": spotify_track_id,
        "isrc": isrc,
        "portada_url": portada_url,
        "duracion": duracion,
        "album": "",
    }


def resolver_origen(
    url: str = "",
    artista: str = "",
    cancion: str = "",
    busqueda: str = "",
) -> str:
    """Compatibilidad: solo la entrada para yt-dlp."""
    return resolver_entrada(url=url, artista=artista, cancion=cancion, busqueda=busqueda).get(
        "origen", ""
    )


def formato_video(calidad):
    """Prioriza H.264 + AAC para remux rápido (casi sin CPU)."""
    if calidad == "mejor":
        return (
            "bestvideo[vcodec^=avc1]+bestaudio[acodec^=mp4a]/"
            "bestvideo[vcodec^=avc1]+bestaudio/"
            "best[ext=mp4]/"
            "bestvideo*+bestaudio/best"
        )

    try:
        alto = int(calidad)
    except (TypeError, ValueError):
        alto = 1080

    return (
        f"bestvideo[height<={alto}][vcodec^=avc1]+bestaudio[acodec^=mp4a]/"
        f"bestvideo[height<={alto}][vcodec^=avc1]+bestaudio/"
        f"best[height<={alto}][ext=mp4]/"
        f"bestvideo[height<={alto}]+bestaudio/best[height<={alto}]/best"
    )
