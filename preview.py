"""Previsualización de resultados de YouTube sin descargar."""

from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

import yt_dlp

from ytdlp_config import (
    consulta_busqueda,
    consulta_isrc,
    es_coleccion_spotify,
    es_query_isrc,
    es_url_youtube,
    normalizar_isrc,
    obtener_isrc_para_track,
    opciones_base,
    origen_busqueda_youtube,
    resolver_entrada,
)


def formatear_duracion(segundos) -> str:
    try:
        s = int(segundos or 0)
    except (TypeError, ValueError):
        return "—"
    if s <= 0:
        return "—"
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{sec:02d}"
    return f"{m}:{sec:02d}"


def _info_a_preview(info: dict, artista: str = "", cancion: str = "", query: str = "") -> dict:
    if "entries" in info and info["entries"]:
        info = info["entries"][0] or {}

    video_id = info.get("id") or ""
    url = info.get("webpage_url") or info.get("original_url") or ""
    if not url and video_id:
        url = f"https://www.youtube.com/watch?v={video_id}"

    thumbs = info.get("thumbnails") or []
    miniatura = info.get("thumbnail") or ""
    if thumbs:
        # Preferir una mediana (no la más enorme)
        try:
            ordenadas = sorted(thumbs, key=lambda t: t.get("width") or 0)
            candidata = next((t for t in reversed(ordenadas) if (t.get("width") or 0) <= 480), ordenadas[-1])
            miniatura = candidata.get("url") or miniatura
        except Exception:
            pass

    return {
        "id": video_id,
        "titulo": info.get("title") or cancion or "Sin título",
        "canal": info.get("uploader") or info.get("channel") or info.get("artist") or "",
        "artista_pedido": artista,
        "cancion_pedida": cancion,
        "query": query,
        "duracion": int(info.get("duration") or 0),
        "duracion_texto": formatear_duracion(info.get("duration")),
        "miniatura": miniatura,
        "url": url,
        "origen": url or (origen_busqueda_youtube(query) if query else ""),
        "vistas": info.get("view_count"),
    }


def _norm_match(s: str) -> str:
    s = (s or "").lower().strip()
    s = s.replace("&", " and ")
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"\[[^\]]*\]", " ", s)
    s = re.sub(r"[^\w\s]", " ", s, flags=re.UNICODE)
    return re.sub(r"\s+", " ", s).strip()


