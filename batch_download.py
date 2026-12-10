"""Descarga en paralelo de varias pistas (álbumes/playlists) con límite seguro.

Para colecciones usa pipeline por fases:
  1) audios  2) letras  3) portadas/canvas  4) alineación LRC
así Whisper no frena las descargas de YouTube.
"""

from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

import yt_dlp

from apple_motion import aplicar_motion_apple_a_carpetas, descargar_motion_apple_a_archivo
from canvas import buscar_spotify_track, descargar_canvas_pista
from letras import alinear_letra_en_carpeta, descargar_letra_si_existe
from portadas import asegurar_portada_pista, descargar_portada
from ytdlp_config import formato_video, limpiar_nombre_carpeta, opciones_base

# Pesos de progreso por fase (suman 1.0) para playlists/álbumes
# Alineación es rápida (onset), no Whisper
_PESO_FASE = {
    "audio": 0.62,
    "letra": 0.14,
    "extras": 0.18,
    "alineacion": 0.06,
}


def workers_recomendados(formato: str, total: int = 1) -> int:
    """WAV satura CPU en ffmpeg; M4A/MP4 aguanta más paralelismo."""
    if total <= 1:
        return 1
    if formato == "wav":
        return min(2, total)
    return min(3, total)


def workers_meta(total: int = 1) -> int:
    """Letras/portadas/canvas: I/O de red, más paralelismo."""
    if total <= 1:
        return 1
    return min(6, total)


def workers_alineacion(total: int = 1) -> int:
    """Alineación por onset (ffmpeg): más paralelismo OK."""
    if total <= 1:
        return 1
    return min(4, total)


def carpeta_de_pista(
    carpeta_padre: str,
    artista: str = "",
    cancion: str = "",
    titulo: str = "",
    indice: int | None = None,
    total: int | None = None,
) -> str:
    """
    Crea/devuelve subcarpeta por canción.
    Si hay indice (1-based), antepone 01, 02... para ordenar en el explorador.
    """
    nombre = " - ".join(p for p in (artista, cancion) if p).strip(" -")
    if not nombre:
        nombre = (titulo or "cancion").strip() or "cancion"
    if indice is not None and int(indice) > 0:
        ancho = max(2, len(str(max(int(total or 0), int(indice)))))
        nombre = f"{int(indice):0{ancho}d} - {nombre}"
    sub = limpiar_nombre_carpeta(nombre)
    ruta = os.path.join(carpeta_padre, sub)
    os.makedirs(ruta, exist_ok=True)
    return ruta


def _opciones(formato, calidad, carpeta, nombre_base, progress_hooks=None):
    # Archivo con nombre limpio dentro de la carpeta de la pista
    outtmpl = os.path.join(carpeta, f"{nombre_base}.%(ext)s")
    hooks = progress_hooks or []
    if formato == "mp4":
        return opciones_base(
            format=formato_video(calidad) if calidad else (
                "bestvideo*+bestaudio/best"
            ),
            merge_output_format="mp4",
            outtmpl=outtmpl,
            progress_hooks=hooks,
        )
    if formato == "m4a":
        return opciones_base(
            format="bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio/best",
            outtmpl=outtmpl,
            postprocessors=[{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "m4a",
                "preferredquality": "0",
            }],
            progress_hooks=hooks,
        )
    return opciones_base(
        format="bestaudio[acodec^=opus]/bestaudio/best",
        outtmpl=outtmpl,
        postprocessors=[{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "wav",
            "preferredquality": "0",
        }],
        progress_hooks=hooks,
    )