def puntuar_candidato_youtube(
    info: dict,
    artista: str = "",
    cancion: str = "",
    duracion_objetivo: int | None = None,
) -> int:
    """
    Prefiere canal del artista / Topic / official audio, con duración cercana a Spotify.
    """
    if not info:
        return -10_000

    title = (info.get("title") or "").lower()
    channel_raw = (
        info.get("uploader")
        or info.get("channel")
        or info.get("artist")
        or ""
    )
    channel = channel_raw.lower()
    channel_n = _norm_match(channel_raw)
    artista_n = _norm_match(artista)
    score = 0

    # --- Canal oficial del artista (prioridad alta si la duración cuadra) ---
    canal_artista = False
    if artista_n and channel_n:
        if channel_n == artista_n or channel_n.startswith(artista_n + " "):
            canal_artista = True
            score += 70
        elif artista_n in channel_n:
            # "Travis Scott", "TravisScottVEVO", etc.
            canal_artista = True
            score += 45
        # Topic del artista
        if channel_n == artista_n + " topic" or channel_n.endswith(" " + artista_n + " topic"):
            canal_artista = True
            score += 75

    if "topic" in channel or channel.endswith(" - topic"):
        score += 55
    if "vevo" in channel:
        score += 20 if canal_artista else 8
    if "official" in channel and canal_artista:
        score += 15

    if "official audio" in title:
        score += 55
    if "audio oficial" in title:
        score += 50
    if re.search(r"\b(lyrics?|letra)\b", title) and "video" not in title:
        score += 28
    if re.search(r"\baudio\b", title):
        score += 18

    if "official video" in title or "official music video" in title:
        score -= 45
    if "music video" in title or "m/v" in title or "videoclip" in title:
        score -= 40
    if re.search(r"\blive\b|\ben vivo\b|\bconcert\b|\bperformance\b", title):
        score -= 40
    cancion_l = (cancion or "").lower()
    if "remix" in title and "remix" not in cancion_l:
        score -= 25
    if "cover" in title and "cover" not in cancion_l:
        score -= 30
    if "sped up" in title or "slowed" in title or "nightcore" in title:
        score -= 45
    # Evita subidas raras con volumen muy bajo / ambience / 1 hour loops
    if re.search(
        r"\b(1\s*hour|10\s*hours?|lofi|lo-fi|rain|sleep|ambient|instrumental only|"
        r"quiet|soft version|whisper|8d audio|bass boosted|earrape)\b",
        title,
    ):
        score -= 50
    if re.search(r"\b(full album|mix\b|megamix|playlist)\b", title):
        score -= 35

    # Coincidencia básica de palabras del título pedido
    pedido = f"{artista} {cancion}".lower()
    for tok in re.findall(r"[a-z0-9áéíóúüñ]{3,}", pedido):
        if tok in title or tok in channel:
            score += 3

    objetivo = int(duracion_objetivo or 0)
    dur = int(info.get("duration") or 0)
    dur_cerca = False
    if objetivo > 0 and dur > 0:
        diff = abs(dur - objetivo)
        # Estricto ±1s respecto a Spotify
        if diff <= 1:
            score += 80
            dur_cerca = True
        elif diff <= 2:
            score -= 25
        elif diff <= 5:
            score -= 55
        elif diff <= 10:
            score -= 90
        else:
            score -= 140

    # Combo fuerte: subida del artista + duración ±1s
    if canal_artista and dur_cerca:
        score += 55

    vistas = info.get("view_count")
    if isinstance(vistas, int) and vistas > 0:
        # Desempate suave: más vistas un poco mejor, sin dominar
        score += min(12, vistas.bit_length())

    return score


def _expandir_entries(info: dict) -> list[dict]:
    if not info:
        return []
    if "entries" in info:
        return [e for e in (info.get("entries") or []) if e]
    return [info]


def _duracion_entry(entry: dict) -> int:
    try:
        return int((entry or {}).get("duration") or 0)
    except (TypeError, ValueError):
        return 0


def elegir_mejor_entry(
    entries: list[dict],
    artista: str = "",
    cancion: str = "",
    duracion_objetivo: int | None = None,
) -> dict | None:
    if not entries:
        return None
    objetivo = int(duracion_objetivo or 0)
    pool = list(entries)
    # Si hay duración de Spotify, prioriza solo candidatos a ±1s
    if objetivo > 0:
        exactos = [
            e for e in pool
            if (_duracion_entry(e) > 0 and abs(_duracion_entry(e) - objetivo) <= 1)
        ]
        if exactos:
            pool = exactos
    mejor = max(
        pool,
        key=lambda e: puntuar_candidato_youtube(
            e, artista=artista, cancion=cancion, duracion_objetivo=duracion_objetivo
        ),
    )
    return mejor


def _extraer_video_completo(video_id_o_url: str) -> dict | None:
    """Metadata completa de UN video (más lento; usarlo solo para el ganador)."""
    dest = (video_id_o_url or "").strip()
    if not dest:
        return None
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", dest):
        dest = f"https://www.youtube.com/watch?v={dest}"
    opts = opciones_base(
        quiet=True,
        no_warnings=True,
        skip_download=True,
        extract_flat=False,
        socket_timeout=15,
    )
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(dest, download=False)
        entries = _expandir_entries(info)
        return entries[0] if entries else info
    except Exception:
        return None