def _fase_audio(
    origen: str,
    formato: str,
    carpeta: str,
    artista: str = "",
    cancion: str = "",
    calidad: str = "mejor",
    progress_hooks=None,
    carpeta_por_cancion: bool = True,
    indice: int | None = None,
    total: int | None = None,
    duracion_objetivo: int | float | None = None,
    spotify_track_id: str = "",
    portada_url: str = "",
) -> dict:
    """Solo descarga el media (yt-dlp)."""
    os.makedirs(carpeta, exist_ok=True)
    nombre_base = limpiar_nombre_carpeta(
        " - ".join(p for p in (artista, cancion) if p) or "cancion"
    )

    if carpeta_por_cancion:
        carpeta_pista = carpeta_de_pista(
            carpeta, artista, cancion, indice=indice, total=total
        )
    else:
        carpeta_pista = carpeta
        os.makedirs(carpeta_pista, exist_ok=True)

    opciones = _opciones(formato, calidad, carpeta_pista, nombre_base, progress_hooks)
    with yt_dlp.YoutubeDL(opciones) as ydl:
        info = ydl.extract_info(origen, download=True)
        if "entries" in info and info["entries"]:
            info = info["entries"][0]
        nombre_archivo = ydl.prepare_filename(info)
        if formato == "wav":
            nombre_archivo = os.path.splitext(nombre_archivo)[0] + ".wav"
        elif formato == "m4a":
            nombre_archivo = os.path.splitext(nombre_archivo)[0] + ".m4a"

    ext = os.path.splitext(nombre_archivo)[1]
    destino_final = os.path.join(carpeta_pista, nombre_base + ext)
    if os.path.abspath(nombre_archivo) != os.path.abspath(destino_final):
        try:
            if os.path.exists(nombre_archivo):
                if os.path.exists(destino_final):
                    os.remove(destino_final)
                os.replace(nombre_archivo, destino_final)
                nombre_archivo = destino_final
        except OSError:
            pass

    titulo = info.get("title", cancion or "archivo")
    duracion_yt = int(info.get("duration") or 0)
    return {
        "titulo": titulo,
        "archivo": os.path.basename(nombre_archivo),
        "ruta": nombre_archivo,
        "carpeta": carpeta_pista,
        "artista": artista,
        "cancion": cancion,
        "duracion": duracion_yt,
        "duracion_objetivo": duracion_objetivo,
        "spotify_track_id": (spotify_track_id or "").strip(),
        "portada_url": portada_url or "",
    }


def _fase_letra(item: dict, alinear_lrc: bool = False) -> None:
    """Busca/guarda letra. Por defecto sin alinear (fase aparte)."""
    # LRCLIB va contra la duración de Spotify; la de YouTube desalinea y descarta el LRC
    dur_letra = item.get("duracion_objetivo") or item.get("duracion_spotify") or None
    if not dur_letra:
        dur_letra = item.get("duracion") or None
    resultado = descargar_letra_si_existe(
        carpeta=item["carpeta"],
        nombre_base="letra",
        artista=item.get("artista") or "",
        cancion=item.get("cancion") or "",
        titulo=item.get("titulo") or "",
        duracion=dur_letra,
        ruta_audio=item.get("ruta"),
        alinear_lrc=alinear_lrc,
    )
    if resultado.get("ok"):
        item["archivo_letra"] = resultado.get("archivo")
        item["archivo_lrc"] = resultado.get("archivo_lrc")
        item["archivo_txt"] = resultado.get("archivo_txt")
        item["letra_ok"] = True
        item["tiene_lrc"] = bool(resultado.get("tiene_lrc"))
        item["offset_lrc"] = resultado.get("offset_lrc")
        item["alineacion_lrc"] = resultado.get("alineacion")
        if resultado.get("archivo_align"):
            item["archivo_align"] = resultado.get("archivo_align")
    else:
        item["letra_ok"] = False
        item["tiene_lrc"] = False


def _fase_stub(
    carpeta: str,
    artista: str = "",
    cancion: str = "",
    carpeta_por_cancion: bool = True,
    indice: int | None = None,
    total: int | None = None,
    duracion_objetivo: int | float | None = None,
    spotify_track_id: str = "",
    portada_url: str = "",
) -> dict:
    """Crea la carpeta de la pista sin bajar audio (solo letra/portada/canvas)."""
    os.makedirs(carpeta, exist_ok=True)
    if carpeta_por_cancion:
        carpeta_pista = carpeta_de_pista(
            carpeta, artista, cancion, indice=indice, total=total
        )
    else:
        carpeta_pista = carpeta
        os.makedirs(carpeta_pista, exist_ok=True)
    return {
        "titulo": cancion or "pista",
        "archivo": "",
        "ruta": "",
        "carpeta": carpeta_pista,
        "artista": artista,
        "cancion": cancion,
        "duracion": 0,
        "duracion_objetivo": duracion_objetivo,
        "spotify_track_id": (spotify_track_id or "").strip(),
        "portada_url": portada_url or "",
    }


def _fase_extras(
    item: dict,
    portada_bytes: bytes | None = None,
    portada_ext: str = ".jpg",
    con_portada: bool = True,
    con_canvas: bool = True,
    apple_canvas_fallback: bool = True,
) -> None:
    """Resuelve Spotify id si falta, portada y canvas."""
    tid = (item.get("spotify_track_id") or "").strip()
    spotify_info = None
    if not tid and (item.get("artista") or item.get("cancion")):
        spotify_info = buscar_spotify_track(
            artista=item.get("artista") or "",
            cancion=item.get("cancion") or "",
            duracion=item.get("duracion") or item.get("duracion_objetivo"),
        )
        if spotify_info:
            tid = spotify_info.get("id") or ""
            item["spotify_track_id"] = tid
            if spotify_info.get("album"):
                item["album_spotify"] = spotify_info["album"]

    if con_portada:
        compartida = bool(portada_bytes)
        portada = asegurar_portada_pista(
            carpeta=item["carpeta"],
            portada_url="" if not compartida else (item.get("portada_url") or ""),
            spotify_track_id=tid,
            portada_bytes=portada_bytes if compartida else None,
            portada_ext=portada_ext,
            preferir_track=not compartida,
        )
        if portada:
            item["archivo_portada"] = os.path.basename(portada)
            item["portada_ok"] = True
        else:
            item["portada_ok"] = False
    else:
        item["portada_ok"] = False

    if not con_canvas:
        item["canvas_ok"] = False
        return

    canvas = None
    if tid:
        canvas = descargar_canvas_pista(
            carpeta=item["carpeta"],
            spotify_track_id=tid,
        )
    if canvas:
        item["archivo_canvas"] = os.path.basename(canvas)
        item["canvas_ok"] = True
        item["canvas_fuente"] = "spotify"
    elif apple_canvas_fallback:
        # Si ya tenemos track_id pero no álbum, intenta resolverlo en Spotify
        album_ref = (item.get("album_spotify") or "").strip()
        if spotify_info and spotify_info.get("album"):
            album_ref = spotify_info.get("album") or album_ref
        if not album_ref and tid:
            try:
                info2 = buscar_spotify_track(
                    artista=item.get("artista") or "",
                    cancion=item.get("cancion") or "",
                    duracion=item.get("duracion") or item.get("duracion_objetivo"),
                )
            except Exception:
                info2 = None
            if info2:
                album_ref = (info2.get("album") or "").strip()
                if album_ref:
                    item["album_spotify"] = album_ref
        destino = os.path.join(item["carpeta"], "canvas.mp4")
        apple = descargar_motion_apple_a_archivo(
            destino,
            artista=item.get("artista") or "",
            album=album_ref,
            cancion=item.get("cancion") or "",
        )
        if apple:
            item["archivo_canvas"] = "canvas.mp4"
            item["canvas_ok"] = True
            item["canvas_fuente"] = "apple_music"
        else:
            item["canvas_ok"] = False
    else:
        item["canvas_ok"] = False


def _fase_alinear(item: dict) -> None:
    """Alinea LRC ya guardado contra el audio."""
    if not item.get("tiene_lrc"):
        return
    res = alinear_letra_en_carpeta(
        carpeta=item["carpeta"],
        ruta_audio=item.get("ruta") or "",
        nombre_base="letra",
    )
    item["alineacion_lrc"] = {
        "ok": bool(res.get("ok")),
        "ajustado": bool(res.get("ajustado")),
        "offset": res.get("offset"),
        "palabra": res.get("palabra"),
        "ts_lrc": res.get("ts_lrc"),
        "ts_audio": res.get("ts_audio"),
        "matches": res.get("matches"),
        "mensaje": res.get("mensaje"),
    }
    if res.get("ok") and res.get("ajustado"):
        item["offset_lrc"] = res.get("offset")
    elif res.get("ok"):
        item["offset_lrc"] = 0.0
    if res.get("archivo_align"):
        item["archivo_align"] = res.get("archivo_align")