def _buscar_entries_youtube(
    query: str,
    candidatos: int = 6,
    profundizar: int = 1,
    artista: str = "",
    cancion: str = "",
    duracion_objetivo: int | None = None,
    preservar_orden: bool = False,
) -> list[dict]:
    """
    Búsqueda rápida: primero flat (barato), puntúa, y solo profundiza
    los mejores N para duración/miniatura reales.
    Con preservar_orden (ISRC) mantiene el ranking de YouTube.
    """
    origen = origen_busqueda_youtube(query, candidatos=candidatos)
    if not origen:
        return []
    opts = opciones_base(
        quiet=True,
        no_warnings=True,
        skip_download=True,
        # Flat: mucho más rápido en álbumes/playlists
        extract_flat="in_playlist",
        socket_timeout=15,
    )
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(origen, download=False)
    flat = _expandir_entries(info)
    if not flat:
        return []

    if preservar_orden:
        ordenados = list(flat)
    else:
        ordenados = sorted(
            flat,
            key=lambda e: puntuar_candidato_youtube(
                e, artista=artista, cancion=cancion, duracion_objetivo=duracion_objetivo
            ),
            reverse=True,
        )
        # Si hay duración Spotify, sube primero los de ±1s (flat suele traer duration)
        objetivo = int(duracion_objetivo or 0)
        if objetivo > 0:
            exactos = [
                e for e in ordenados
                if _duracion_entry(e) > 0 and abs(_duracion_entry(e) - objetivo) <= 1
            ]
            if exactos:
                ids_ex = {id(e) for e in exactos}
                ordenados = exactos + [e for e in ordenados if id(e) not in ids_ex]

    objetivo = int(duracion_objetivo or 0)
    n_deep = max(1, min(int(profundizar or 1), len(ordenados)))
    # Con duración conocida, profundiza un poco más para no perder el ±1s real
    if objetivo > 0 and not preservar_orden:
        n_deep = max(n_deep, min(5, len(ordenados)))
    ricos: list[dict] = []
    for e in ordenados[:n_deep]:
        vid = e.get("id") or e.get("url") or ""
        full = _extraer_video_completo(vid)
        ricos.append(full or e)

    # El resto se queda flat (útil para "Otra opción" / alternativas)
    for e in ordenados[n_deep:]:
        ricos.append(e)
    return ricos


def _buscar_por_isrc(
    isrc: str,
    artista: str = "",
    cancion: str = "",
    duracion_objetivo: int | None = None,
) -> tuple[list[dict], str]:
    """Busca en YouTube con \"ISRC\"; devuelve (entries, query) o ([], '')."""
    code = normalizar_isrc(isrc)
    if not code:
        return [], ""
    q = consulta_isrc(code)
    entries = _buscar_entries_youtube(
        q,
        candidatos=3,
        profundizar=1,
        artista=artista,
        cancion=cancion,
        duracion_objetivo=duracion_objetivo,
        preservar_orden=True,
    )
    return entries, q