def descargar_pista(
    origen: str,
    formato: str,
    carpeta: str,
    artista: str = "",
    cancion: str = "",
    con_letra: bool = True,
    calidad: str = "mejor",
    progress_hooks=None,
    portada_url: str = "",
    spotify_track_id: str = "",
    portada_bytes: bytes | None = None,
    portada_ext: str = ".jpg",
    carpeta_por_cancion: bool = True,
    duracion_objetivo: int | float | None = None,
    indice: int | None = None,
    total: int | None = None,
    con_audio: bool = True,
    con_portada: bool = True,
    con_canvas: bool = True,
    apple_canvas_fallback: bool = True,
) -> dict:
    """Una pista: audio (opcional) → letra → portada/canvas."""
    if con_audio:
        item = _fase_audio(
            origen=origen,
            formato=formato,
            carpeta=carpeta,
            artista=artista,
            cancion=cancion,
            calidad=calidad,
            progress_hooks=progress_hooks,
            carpeta_por_cancion=carpeta_por_cancion,
            indice=indice,
            total=total,
            duracion_objetivo=duracion_objetivo,
            spotify_track_id=spotify_track_id,
            portada_url=portada_url,
        )
    else:
        item = _fase_stub(
            carpeta=carpeta,
            artista=artista,
            cancion=cancion,
            carpeta_por_cancion=carpeta_por_cancion,
            indice=indice,
            total=total,
            duracion_objetivo=duracion_objetivo,
            spotify_track_id=spotify_track_id,
            portada_url=portada_url,
        )
    if con_letra:
        _fase_letra(item, alinear_lrc=False)
    if con_portada or con_canvas:
        _fase_extras(
            item,
            portada_bytes=portada_bytes,
            portada_ext=portada_ext,
            con_portada=con_portada,
            con_canvas=con_canvas,
            apple_canvas_fallback=apple_canvas_fallback,
        )
    else:
        item["portada_ok"] = False
        item["canvas_ok"] = False
    return item


def _cargar_portada_compartida(portada_url: str) -> tuple[bytes | None, str]:
    if not portada_url:
        return None, ".jpg"
    try:
        from ytdlp_config import _http_get
        data = _http_get(portada_url, timeout=20)
        ext = ".jpg"
        low = portada_url.lower()
        if ".png" in low:
            ext = ".png"
        elif ".webp" in low:
            ext = ".webp"
        return data, ext
    except Exception:
        return None, ".jpg"