def previsualizar_origen(
    origen: str,
    artista: str = "",
    cancion: str = "",
    query: str = "",
    duracion_objetivo: int | None = None,
    isrc: str = "",
    spotify_track_id: str = "",
) -> dict:
    """Resuelve un origen (URL o ytsearchN:) y elige el mejor candidato."""
    origen_uso = (origen or "").strip()
    q = (query or "").strip()
    code = obtener_isrc_para_track(
        isrc=isrc,
        spotify_track_id=spotify_track_id,
        artista=artista,
        cancion=cancion,
    )
    if not code and es_query_isrc(q):
        code = normalizar_isrc(q)
    if not code and origen_uso.startswith("ytsearch"):
        parts = origen_uso.split(":", 1)
        if len(parts) > 1 and es_query_isrc(parts[1]):
            code = normalizar_isrc(parts[1])

    # 1) ISRC entre comillas → primer resultado de YT (mismo master)
    if code:
        entries_isrc, q_isrc = _buscar_por_isrc(
            code,
            artista=artista,
            cancion=cancion,
            duracion_objetivo=duracion_objetivo,
        )
        if entries_isrc:
            elegido = entries_isrc[0]
            prev = _info_a_preview(
                elegido or {}, artista=artista, cancion=cancion, query=q_isrc
            )
            if duracion_objetivo:
                prev["duracion_spotify"] = int(duracion_objetivo)
            prev["isrc"] = code
            prev["busqueda_por"] = "isrc"
            return prev

    # 2) Fallback: artista - canción / origen dado
    if origen_uso.startswith("ytsearch"):
        parts = origen_uso.split(":", 1)
        q = parts[1] if len(parts) > 1 else q
        if es_query_isrc(q):
            # ISRC ya falló arriba; baja a artista-canción
            q = consulta_busqueda(artista, cancion) or q
        entries = _buscar_entries_youtube(
            q or query,
            candidatos=8,
            profundizar=3,
            artista=artista,
            cancion=cancion,
            duracion_objetivo=duracion_objetivo,
        )
    elif origen_uso and not origen_uso.startswith("ytsearch"):
        full = _extraer_video_completo(origen_uso)
        entries = [full] if full else []
    elif q and not es_query_isrc(q):
        entries = _buscar_entries_youtube(
            q,
            candidatos=8,
            profundizar=3,
            artista=artista,
            cancion=cancion,
            duracion_objetivo=duracion_objetivo,
        )
    else:
        q_fb = consulta_busqueda(artista, cancion)
        entries = _buscar_entries_youtube(
            q_fb,
            candidatos=8,
            profundizar=3,
            artista=artista,
            cancion=cancion,
            duracion_objetivo=duracion_objetivo,
        ) if q_fb else []
        if q_fb:
            q = q_fb

    if len(entries) > 1:
        elegido = elegir_mejor_entry(
            entries,
            artista=artista,
            cancion=cancion,
            duracion_objetivo=duracion_objetivo,
        )
    else:
        elegido = entries[0] if entries else {}

    prev = _info_a_preview(elegido or {}, artista=artista, cancion=cancion, query=q or query)
    if duracion_objetivo:
        prev["duracion_spotify"] = int(duracion_objetivo)
    if code:
        prev["isrc"] = code
    prev["busqueda_por"] = "texto"
    return prev


def aplicar_link_youtube(
    youtube_url: str,
    artista: str = "",
    cancion: str = "",
    query: str = "",
    duracion_objetivo: int | None = None,
) -> dict:
    """Fija manualmente un link de YouTube como resultado de la pista."""
    url = (youtube_url or "").strip()
    if not url or not es_url_youtube(url):
        raise ValueError("Pega un link válido de YouTube (watch, youtu.be o music.youtube).")
    full = _extraer_video_completo(url)
    if not full:
        raise ValueError("No se pudo leer ese link de YouTube.")
    q = (query or "").strip() or consulta_busqueda(artista, cancion)
    prev = _info_a_preview(full, artista=artista, cancion=cancion, query=q)
    if duracion_objetivo:
        prev["duracion_spotify"] = int(duracion_objetivo)
    prev["query"] = q
    prev["ok"] = True
    prev["origen"] = prev.get("url") or url
    return prev