def descargar_tracks_paralelo(
    tracks: list[dict],
    formato: str,
    carpeta: str,
    con_letra: bool = True,
    calidad: str = "mejor",
    workers: int | None = None,
    on_inicio=None,
    on_ok=None,
    on_error=None,
    on_fase=None,
    cancelado=None,
    portada_album_url: str = "",
    portada_playlist_url: str = "",
    es_album: bool = False,
    album_artista: str = "",
    album_nombre: str = "",
    alinear_lrc: bool = False,
    con_audio: bool = True,
    con_portada: bool = True,
    con_canvas: bool = True,
) -> dict:
    """
    Pipeline por fases: audio → letra → portada/canvas → alineación LRC (off).
    """
    total = len(tracks)
    if total == 0:
        return {"completadas": [], "errores": [], "workers": 1}

    n_workers = workers if workers is not None else workers_recomendados(formato, total)
    n_workers = max(1, min(n_workers, total))
    n_meta = workers_meta(total)
    n_align = workers_alineacion(total)

    portada_bytes = None
    portada_ext = ".jpg"
    if con_portada and (es_album or (tracks and tracks[0].get("portada_compartida"))):
        if portada_album_url:
            portada_bytes, portada_ext = _cargar_portada_compartida(portada_album_url)
        elif tracks and tracks[0].get("portada_url"):
            portada_bytes, portada_ext = _cargar_portada_compartida(tracks[0]["portada_url"])

    portada_pl = (portada_playlist_url or "").strip()
    if con_portada and not es_album and portada_pl:
        try:
            descargar_portada(portada_pl, carpeta, "portada_playlist")
        except Exception:
            pass

    lock = threading.Lock()
    completadas: list[dict] = []
    errores: list[dict] = []
    items_ok: dict[int, dict] = {}
    activas: dict[int, str] = {}
    hechos_fase = {k: 0 for k in _PESO_FASE}
    totales_fase: dict[str, int | None] = {
        "audio": total,
        "letra": None,
        "extras": None,
        "alineacion": None,
    }
    fases_cerradas: set[str] = set()
    _PESO_RUNTIME = dict(_PESO_FASE)
    if not con_letra:
        _PESO_RUNTIME["letra"] = 0.0
        _PESO_RUNTIME["alineacion"] = 0.0
        totales_fase["letra"] = 0
        totales_fase["alineacion"] = 0
        fases_cerradas.update({"letra", "alineacion"})
    elif not alinear_lrc:
        peso_a = float(_PESO_RUNTIME.pop("alineacion", 0.0) or 0.0)
        if peso_a:
            _PESO_RUNTIME["letra"] = float(_PESO_RUNTIME.get("letra", 0.0)) + peso_a
        totales_fase["alineacion"] = 0
        fases_cerradas.add("alineacion")
    if not con_portada and not con_canvas:
        _PESO_RUNTIME["extras"] = 0.0
        totales_fase["extras"] = 0
        fases_cerradas.add("extras")
    # Redistribuye pesos a fases activas
    peso_activo = sum(float(v or 0) for v in _PESO_RUNTIME.values() if float(v or 0) > 0)
    if peso_activo > 0:
        _PESO_RUNTIME = {
            k: (float(v) / peso_activo if float(v or 0) > 0 else 0.0)
            for k, v in _PESO_RUNTIME.items()
        }

    def _nombre(track: dict) -> str:
        return f"{track.get('artista', '')} - {track.get('cancion', '')}".strip(" -")

    def _pct() -> float:
        acc = 0.0
        for fase, peso in _PESO_RUNTIME.items():
            if peso <= 0:
                continue
            tot = totales_fase.get(fase)
            if tot is None:
                # Fase aún no empezada
                continue
            if tot <= 0:
                if fase in fases_cerradas:
                    acc += peso
                continue
            hechos = min(max(int(hechos_fase.get(fase) or 0), 0), tot)
            acc += peso * (hechos / tot)
        return min(100.0, acc * 100.0)

    def _emit_fase(fase: str):
        if not on_fase:
            return
        with lock:
            act = list(activas.values())
            pct = _pct()
            hechos = hechos_fase.get(fase, 0)
            tot = totales_fase.get(fase, 0)
        on_fase(fase, hechos, tot, act, pct)

    def _marcar_inicio(index: int, track: dict, fase: str):
        nombre = _nombre(track)
        with lock:
            activas[index] = nombre
            act = list(activas.values())
        if on_inicio:
            on_inicio(index, track, act)
        _emit_fase(fase)

    def _marcar_fin(index: int, fase: str):
        with lock:
            activas.pop(index, None)
            hechos_fase[fase] = hechos_fase.get(fase, 0) + 1
        _emit_fase(fase)

    def _idx_track(index: int, track: dict) -> int:
        try:
            idx = int(track.get("indice") or 0)
        except (TypeError, ValueError):
            idx = 0
        return idx if idx > 0 else index + 1

    def _run_fase(fase: str, indices: list[int], n_w: int, fn):
        if not indices:
            totales_fase[fase] = 0
            hechos_fase[fase] = 0
            fases_cerradas.add(fase)
            _emit_fase(fase)
            return
        totales_fase[fase] = len(indices)
        hechos_fase[fase] = 0
        _emit_fase(fase)

        def _job(index: int):
            if cancelado and cancelado():
                return
            track = tracks[index]
            _marcar_inicio(index, track, fase)
            try:
                fn(index, track)
            finally:
                _marcar_fin(index, fase)

        with ThreadPoolExecutor(max_workers=max(1, min(n_w, len(indices)))) as pool:
            futs = [pool.submit(_job, i) for i in indices]
            for fut in as_completed(futs):
                fut.result()
        fases_cerradas.add(fase)
        _emit_fase(fase)

    # --- Fase 1: audios (o stub si con_audio=False) ---
    def _audio(index: int, track: dict):
        try:
            usa_compartida = bool(portada_bytes)
            portada_url_track = "" if usa_compartida else (track.get("portada_url") or "")
            artista = track.get("artista") or track.get("artista_pedido") or ""
            cancion = track.get("cancion") or track.get("cancion_pedida") or ""
            kwargs = dict(
                carpeta=carpeta,
                artista=artista,
                cancion=cancion,
                carpeta_por_cancion=True,
                indice=_idx_track(index, track),
                total=total,
                duracion_objetivo=track.get("duracion_spotify") or track.get("duracion") or None,
                spotify_track_id=track.get("spotify_track_id") or "",
                portada_url=portada_url_track,
            )
            if con_audio:
                item = _fase_audio(
                    origen=track["origen"],
                    formato=formato,
                    calidad=calidad,
                    **kwargs,
                )
            else:
                item = _fase_stub(**kwargs)
            with lock:
                items_ok[index] = item
                completadas.append(item)
                comp = list(completadas)
                errs = list(errores)
                act = list(activas.values())
            if on_ok:
                on_ok(index, track, item, comp, errs, act)
        except Exception as e:
            err = {
                "artista": track.get("artista") or track.get("artista_pedido") or "",
                "cancion": track.get("cancion") or track.get("cancion_pedida") or "",
                "error": str(e),
            }
            with lock:
                errores.append(err)
                comp = list(completadas)
                errs = list(errores)
                act = list(activas.values())
            if on_error:
                on_error(index, track, err, comp, errs, act)

    _run_fase("audio", list(range(total)), n_workers if con_audio else n_meta, _audio)

    indices_ok = sorted(items_ok.keys())
    if cancelado and cancelado():
        return {"completadas": completadas, "errores": errores, "workers": n_workers}

    # --- Fase 2: letras (sin alinear) ---
    if con_letra and indices_ok:
        def _letra(index: int, track: dict):
            item = items_ok.get(index)
            if not item:
                return
            try:
                _fase_letra(item, alinear_lrc=False)
            except Exception:
                item["letra_ok"] = False
                item["tiene_lrc"] = False

        _run_fase("letra", indices_ok, n_meta, _letra)
    else:
        _run_fase("letra", [], n_meta, lambda i, t: None)

    if cancelado and cancelado():
        return {"completadas": completadas, "errores": errores, "workers": n_workers}

    # --- Fase 3: portada + canvas ---
    def _extras(index: int, track: dict):
        item = items_ok.get(index)
        if not item:
            return
        try:
            _fase_extras(
                item,
                portada_bytes=portada_bytes if portada_bytes else None,
                portada_ext=portada_ext,
                con_portada=con_portada,
                con_canvas=con_canvas,
                apple_canvas_fallback=con_canvas and not es_album,
            )
        except Exception:
            item.setdefault("portada_ok", False)
            item.setdefault("canvas_ok", False)

    if con_portada or con_canvas:
        _run_fase("extras", indices_ok, n_meta, _extras)
    else:
        _run_fase("extras", [], n_meta, lambda i, t: None)

    # Álbum: motion Apple una vez para todas las pistas sin canvas Spotify
    if con_canvas and es_album and completadas:
        sin_canvas = [
            c for c in completadas
            if c.get("carpeta") and not c.get("canvas_ok")
        ]
        if sin_canvas:
            art = (album_artista or "").strip()
            alb = (album_nombre or "").strip()
            if not art:
                art = (completadas[0].get("artista") or "").strip()
            if art or alb:
                carpetas = [c["carpeta"] for c in sin_canvas]
                escritos = aplicar_motion_apple_a_carpetas(
                    carpetas, artista=art, album=alb, nombre_archivo="canvas.mp4"
                )
                if escritos:
                    por_carpeta = {os.path.abspath(p): p for p in escritos}
                    for c in sin_canvas:
                        key = os.path.abspath(c.get("carpeta") or "")
                        if key in por_carpeta:
                            c["archivo_canvas"] = "canvas.mp4"
                            c["canvas_ok"] = True
                            c["canvas_fuente"] = "apple_music"

    if cancelado and cancelado():
        return {"completadas": completadas, "errores": errores, "workers": n_workers}

    # --- Fase 4: alineación LRC (OFF por defecto; onset deformaba el sync) ---
    indices_align = [
        i for i in indices_ok
        if items_ok.get(i, {}).get("tiene_lrc") and items_ok.get(i, {}).get("ruta")
    ]
    if con_letra and alinear_lrc and indices_align:
        def _align(index: int, track: dict):
            item = items_ok.get(index)
            if not item:
                return
            try:
                _fase_alinear(item)
            except Exception as e:
                item["alineacion_lrc"] = {
                    "ok": False,
                    "mensaje": f"Error alineando: {e}",
                }

        _run_fase("alineacion", indices_align, n_align, _align)
    else:
        _run_fase("alineacion", [], n_align, lambda i, t: None)

    return {
        "completadas": completadas,
        "errores": errores,
        "workers": n_workers,
        "workers_meta": n_meta,
        "workers_alineacion": n_align,
    }