def rebuscar_cancion(
    artista: str = "",
    cancion: str = "",
    query: str = "",
    duracion_objetivo: int | None = None,
    excluir_ids: list[str] | None = None,
    candidatos: int = 8,
    youtube_url: str = "",
    isrc: str = "",
    spotify_track_id: str = "",
) -> dict:
    """
    Vuelve a buscar UNA canción en YouTube.
    - youtube_url: si viene, usa ese link directo.
    - excluir_ids: evita repetir el video actual / ya vistos.
    """
    if (youtube_url or "").strip():
        return aplicar_link_youtube(
            youtube_url,
            artista=artista,
            cancion=cancion,
            query=query,
            duracion_objetivo=duracion_objetivo,
        )

    artista = (artista or "").strip()
    cancion = (cancion or "").strip()
    q = (query or "").strip()
    # ISRC solo si no pidieron un texto libre distinto
    code = ""
    if not q or es_query_isrc(q):
        code = obtener_isrc_para_track(
            isrc=isrc,
            spotify_track_id=spotify_track_id,
            artista=artista,
            cancion=cancion,
        )
        if not code and es_query_isrc(q):
            code = normalizar_isrc(q)
        if code:
            q = consulta_isrc(code)
        else:
            q = consulta_busqueda(artista, cancion)
    if not q:
        raise ValueError("Falta texto para buscar en YouTube")

    entries = _buscar_entries_youtube(
        q,
        candidatos=candidatos if not code else max(3, min(candidatos, 5)),
        profundizar=3 if not code else 1,
        artista=artista,
        cancion=cancion,
        duracion_objetivo=duracion_objetivo,
        preservar_orden=bool(code),
    )
    if not entries:
        raise ValueError("No se encontraron resultados en YouTube")

    excluir = {str(x) for x in (excluir_ids or []) if x}
    filtrados = [e for e in entries if str(e.get("id") or "") not in excluir]
    if not filtrados:
        # Si se agotaron, busca más candidatos
        entries2 = _buscar_entries_youtube(
            q,
            candidatos=max(candidatos, 12),
            profundizar=3 if not code else 1,
            artista=artista,
            cancion=cancion,
            duracion_objetivo=duracion_objetivo,
            preservar_orden=bool(code),
        )
        filtrados = [e for e in entries2 if str(e.get("id") or "") not in excluir] or list(entries2)

    if code:
        # ISRC: respeta orden de YouTube (el 1º suele ser el master)
        ordenados = list(filtrados)
        elegido = ordenados[0]
    else:
        ordenados = sorted(
            filtrados,
            key=lambda e: puntuar_candidato_youtube(
                e, artista=artista, cancion=cancion, duracion_objetivo=duracion_objetivo
            ),
            reverse=True,
        )
        elegido = elegir_mejor_entry(
            filtrados,
            artista=artista,
            cancion=cancion,
            duracion_objetivo=duracion_objetivo,
        ) or ordenados[0]
    if not elegido.get("thumbnails") and not elegido.get("thumbnail"):
        full = _extraer_video_completo(elegido.get("id") or "")
        if full:
            elegido = full

    prev = _info_a_preview(elegido, artista=artista, cancion=cancion, query=q)
    if duracion_objetivo:
        prev["duracion_spotify"] = int(duracion_objetivo)
    if code:
        prev["isrc"] = code
        prev["busqueda_por"] = "isrc"
    else:
        prev["busqueda_por"] = "texto"

    # Alternativas: el elegido primero, luego el resto por score
    eid = str(elegido.get("id") or "")
    ordenados = [elegido] + [e for e in ordenados if str(e.get("id") or "") != eid]
    alts = []
    for e in ordenados[:6]:
        p = _info_a_preview(e, artista=artista, cancion=cancion, query=q)
        alts.append({
            "id": p.get("id"),
            "titulo": p.get("titulo"),
            "canal": p.get("canal"),
            "duracion": p.get("duracion"),
            "duracion_texto": p.get("duracion_texto"),
            "miniatura": p.get("miniatura"),
            "url": p.get("url"),
            "origen": p.get("origen"),
        })
    prev["alternativas"] = alts
    prev["query"] = q
    prev["ok"] = True
    return prev


def armar_tracks_desde_resuelto(resuelto: dict) -> list[dict]:
    """Normaliza resolver_entrada a una lista de tracks a previsualizar."""
    if es_coleccion_spotify(resuelto.get("fuente") or ""):
        return list(resuelto.get("tracks") or [])

    origen = resuelto.get("origen") or ""
    if not origen:
        return []

    return [{
        "artista": resuelto.get("artista") or "",
        "cancion": resuelto.get("cancion") or "",
        "query": resuelto.get("query") or "",
        "origen": origen,
        "duracion": resuelto.get("duracion") or 0,
        "spotify_track_id": resuelto.get("spotify_track_id") or "",
        "isrc": resuelto.get("isrc") or "",
        "portada_url": resuelto.get("portada_url") or "",
    }]


def previsualizar_tracks(tracks: list[dict], workers: int = 8) -> list[dict]:
    """
    Previsualiza varias pistas en paralelo.
    Cada item de salida incluye ok/error + metadatos YouTube.
    """
    if not tracks:
        return []

    n = max(1, min(workers, len(tracks)))
    resultados: list[dict | None] = [None] * len(tracks)
    lock = threading.Lock()

    def _uno(i: int, track: dict):
        artista = track.get("artista") or ""
        cancion = track.get("cancion") or ""
        query = track.get("query") or ""
        origen = track.get("origen") or ""
        isrc = track.get("isrc") or ""
        spotify_track_id = track.get("spotify_track_id") or ""
        duracion_obj = int(track.get("duracion") or 0) or None
        base = {
            "index": i,
            "artista_pedido": artista,
            "cancion_pedida": cancion,
            "query": query,
            "origen_busqueda": origen,
            "seleccionada": True,
            "spotify_track_id": spotify_track_id,
            "isrc": isrc,
            "portada_url": track.get("portada_url") or "",
            "duracion_spotify": int(track.get("duracion") or 0),
            "indice": track.get("indice") or (i + 1),
        }
        try:
            prev = previsualizar_origen(
                origen,
                artista=artista,
                cancion=cancion,
                query=query,
                duracion_objetivo=duracion_obj,
                isrc=isrc,
                spotify_track_id=spotify_track_id,
            )
            isrc_resuelto = prev.get("isrc") or isrc
            busqueda_por = prev.get("busqueda_por") or ""
            query_resuelto = prev.get("query") or query
            prev.update(base)
            # No pisar duración YT / ISRC resuelto con el base vacío
            if base.get("duracion_spotify"):
                prev["duracion_spotify"] = base["duracion_spotify"]
            if isrc_resuelto:
                prev["isrc"] = isrc_resuelto
            if busqueda_por:
                prev["busqueda_por"] = busqueda_por
            if query_resuelto:
                prev["query"] = query_resuelto
            prev["ok"] = True
            with lock:
                resultados[i] = prev
        except Exception as e:
            with lock:
                resultados[i] = {
                    **base,
                    "ok": False,
                    "error": str(e),
                    "titulo": cancion or "No encontrado",
                    "canal": "",
                    "duracion": 0,
                    "duracion_texto": "—",
                    "miniatura": "",
                    "url": "",
                    "origen": "",
                    "seleccionada": False,
                }

    with ThreadPoolExecutor(max_workers=n) as pool:
        futs = [pool.submit(_uno, i, t) for i, t in enumerate(tracks)]
        for f in as_completed(futs):
            f.result()

    return [r for r in resultados if r is not None]


def previsualizar_entrada(
    url: str = "",
    artista: str = "",
    cancion: str = "",
    busqueda: str = "",
) -> dict:
    """
    Resuelve entrada del usuario y previsualiza en YouTube.
    Devuelve meta + lista de previews.
    """
    resuelto = resolver_entrada(
        url=url, artista=artista, cancion=cancion, busqueda=busqueda
    )
    tracks = armar_tracks_desde_resuelto(resuelto)
    if not tracks:
        raise ValueError("Falta el link (YouTube/Spotify) o el artista/canción")

    previews = previsualizar_tracks(tracks)
    # Canción suelta de Spotify: propagar portada/id/duración al único preview
    if resuelto.get("fuente") == "spotify" and previews:
        if resuelto.get("portada_url") and not previews[0].get("portada_url"):
            previews[0]["portada_url"] = resuelto.get("portada_url")
        if resuelto.get("spotify_track_id") and not previews[0].get("spotify_track_id"):
            previews[0]["spotify_track_id"] = resuelto.get("spotify_track_id")
        if resuelto.get("isrc") and not previews[0].get("isrc"):
            previews[0]["isrc"] = resuelto.get("isrc")
        if resuelto.get("duracion") and not previews[0].get("duracion_spotify"):
            previews[0]["duracion_spotify"] = resuelto.get("duracion")

    return {
        "resuelto": {
            "fuente": resuelto.get("fuente", ""),
            "artista": resuelto.get("artista", ""),
            "cancion": resuelto.get("cancion", ""),
            "album": resuelto.get("album", ""),
            "query": resuelto.get("query", ""),
            "spotify_url": resuelto.get("spotify_url", ""),
            "portada_url": resuelto.get("portada_url", ""),
            "duracion": resuelto.get("duracion", 0),
            "isrc": resuelto.get("isrc", ""),
            "tipo": (
                "playlist" if resuelto.get("fuente") == "spotify_playlist"
                else "album" if resuelto.get("fuente") == "spotify_album"
                else "simple"
            ),
            "total": len(previews),
        },
        "tracks": previews,
    }
