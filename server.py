"""
local-music-toolkit — servidor web local (Flask)
------------------------------------------------
Proyecto educativo. Corre en tu PC; la UI también se puede abrir
desde el celular en la misma red WiFi.

Uso: contenido propio, con licencia libre, o con permiso.
Respeta derechos de autor y los Términos de YouTube / Spotify.

Requisitos:
    pip install -r requirements.txt
    ffmpeg (PATH o botón de la UI)

Para ejecutar:
    python server.py

Luego:
    - En tu PC:      http://localhost:5000
    - En tu celular: http://TU_IP_LOCAL:5000
"""

import os
import socket
import threading
import time
import uuid

from flask import Flask, request, jsonify, send_from_directory, Response

from batch_download import descargar_pista, descargar_tracks_paralelo, workers_recomendados
from canvas import _extraer_sp_dc, leer_sp_dc
import mantenimiento
from preview import previsualizar_entrada, rebuscar_cancion
from ytdlp_config import (
    es_coleccion_spotify,
    es_url_spotify,
    limpiar_nombre_carpeta,
    resolver_entrada,
)

# Preferir ffmpeg de tools/ si ya está instalado
mantenimiento.asegurar_path_ffmpeg()
RUTA_SP_DC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sp_dc.txt")

app = Flask(__name__)

CARPETA_SALIDA = os.path.join(os.getcwd(), "descargas")
os.makedirs(CARPETA_SALIDA, exist_ok=True)

# Guarda el progreso de cada descarga en memoria: {job_id: {...}}
trabajos = {}
# Previews pendientes de confirmación: {preview_id: {...}}
previews = {}
dialogo_carpeta_lock = threading.Lock()

# Limita conversiones simultáneas para no saturar la CPU.
MAX_CONCURRENTES = 3
semaforo_descargas = threading.Semaphore(MAX_CONCURRENTES)

CALIDADES_VALIDAS = {"mejor", "1080", "720", "480", "360"}


def _fmt_duracion(segundos) -> str:
    try:
        seg = int(max(0, round(float(segundos))))
    except (TypeError, ValueError):
        return ""
    if seg < 60:
        return f"{seg}s"
    mins, sec = divmod(seg, 60)
    if mins < 60:
        return f"{mins}m {sec:02d}s"
    horas, mins = divmod(mins, 60)
    return f"{horas}h {mins:02d}m"


def _actualizar_eta_job(job: dict, porcentaje) -> None:
    """Estima tiempo restante a partir del % global y el reloj de inicio."""
    try:
        pct = float(porcentaje or 0)
    except (TypeError, ValueError):
        pct = 0.0
    inicio = job.get("inicio_ts")
    if not inicio:
        job["inicio_ts"] = time.time()
        inicio = job["inicio_ts"]
    elapsed = max(0.0, time.time() - float(inicio))
    job["transcurrido_seg"] = elapsed
    job["transcurrido_texto"] = _fmt_duracion(elapsed)
    if pct >= 99.5:
        job["eta_seg"] = 0
        job["eta_texto"] = "0s"
        return
    if pct < 4.0 or elapsed < 2.5:
        job["eta_seg"] = None
        job["eta_texto"] = None
        return
    eta = elapsed * (100.0 - pct) / pct
    prev = job.get("eta_seg")
    if isinstance(prev, (int, float)) and prev >= 0:
        eta = 0.7 * float(prev) + 0.3 * eta
    job["eta_seg"] = eta
    job["eta_texto"] = _fmt_duracion(eta)


FORMATOS_VALIDOS = {"mp4", "wav", "m4a"}


def hook_progreso(job_id):
    def hook(d):
        job = trabajos.get(job_id)
        if not job:
            return
        if d["status"] == "downloading":
            porcentaje_str = d.get("_percent_str", "0%").strip().replace("%", "")
            try:
                job["porcentaje"] = float(porcentaje_str)
            except ValueError:
                pass
            job["velocidad"] = d.get("_speed_str", "").strip()
            job["estado"] = "descargando"
            _actualizar_eta_job(job, job.get("porcentaje"))
        elif d["status"] == "finished":
            job["estado"] = "procesando"
            _actualizar_eta_job(job, job.get("porcentaje") or 95)
    return hook


def resolver_carpeta(carpeta):
    """Valida y crea la carpeta de destino en el PC del servidor."""
    ruta = (carpeta or "").strip() or CARPETA_SALIDA
    ruta = os.path.abspath(ruta)
    os.makedirs(ruta, exist_ok=True)
    return ruta


def _falta_sp_dc_para(
    data: dict | None = None,
    opts: dict | None = None,
    fuente: str = "",
) -> bool:
    """
    True si hace falta sp_dc y no está configurada.
    Se pide con Canvas marcado o con Spotify (link/fuente).
    """
    if leer_sp_dc():
        return False
    data = data or {}
    opts = opts or _opciones_job(data)
    if opts.get("canvas", True):
        return True
    fuente = (fuente or data.get("fuente") or "").strip().lower()
    if fuente.startswith("spotify"):
        return True
    url = (data.get("url") or data.get("spotify_url") or "").strip()
    return es_url_spotify(url)


def _respuesta_guia_sp_dc(motivo: str = ""):
    return jsonify({
        "error": motivo or "Falta configurar la cookie sp_dc de Spotify.",
        "redirect": "/guia-sp-dc",
        "sp_dc": False,
    }), 409


def _opciones_job(data: dict | None = None, prev: dict | None = None) -> dict:
    """audio / letra / portada / canvas (default True)."""
    src = {}
    if prev:
        src.update(prev.get("opciones") or {})
        if "letra" in prev and "letra" not in src:
            src["letra"] = prev.get("letra")
    if data:
        for k in ("audio", "letra", "portada", "canvas"):
            if k in data:
                src[k] = data.get(k)
    return {
        "audio": bool(src.get("audio", True)),
        "letra": bool(src.get("letra", True)),
        "portada": bool(src.get("portada", True)),
        "canvas": bool(src.get("canvas", True)),
    }


def descargar_en_hilo(job_id, url, formato, calidad, carpeta, opciones=None):
    job = trabajos[job_id]
    opts = opciones or _opciones_job()
    con_letra = opts.get("letra", True)
    job["estado"] = "en_cola"
    job["inicio_ts"] = time.time()
    job["eta_seg"] = None
    job["eta_texto"] = None
    job["transcurrido_texto"] = "0s"

    with semaforo_descargas:
        if job.get("estado") == "cancelado":
            return

        es_busqueda = url.startswith("ytsearch")
        job["estado"] = "buscando" if es_busqueda else "iniciando"
        try:
            def _hook(d):
                hook_progreso(job_id)(d)

            item = descargar_pista(
                origen=url,
                formato=formato,
                carpeta=carpeta,
                artista=job.get("artista") or "",
                cancion=job.get("cancion") or "",
                con_letra=con_letra,
                calidad=calidad,
                progress_hooks=[_hook],
                portada_url=job.get("portada_url") or "",
                spotify_track_id=job.get("spotify_track_id") or "",
                carpeta_por_cancion=True,
                duracion_objetivo=job.get("duracion_spotify") or job.get("duracion") or None,
                con_audio=opts.get("audio", True),
                con_portada=opts.get("portada", True),
                con_canvas=opts.get("canvas", True),
            )

            job["archivo"] = item.get("archivo")
            job["carpeta"] = item.get("carpeta") or carpeta
            job["titulo"] = item.get("titulo")
            if item.get("archivo_letra"):
                job["archivo_letra"] = item["archivo_letra"]
                job["letra"] = {"ok": True, "archivo": item["archivo_letra"]}
            elif con_letra:
                job["letra"] = {"ok": False}
            if item.get("archivo_portada"):
                job["archivo_portada"] = item["archivo_portada"]

            job["estado"] = "listo"
            job["porcentaje"] = 100

        except Exception as e:
            job["estado"] = "error"
            job["error"] = str(e)


def descargar_album_en_hilo(job_id, tracks, formato, calidad, carpeta, opciones=None):
    job = trabajos[job_id]
    total = len(tracks)
    n_workers = workers_recomendados(formato, total)
    job["estado"] = "descargando"
    job["inicio_ts"] = time.time()
    job["eta_seg"] = None
    job["eta_texto"] = None
    job["transcurrido_texto"] = "0s"
    if job.get("tipo") not in ("album", "playlist"):
        job["tipo"] = "album"
    job["total"] = total
    job["completadas"] = []
    job["errores"] = []
    job["carpeta"] = carpeta
    job["workers"] = n_workers
    job["cancion_actual"] = ""
    job["activas"] = []

    _ESTADO_FASE = {
        "audio": "descargando",
        "letra": "letra",
        "extras": "extras",
        "alineacion": "alineacion",
    }
    _LABEL_FASE = {
        "audio": "Audios",
        "letra": "Letras",
        "extras": "Portadas/canvas",
        "alineacion": "Alineando letras",
    }

    def _actualizar(completadas, errores, activas, porcentaje=None, fase=None, hechos_fase=None, total_fase=None):
        if job.get("estado") == "cancelado":
            return
        hechos = len(completadas) + len(errores)
        job["completadas"] = completadas
        job["errores"] = errores
        job["activas"] = activas
        job["actual"] = hechos
        if porcentaje is not None:
            job["porcentaje"] = float(porcentaje)
        else:
            job["porcentaje"] = (hechos / max(total, 1)) * 100
        job["cancion_actual"] = ", ".join(activas[:3]) if activas else ""
        _actualizar_eta_job(job, job.get("porcentaje"))
        if fase:
            job["fase"] = fase
            job["fase_label"] = _LABEL_FASE.get(fase, fase)
            job["fase_hechos"] = hechos_fase
            job["fase_total"] = total_fase
            job["estado"] = _ESTADO_FASE.get(fase, "descargando")
        elif activas:
            job["estado"] = "descargando"

    portada_album = ""
    es_album = job.get("tipo") == "album"
    if es_album:
        portada_album = (
            job.get("portada_url")
            or (tracks[0].get("portada_url") if tracks else "")
            or ""
        )

    opts = opciones or job.get("opciones") or _opciones_job()
    con_letra = opts.get("letra", True)
    resultado = descargar_tracks_paralelo(
        tracks=tracks,
        formato=formato,
        carpeta=carpeta,
        con_letra=con_letra,
        calidad=calidad,
        workers=n_workers,
        on_inicio=lambda i, t, activas: _actualizar(
            job.get("completadas") or [],
            job.get("errores") or [],
            activas,
            porcentaje=job.get("porcentaje"),
            fase=job.get("fase"),
            hechos_fase=job.get("fase_hechos"),
            total_fase=job.get("fase_total"),
        ),
        on_ok=lambda i, t, item, comp, errs, activas: (
            _actualizar(
                comp,
                errs,
                activas,
                porcentaje=job.get("porcentaje"),
                fase=job.get("fase"),
                hechos_fase=job.get("fase_hechos"),
                total_fase=job.get("fase_total"),
            ),
            job.update({"archivo": item.get("archivo"), "titulo": item.get("titulo")}),
        ),
        on_error=lambda i, t, err, comp, errs, activas: _actualizar(
            comp,
            errs,
            activas,
            porcentaje=job.get("porcentaje"),
            fase=job.get("fase"),
            hechos_fase=job.get("fase_hechos"),
            total_fase=job.get("fase_total"),
        ),
        on_fase=lambda fase, hechos, tot, activas, pct: _actualizar(
            job.get("completadas") or [],
            job.get("errores") or [],
            activas,
            porcentaje=pct,
            fase=fase,
            hechos_fase=hechos,
            total_fase=tot,
        ),
        cancelado=lambda: job.get("estado") == "cancelado",
        portada_album_url=portada_album if opts.get("portada", True) else "",
        portada_playlist_url=(
            "" if es_album or not opts.get("portada", True) else (job.get("portada_url") or "")
        ),
        es_album=es_album,
        album_artista=job.get("artista") or "",
        album_nombre=job.get("album") or "",
        con_audio=opts.get("audio", True),
        con_portada=opts.get("portada", True),
        con_canvas=opts.get("canvas", True),
    )

    job["completadas"] = resultado["completadas"]
    job["errores"] = resultado["errores"]
    job["activas"] = []
    job["cancion_actual"] = ""
    job["porcentaje"] = 100
    job["estado"] = "listo"
    if not job["completadas"] and job["errores"]:
        job["estado"] = "error"
        job["error"] = f"No se pudo descargar ninguna pista ({len(job['errores'])} errores)"


@app.route("/")
def index():
    return Response(PAGINA_HTML, mimetype="text/html")


@app.route("/guia-sp-dc")
def guia_sp_dc():
    return Response(GUIA_SP_DC_HTML, mimetype="text/html")


@app.route("/guia-sp-dc/guardar", methods=["POST"])
def guia_sp_dc_guardar():
    data = request.get_json(silent=True) or {}
    crudo = (data.get("sp_dc") or data.get("cookie") or "").strip()
    valor = _extraer_sp_dc(crudo)
    if not valor:
        return jsonify({
            "error": "No se encontró sp_dc. Pega el valor o el Cookie completo.",
        }), 400
    try:
        with open(RUTA_SP_DC, "w", encoding="utf-8") as f:
            f.write(valor.strip() + "\n")
    except OSError as e:
        return jsonify({"error": f"No se pudo guardar sp_dc.txt: {e}"}), 500
    if not leer_sp_dc():
        return jsonify({"error": "Se guardó el archivo pero no se pudo leer sp_dc."}), 500
    return jsonify({"ok": True, "redirect": "/"})


@app.route("/mantenimiento/estado")
def mantenimiento_estado():
    return jsonify(mantenimiento.estado_sistema())


@app.route("/mantenimiento/actualizar", methods=["POST"])
def mantenimiento_actualizar():
    job_id = mantenimiento.iniciar_actualizacion()
    return jsonify({"job_id": job_id})


@app.route("/mantenimiento/ffmpeg", methods=["POST"])
def mantenimiento_ffmpeg():
    job_id = mantenimiento.iniciar_ffmpeg()
    return jsonify({"job_id": job_id})


@app.route("/mantenimiento/job/<job_id>")
def mantenimiento_job(job_id):
    job = mantenimiento.get_job(job_id)
    if not job:
        return jsonify({"error": "Trabajo no encontrado"}), 404
    return jsonify(job)


@app.route("/config")
def config():
    return jsonify({
        "carpeta_default": CARPETA_SALIDA,
        "sistema": mantenimiento.estado_sistema(),
        "max_concurrentes": MAX_CONCURRENTES,
    })


@app.route("/elegir-carpeta", methods=["POST"])
def elegir_carpeta():
    """Abre el selector nativo de carpetas en el PC del servidor."""
    data = request.get_json(silent=True) or {}
    inicial = (data.get("carpeta") or "").strip() or CARPETA_SALIDA

    if not dialogo_carpeta_lock.acquire(blocking=False):
        return jsonify({"error": "Ya hay un selector de carpeta abierto en la PC."}), 409

    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        root.update()
        carpeta = filedialog.askdirectory(
            title="Elegir carpeta de descarga",
            initialdir=inicial if os.path.isdir(inicial) else CARPETA_SALIDA,
            parent=root,
        )
        root.destroy()

        if not carpeta:
            return jsonify({"cancelado": True})

        return jsonify({"carpeta": os.path.abspath(carpeta)})
    except Exception as e:
        return jsonify({"error": f"No se pudo abrir el selector: {e}"}), 500
    finally:
        dialogo_carpeta_lock.release()


@app.route("/preview", methods=["POST"])
def preview():
    """Busca en YouTube y devuelve lista para confirmar (sin descargar)."""
    data = request.get_json() or {}
    url = (data.get("url") or "").strip()
    artista = (data.get("artista") or "").strip()
    cancion = (data.get("cancion") or "").strip()
    busqueda = (data.get("busqueda") or "").strip()
    formato = data.get("formato", "m4a")
    calidad = data.get("calidad", "mejor")
    carpeta = data.get("carpeta", CARPETA_SALIDA)
    opts = _opciones_job(data)
    if not any(opts.values()):
        return jsonify({"error": "Marca al menos una opción (audio, letra, portada o canvas)"}), 400
    if _falta_sp_dc_para(data, opts):
        return _respuesta_guia_sp_dc(
            "Para Spotify/Canvas hace falta la cookie sp_dc. Te llevo a la guía."
        )

    if formato not in FORMATOS_VALIDOS:
        return jsonify({"error": "Formato no válido"}), 400
    if formato == "mp4" and calidad not in CALIDADES_VALIDAS:
        return jsonify({"error": "Calidad no válida"}), 400

    try:
        resultado = previsualizar_entrada(
            url=url, artista=artista, cancion=cancion, busqueda=busqueda
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 400

    try:
        carpeta = resolver_carpeta(carpeta)
    except OSError as e:
        return jsonify({"error": f"No se pudo usar esa carpeta: {e}"}), 400

    meta = resultado["resuelto"]
    if meta.get("tipo") in ("album", "playlist"):
        dueño = meta.get("artista") or ("Playlist" if meta.get("tipo") == "playlist" else "Album")
        nombre = meta.get("album") or ("Playlist" if meta.get("tipo") == "playlist" else "Album")
        if meta.get("tipo") == "playlist":
            sub = limpiar_nombre_carpeta(f"Playlist - {nombre}")
        else:
            sub = limpiar_nombre_carpeta(f"{dueño} - {nombre}")
        carpeta_destino = os.path.join(carpeta, sub)
    else:
        carpeta_destino = carpeta

    preview_id = str(uuid.uuid4())
    previews[preview_id] = {
        "tracks": resultado["tracks"],
        "meta": meta,
        "formato": formato,
        "calidad": calidad,
        "letra": opts["letra"],
        "opciones": opts,
        "carpeta": carpeta,
        "carpeta_destino": carpeta_destino,
    }

    return jsonify({
        "preview_id": preview_id,
        "meta": meta,
        "tracks": resultado["tracks"],
        "carpeta": carpeta_destino,
        "formato": formato,
    })


@app.route("/preview/rebuscar", methods=["POST"])
def preview_rebuscar():
    """Vuelve a buscar una sola canción de la vista previa (o fija un link de YT)."""
    data = request.get_json() or {}
    preview_id = (data.get("preview_id") or "").strip()
    query = (data.get("query") or "").strip()
    youtube_url = (data.get("youtube_url") or "").strip()
    # otra_opcion se mantiene por compat; siempre excluimos el actual al rebuscar
    bool(data.get("otra_opcion"))

    try:
        index = int(data.get("index"))
    except (TypeError, ValueError):
        return jsonify({"error": "Índice de canción inválido"}), 400

    prev = previews.get(preview_id)
    if not prev:
        return jsonify({"error": "La vista previa expiró. Vuelve a buscar."}), 400

    tracks = prev.get("tracks") or []
    if index < 0 or index >= len(tracks):
        return jsonify({"error": "Esa canción no está en la vista previa"}), 400

    actual = tracks[index]
    artista = actual.get("artista_pedido") or ""
    cancion = actual.get("cancion_pedida") or ""
    q = query or actual.get("query") or ""
    duracion_obj = (
        actual.get("duracion_spotify")
        or (prev.get("meta") or {}).get("duracion")
        or None
    )
    try:
        duracion_obj = int(duracion_obj or 0) or None
    except (TypeError, ValueError):
        duracion_obj = None

    # Siempre excluye el video actual y los ya vistos (si no, "Rebuscar" devolvía lo mismo)
    excluir = []
    if not youtube_url:
        if actual.get("id"):
            excluir.append(actual["id"])
        for vid in actual.get("_vistos") or []:
            if vid and vid not in excluir:
                excluir.append(vid)

    try:
        nuevo = rebuscar_cancion(
            artista=artista,
            cancion=cancion,
            query=q,
            duracion_objetivo=duracion_obj,
            excluir_ids=excluir or None,
            youtube_url=youtube_url,
            isrc=actual.get("isrc") or "",
            spotify_track_id=actual.get("spotify_track_id") or "",
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 400

    # Conserva metadatos Spotify / selección
    nuevo["index"] = index
    nuevo["artista_pedido"] = artista
    nuevo["cancion_pedida"] = cancion
    nuevo["spotify_track_id"] = actual.get("spotify_track_id") or ""
    nuevo["isrc"] = nuevo.get("isrc") or actual.get("isrc") or ""
    nuevo["portada_url"] = actual.get("portada_url") or ""
    nuevo["duracion_spotify"] = actual.get("duracion_spotify") or duracion_obj or 0
    nuevo["indice"] = actual.get("indice") or (index + 1)
    nuevo["seleccionada"] = True
    nuevo["ok"] = True
    nuevo["origen_busqueda"] = nuevo.get("origen") or ""
    vistos = list(actual.get("_vistos") or [])
    if actual.get("id") and actual["id"] not in vistos:
        vistos.append(actual["id"])
    if nuevo.get("id") and nuevo["id"] not in vistos:
        vistos.append(nuevo["id"])
    nuevo["_vistos"] = vistos

    tracks[index] = nuevo
    prev["tracks"] = tracks

    return jsonify({
        "preview_id": preview_id,
        "index": index,
        "track": nuevo,
    })


@app.route("/start", methods=["POST"])
def start():
    data = request.get_json() or {}
    preview_id = (data.get("preview_id") or "").strip()
    formato = data.get("formato", "m4a")
    calidad = data.get("calidad", "mejor")
    carpeta = data.get("carpeta", CARPETA_SALIDA)
    opts = _opciones_job(data)

    # Flujo nuevo: confirmar preview ya resuelto en YouTube
    if preview_id:
        prev = previews.get(preview_id)
        if not prev:
            return jsonify({"error": "La vista previa expiró. Vuelve a buscar."}), 400

        formato = prev.get("formato") or formato
        calidad = prev.get("calidad") or calidad
        opts = _opciones_job(data, prev)
        if not any(opts.values()):
            return jsonify({"error": "Marca al menos una opción (audio, letra, portada o canvas)"}), 400
        meta = prev.get("meta") or {}
        if _falta_sp_dc_para(
            {"url": meta.get("spotify_url") or "", "fuente": meta.get("fuente") or ""},
            opts,
            fuente=meta.get("fuente") or "",
        ):
            return _respuesta_guia_sp_dc(
                "Para Spotify/Canvas hace falta la cookie sp_dc. Te llevo a la guía."
            )
        con_letra = opts["letra"]
        todos = prev.get("tracks") or []

        indices = data.get("indices")
        if indices is None:
            elegidos = [t for t in todos if t.get("ok") and t.get("seleccionada", True) and t.get("origen")]
        else:
            elegidos = []
            for i in indices:
                try:
                    i = int(i)
                except (TypeError, ValueError):
                    continue
                if 0 <= i < len(todos) and todos[i].get("ok") and todos[i].get("origen"):
                    elegidos.append(todos[i])

        if not elegidos:
            return jsonify({"error": "No hay canciones seleccionadas para descargar"}), 400

        try:
            carpeta = resolver_carpeta(prev.get("carpeta_destino") or prev.get("carpeta") or carpeta)
        except OSError as e:
            return jsonify({"error": f"No se pudo usar esa carpeta: {e}"}), 400

        tracks = []
        for t in elegidos:
            # Playlist: NUNCA uses la portada de la playlist; se resuelve por track_id
            if meta.get("tipo") == "playlist":
                portada_tr = ""
            else:
                portada_tr = t.get("portada_url") or meta.get("portada_url") or ""
            tracks.append({
                "artista": t.get("artista_pedido") or "",
                "cancion": t.get("cancion_pedida") or t.get("titulo") or "",
                "origen": t.get("origen"),
                "query": t.get("query") or "",
                "titulo_yt": t.get("titulo") or "",
                "canal": t.get("canal") or "",
                "spotify_track_id": t.get("spotify_track_id") or "",
                "portada_url": portada_tr,
                "duracion": t.get("duracion") or 0,
                "duracion_spotify": t.get("duracion_spotify") or meta.get("duracion") or 0,
                "indice": t.get("indice") or (len(tracks) + 1),
            })

        es_coleccion = meta.get("tipo") in ("album", "playlist") or len(tracks) > 1
        tipo_job = meta.get("tipo") if meta.get("tipo") in ("album", "playlist") else (
            "album" if es_coleccion else "simple"
        )
        # Álbum: misma portada para todas
        if meta.get("tipo") == "album" and meta.get("portada_url"):
            for tr in tracks:
                tr["portada_url"] = meta["portada_url"]
                tr["portada_compartida"] = True
        elif meta.get("tipo") == "playlist":
            for tr in tracks:
                tr["portada_url"] = ""
                tr["portada_compartida"] = False
        job_id = str(uuid.uuid4())
        trabajos[job_id] = {
            "estado": "en_cola",
            "porcentaje": 0,
            "velocidad": "",
            "carpeta": carpeta,
            "busqueda": False,
            "fuente": meta.get("fuente", ""),
            "query": meta.get("query", ""),
            "artista": meta.get("artista", ""),
            "cancion": meta.get("cancion", ""),
            "album": meta.get("album", ""),
            "portada_url": meta.get("portada_url", ""),
            "con_letra": con_letra,
            "opciones": opts,
            "tipo": tipo_job,
            "total": len(tracks),
            "actual": 0,
            "completadas": [],
            "errores": [],
        }

        if es_coleccion:
            hilo = threading.Thread(
                target=descargar_album_en_hilo,
                args=(job_id, tracks, formato, calidad, carpeta, opts),
                daemon=True,
            )
        else:
            t0 = tracks[0]
            trabajos[job_id]["artista"] = t0.get("artista") or trabajos[job_id]["artista"]
            trabajos[job_id]["cancion"] = t0.get("cancion") or trabajos[job_id]["cancion"]
            trabajos[job_id]["portada_url"] = t0.get("portada_url") or meta.get("portada_url") or ""
            trabajos[job_id]["spotify_track_id"] = t0.get("spotify_track_id") or ""
            trabajos[job_id]["duracion_spotify"] = (
                t0.get("duracion_spotify") or meta.get("duracion") or 0
            )
            hilo = threading.Thread(
                target=descargar_en_hilo,
                args=(job_id, t0["origen"], formato, calidad, carpeta, opts),
                daemon=True,
            )
        hilo.start()
        previews.pop(preview_id, None)

        return jsonify({
            "job_id": job_id,
            "carpeta": carpeta,
            "fuente": meta.get("fuente", ""),
            "artista": trabajos[job_id]["artista"],
            "cancion": trabajos[job_id]["cancion"],
            "album": meta.get("album", ""),
            "total": len(tracks),
            "tipo": trabajos[job_id]["tipo"],
            "letra": con_letra,
            "opciones": opts,
            "formato": formato,
        })

    # Compatibilidad: start directo sin preview
    url = (data.get("url") or "").strip()
    artista = (data.get("artista") or "").strip()
    cancion = (data.get("cancion") or "").strip()
    busqueda = (data.get("busqueda") or "").strip()
    if _falta_sp_dc_para(data, opts):
        return _respuesta_guia_sp_dc(
            "Para Spotify/Canvas hace falta la cookie sp_dc. Te llevo a la guía."
        )

    try:
        resuelto = resolver_entrada(
            url=url, artista=artista, cancion=cancion, busqueda=busqueda
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 400

    es_coleccion = es_coleccion_spotify(resuelto.get("fuente") or "")
    origen = resuelto.get("origen") or ""
    tracks = resuelto.get("tracks") or []

    if es_coleccion:
        if not tracks:
            return jsonify({"error": "La colección no tiene canciones"}), 400
    elif not origen:
        return jsonify({"error": "Falta el link (YouTube/Spotify) o el artista/canción"}), 400

    if formato not in FORMATOS_VALIDOS:
        return jsonify({"error": "Formato no válido"}), 400

    if formato == "mp4" and calidad not in CALIDADES_VALIDAS:
        return jsonify({"error": "Calidad no válida"}), 400

    try:
        carpeta = resolver_carpeta(carpeta)
    except OSError as e:
        return jsonify({"error": f"No se pudo usar esa carpeta: {e}"}), 400

    if es_coleccion:
        dueño = resuelto.get("artista") or "Spotify"
        nombre = resuelto.get("album") or "Coleccion"
        if resuelto.get("fuente") == "spotify_playlist":
            sub = limpiar_nombre_carpeta(f"Playlist - {nombre}")
        else:
            sub = limpiar_nombre_carpeta(f"{dueño} - {nombre}")
        carpeta = resolver_carpeta(os.path.join(carpeta, sub))

    tipo_job = (
        "playlist" if resuelto.get("fuente") == "spotify_playlist"
        else "album" if es_coleccion else "simple"
    )
    if es_coleccion and tipo_job == "album":
        for tr in tracks:
            if not tr.get("portada_url"):
                tr["portada_url"] = resuelto.get("portada_url") or ""
            tr["portada_compartida"] = True
    elif es_coleccion and tipo_job == "playlist":
        for tr in tracks:
            # Nunca uses el cover de la playlist como portada de canción
            tr["portada_url"] = ""
            tr["portada_compartida"] = False

    job_id = str(uuid.uuid4())
    trabajos[job_id] = {
        "estado": "en_cola",
        "porcentaje": 0,
        "velocidad": "",
        "carpeta": carpeta,
        "busqueda": (not es_coleccion) and origen.startswith("ytsearch"),
        "fuente": resuelto.get("fuente", ""),
        "query": resuelto.get("query", ""),
        "artista": resuelto.get("artista", "") or artista,
        "cancion": resuelto.get("cancion", "") or cancion,
        "album": resuelto.get("album", ""),
        "portada_url": resuelto.get("portada_url", ""),
        "spotify_track_id": resuelto.get("spotify_track_id", ""),
        "duracion_spotify": resuelto.get("duracion", 0),
        "con_letra": opts["letra"],
        "opciones": opts,
        "tipo": tipo_job,
        "total": len(tracks) if es_coleccion else 1,
        "actual": 0,
        "completadas": [],
        "errores": [],
    }

    if not any(opts.values()):
        return jsonify({"error": "Marca al menos una opción (audio, letra, portada o canvas)"}), 400

    if es_coleccion:
        hilo = threading.Thread(
            target=descargar_album_en_hilo,
            args=(job_id, tracks, formato, calidad, carpeta, opts),
            daemon=True,
        )
    else:
        hilo = threading.Thread(
            target=descargar_en_hilo,
            args=(job_id, origen, formato, calidad, carpeta, opts),
            daemon=True,
        )
    hilo.start()

    return jsonify({
        "job_id": job_id,
        "carpeta": carpeta,
        "busqueda": trabajos[job_id]["busqueda"],
        "fuente": resuelto.get("fuente", ""),
        "query": resuelto.get("query", ""),
        "artista": trabajos[job_id]["artista"],
        "cancion": trabajos[job_id]["cancion"],
        "album": resuelto.get("album", ""),
        "total": trabajos[job_id]["total"],
        "tipo": trabajos[job_id]["tipo"],
        "letra": opts["letra"],
        "opciones": opts,
    })


@app.route("/status/<job_id>")
def status(job_id):
    job = trabajos.get(job_id)
    if not job:
        return jsonify({"error": "Trabajo no encontrado"}), 404
    return jsonify(job)


@app.route("/archivo/<job_id>/<nombre>")
def descargar_archivo(job_id, nombre):
    job = trabajos.get(job_id)
    if not job or not job.get("carpeta"):
        return jsonify({"error": "Trabajo no encontrado"}), 404
    return send_from_directory(job["carpeta"], nombre, as_attachment=True)


def obtener_ip_local():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except Exception:
        ip = "127.0.0.1"
    finally:
        s.close()
    return ip


GUIA_SP_DC_HTML = """
<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Configurar sp_dc</title>
  <style>
    * { box-sizing: border-box; }
    body {
      margin: 0; min-height: 100vh;
      font-family: system-ui, sans-serif;
      background: #121212; color: #eee;
      display: flex; justify-content: center; padding: 28px 14px;
    }
    .card {
      width: 100%; max-width: 640px;
      background: #1e1e1e; border-radius: 16px; padding: 24px;
      border: 1px solid #333;
    }
    h1 { margin: 0 0 8px; font-size: 1.45rem; }
    .sub { color: #999; margin: 0 0 18px; font-size: 0.92rem; }
    ol { margin: 0 0 16px; padding-left: 1.2rem; line-height: 1.55; }
    li { margin-bottom: 8px; }
    code, .mono {
      font-family: ui-monospace, Consolas, monospace;
      background: #111; padding: 1px 6px; border-radius: 6px; font-size: 0.86em;
    }
    .warn {
      background: #3a2a10; border: 1px solid #8a6a20; color: #f0d48a;
      padding: 12px 14px; border-radius: 10px; margin: 0 0 16px; font-size: 0.88rem;
    }
    label.campo { display:block; margin: 14px 0 6px; color: #bbb; font-size: 0.85rem; }
    textarea {
      width: 100%; min-height: 110px; resize: vertical;
      background: #111; color: #eee; border: 1px solid #444;
      border-radius: 10px; padding: 12px; font-family: ui-monospace, Consolas, monospace;
      font-size: 0.85rem;
    }
    .acciones { display:flex; gap: 8px; flex-wrap: wrap; margin-top: 14px; }
    button {
      flex: 1; min-width: 140px; padding: 12px; border: none; border-radius: 10px;
      font-weight: 700; cursor: pointer; color: #fff;
    }
    button.ok { background: #2ecc71; }
    button.sec { background: #444; }
    button:disabled { opacity: 0.55; cursor: not-allowed; }
    #msg { margin-top: 12px; font-size: 0.9rem; color: #ccc; min-height: 1.2em; }
    a { color: #6db3ff; }
  </style>
</head>
<body>
  <div class="card">
    <h1>Configurar cookie sp_dc</h1>
    <p class="sub">Hace falta para Canvas de Spotify (y mejorar ISRC/búsqueda). Sin ella no se puede usar Canvas ni links de Spotify con esas funciones.</p>

    <div class="warn">
      <b>Privado:</b> sp_dc es tu sesión de Spotify (como una contraseña temporal).
      No la pegues en chats, GitHub ni capturas. Si se filtró, cierra sesión en todos lados en Spotify.
    </div>

    <ol>
      <li>Abre <a href="https://open.spotify.com" target="_blank" rel="noopener">open.spotify.com</a> e inicia sesión.</li>
      <li>Recarga la página (F5).</li>
      <li>F12 → pestaña <b>Application</b> / Aplicación.</li>
      <li>Cookies → <span class="mono">https://open.spotify.com</span></li>
      <li>Busca <span class="mono">sp_dc</span> y copia el <b>Value</b>.</li>
      <li>Si no aparece: cierra sesión, vuelve a entrar, F5. O en Network copia el header Cookie completo.</li>
    </ol>

    <label class="campo" for="spdc">Pega aquí el valor de sp_dc (o el Cookie completo)</label>
    <textarea id="spdc" placeholder="AQAg…  o  sp_dc=AQAg…; sp_t=…"></textarea>

    <div class="acciones">
      <button type="button" class="ok" id="btn-guardar" onclick="guardar()">Guardar y volver</button>
      <button type="button" class="sec" onclick="location.href='/'">Volver sin guardar</button>
    </div>
    <div id="msg"></div>
  </div>
<script>
  async function guardar() {
    const btn = document.getElementById('btn-guardar');
    const msg = document.getElementById('msg');
    const sp_dc = document.getElementById('spdc').value.trim();
    if (!sp_dc) {
      msg.textContent = 'Pega la cookie primero.';
      return;
    }
    btn.disabled = true;
    msg.textContent = 'Guardando…';
    try {
      const r = await fetch('/guia-sp-dc/guardar', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ sp_dc })
      });
      const d = await r.json();
      if (d.error) {
        msg.textContent = d.error;
        btn.disabled = false;
        return;
      }
      msg.textContent = 'Listo. Volviendo…';
      location.href = d.redirect || '/';
    } catch (e) {
      msg.textContent = 'No se pudo guardar.';
      btn.disabled = false;
    }
  }
</script>
</body>
</html>
"""

PAGINA_HTML = """
<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>local-music-toolkit</title>
<style>
  * { box-sizing: border-box; }
  body {
    font-family: 'Segoe UI', Roboto, sans-serif;
    background: #121212;
    color: #f1f1f1;
    display: flex;
    justify-content: center;
    padding: 30px 16px;
    margin: 0;
  }
  .card {
    background: #1e1e1e;
    border-radius: 16px;
    padding: 28px 24px;
    width: 100%;
    max-width: 560px;
    box-shadow: 0 8px 24px rgba(0,0,0,0.4);
  }
  h1 {
    font-size: 1.3rem;
    margin: 0 0 20px;
    text-align: center;
    color: #ff4d4d;
  }
  label.campo {
    display: block;
    font-size: 0.85rem;
    color: #aaa;
    margin-bottom: 6px;
  }
  input[type=text], select {
    width: 100%;
    padding: 12px 14px;
    border-radius: 10px;
    border: 1px solid #333;
    background: #2a2a2a;
    color: white;
    font-size: 1rem;
    margin-bottom: 16px;
  }
  select {
    cursor: pointer;
    appearance: none;
    background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='8' viewBox='0 0 12 8'%3E%3Cpath fill='%23aaa' d='M1 1l5 5 5-5'/%3E%3C/svg%3E");
    background-repeat: no-repeat;
    background-position: right 14px center;
    padding-right: 36px;
  }
  .formatos {
    display: flex;
    gap: 10px;
    margin-bottom: 8px;
  }
  .formatos label {
    flex: 1;
    text-align: center;
    padding: 10px;
    border-radius: 10px;
    background: #2a2a2a;
    border: 2px solid transparent;
    cursor: pointer;
    font-size: 0.95rem;
  }
  .formatos input { display: none; }
  .formatos label.activo {
    border-color: #ff4d4d;
    background: #3a1f1f;
  }
  .hint {
    font-size: 0.75rem;
    color: #777;
    margin: 0 0 16px;
    line-height: 1.35;
  }
  .fila-carpeta {
    display: flex;
    gap: 8px;
    margin-bottom: 16px;
  }
  .fila-carpeta input[type=text] {
    margin-bottom: 0;
    flex: 1;
    min-width: 0;
  }
  button.elegir {
    flex-shrink: 0;
    padding: 0 14px;
    border: 1px solid #444;
    border-radius: 10px;
    background: #2a2a2a;
    color: #f1f1f1;
    font-size: 0.9rem;
    cursor: pointer;
    white-space: nowrap;
  }
  button.elegir:hover { border-color: #ff4d4d; }
  button.elegir:disabled {
    opacity: 0.6;
    cursor: not-allowed;
  }
  button.descargar {
    width: 100%;
    padding: 14px;
    border: none;
    border-radius: 10px;
    background: #ff4d4d;
    color: white;
    font-size: 1rem;
    font-weight: bold;
    cursor: pointer;
  }
  button.descargar:disabled {
    background: #555;
    cursor: not-allowed;
  }
  .barra-fondo {
    width: 100%;
    background: #2a2a2a;
    border-radius: 8px;
    margin-top: 20px;
    overflow: hidden;
    height: 12px;
  }
  .barra-progreso {
    height: 100%;
    width: 0%;
    background: #ff4d4d;
    transition: width 0.3s ease;
  }
  .barra-meta {
    text-align: center;
    margin-top: 8px;
    font-size: 0.85rem;
    color: #ccc;
    min-height: 18px;
    font-variant-numeric: tabular-nums;
  }
  .estado {
    text-align: center;
    margin-top: 10px;
    font-size: 0.9rem;
    color: #aaa;
    min-height: 20px;
  }
  a.link-descarga {
    display: block;
    text-align: center;
    margin-top: 14px;
    background: #2ecc71;
    color: white;
    padding: 12px;
    border-radius: 10px;
    text-decoration: none;
    font-weight: bold;
  }
  #grupo-calidad.oculto, .oculto { display: none; }
  .modos {
    display: flex;
    gap: 10px;
    margin-bottom: 16px;
  }
  .modos button {
    flex: 1;
    padding: 10px;
    border-radius: 10px;
    border: 2px solid transparent;
    background: #2a2a2a;
    color: #f1f1f1;
    font-size: 0.9rem;
    cursor: pointer;
  }
  .modos button.activo {
    border-color: #ff4d4d;
    background: #3a1f1f;
  }
  .opciones {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 8px 14px;
    margin: 12px 0 8px;
  }
  .opciones label {
    display: flex;
    align-items: center;
    gap: 8px;
    font-size: 0.9rem;
    color: #ddd;
    cursor: pointer;
  }
  .opciones input {
    width: auto;
    margin: 0;
    accent-color: #ff4d4d;
  }
  .mant {
    margin-top: 18px;
    padding-top: 14px;
    border-top: 1px solid #333;
  }
  .mant-estado {
    font-size: 0.78rem;
    color: #999;
    margin: 0 0 10px;
    line-height: 1.45;
  }
  .mant-botones {
    display: flex;
    gap: 8px;
    flex-wrap: wrap;
  }
  .mant-botones button {
    flex: 1;
    min-width: 140px;
    padding: 10px 12px;
    border: none;
    border-radius: 10px;
    font-weight: 700;
    cursor: pointer;
    background: #3a3a3a;
    color: #fff;
    font-size: 0.85rem;
  }
  .mant-botones button:disabled {
    opacity: 0.55;
    cursor: not-allowed;
  }
  .mant-botones button.primario { background: #2980b9; }
  .mant-botones button.ok { background: #27ae60; }
  .formatos { flex-wrap: wrap; }
  .preview-box {
    margin-top: 18px;
    border-top: 1px solid #333;
    padding-top: 16px;
  }
  .preview-titulo {
    font-size: 0.95rem;
    margin: 0 0 10px;
    color: #eee;
  }
  .preview-lista {
    display: flex;
    flex-direction: column;
    gap: 10px;
    max-height: 420px;
    overflow-y: auto;
    margin-bottom: 12px;
  }
  .preview-item {
    display: flex;
    gap: 10px;
    align-items: flex-start;
    background: #2a2a2a;
    border-radius: 10px;
    padding: 10px;
    border: 1px solid #333;
  }
  .preview-item.fallo { opacity: 0.85; border-color: #664444; }
  .preview-item.rebuscando { opacity: 0.7; }
  .preview-item img {
    width: 72px;
    height: 54px;
    object-fit: cover;
    border-radius: 6px;
    background: #111;
    flex-shrink: 0;
  }
  .preview-meta { flex: 1; min-width: 0; }
  .preview-meta .yt-title {
    font-size: 0.9rem;
    font-weight: 600;
    margin: 0 0 4px;
    line-height: 1.25;
  }
  .preview-meta .yt-sub {
    font-size: 0.75rem;
    color: #aaa;
    margin: 0;
    line-height: 1.35;
  }
  .preview-item input[type=checkbox] {
    margin-top: 4px;
    accent-color: #ff4d4d;
  }
  .preview-rebusca {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    margin-top: 8px;
    align-items: center;
  }
  .preview-rebusca input[type=text] {
    flex: 1 1 160px;
    min-width: 140px;
    padding: 7px 9px;
    border-radius: 8px;
    border: 1px solid #444;
    background: #1a1a1a;
    color: #eee;
    font-size: 0.78rem;
  }
  .preview-rebusca button {
    padding: 7px 10px;
    border: none;
    border-radius: 8px;
    font-size: 0.75rem;
    font-weight: 700;
    cursor: pointer;
    background: #3a3a3a;
    color: #fff;
  }
  .preview-rebusca button.btn-rebuscar { background: #e67e22; }
  .preview-rebusca button.btn-otra { background: #2980b9; }
  .preview-rebusca button.btn-link { background: #27ae60; }
  .preview-rebusca button:disabled {
    opacity: 0.55;
    cursor: not-allowed;
  }
  .preview-rebusca .prev-yt-url {
    flex: 1 1 100%;
  }
  .preview-acciones {
    display: flex;
    gap: 8px;
  }
  .preview-acciones button {
    flex: 1;
    padding: 12px;
    border: none;
    border-radius: 10px;
    font-weight: bold;
    cursor: pointer;
  }
  .btn-confirmar { background: #2ecc71; color: white; }
  .btn-cancelar { background: #444; color: white; }
  .btn-confirmar:disabled, .btn-cancelar:disabled {
    opacity: 0.6;
    cursor: not-allowed;
  }
</style>
</head>
<body>
  <div class="card">
    <h1>local-music-toolkit</h1>

    <div class="modos">
      <button type="button" id="modo-link" class="activo" onclick="cambiarModo('link')">Link YT/Spotify</button>
      <button type="button" id="modo-buscar" onclick="cambiarModo('buscar')">Buscar canción</button>
    </div>

    <div id="grupo-link">
      <label class="campo" for="url">Link</label>
      <input type="text" id="url" placeholder="YouTube o Spotify (canción / álbum / playlist)">
    </div>

    <div id="grupo-buscar" class="oculto">
      <label class="campo" for="artista">Artista</label>
      <input type="text" id="artista" placeholder="Artista">
      <label class="campo" for="cancion">Canción</label>
      <input type="text" id="cancion" placeholder="Canción">
    </div>

    <label class="campo">Formato</label>
    <div class="formatos">
      <label id="lbl-m4a" class="activo">
        <input type="radio" name="formato" value="m4a" checked> M4A
      </label>
      <label id="lbl-mp4">
        <input type="radio" name="formato" value="mp4"> MP4
      </label>
      <label id="lbl-wav">
        <input type="radio" name="formato" value="wav"> WAV
      </label>
    </div>

    <div id="grupo-calidad">
      <label class="campo" for="calidad">Calidad de video</label>
      <select id="calidad">
        <option value="mejor">Mejor</option>
        <option value="1080">1080p</option>
        <option value="720">720p</option>
        <option value="480">480p</option>
        <option value="360">360p</option>
      </select>
    </div>

    <label class="campo" for="carpeta">Carpeta</label>
    <div class="fila-carpeta">
      <input type="text" id="carpeta" placeholder="Carpeta de descarga" readonly>
      <button type="button" class="elegir" id="btn-carpeta" onclick="elegirCarpeta()">Elegir...</button>
    </div>

    <div class="opciones">
      <label><input type="checkbox" id="opt-audio" checked> Audio</label>
      <label><input type="checkbox" id="opt-letra" checked> Letras</label>
      <label><input type="checkbox" id="opt-portada" checked> Portada</label>
      <label><input type="checkbox" id="opt-canvas" checked> Canvas</label>
    </div>

    <button class="descargar" id="btn-descargar" onclick="buscarVistaPrevia()">Buscar y previsualizar</button>

    <div class="mant">
      <p class="mant-estado" id="mant-estado">Cargando estado…</p>
      <div class="mant-botones">
        <button type="button" class="primario" id="btn-actualizar" onclick="actualizarDeps()">Actualizar yt-dlp</button>
        <button type="button" class="ok" id="btn-ffmpeg" onclick="instalarFfmpeg()">Descargar ffmpeg</button>
      </div>
    </div>

    <div id="zona-preview" class="preview-box oculto"></div>

    <div class="barra-fondo">
      <div class="barra-progreso" id="barra"></div>
    </div>
    <div class="barra-meta" id="barra-meta"></div>
    <div class="estado" id="estado"></div>
    <div id="zona-resultado"></div>
  </div>

<script>
  let modoActual = 'link';
  let intervalo = null;
  let previewActual = null;

  function textoEta(job) {
    const pct = Number(job.porcentaje || 0);
    const parts = [`${pct.toFixed(1)}%`];
    if (job.eta_texto) parts.push(`queda ~${job.eta_texto}`);
    if (job.transcurrido_texto) parts.push(`${job.transcurrido_texto} transcurridos`);
    return parts.join(' · ');
  }

  function pintarBarra(job, forzarPct) {
    const barra = document.getElementById('barra');
    const meta = document.getElementById('barra-meta');
    const pct = forzarPct != null ? forzarPct : (job.porcentaje || 0);
    barra.style.width = Math.max(0, Math.min(100, pct)) + '%';
    if (job.estado === 'listo') {
      meta.textContent = '100% · listo';
    } else if (job.estado === 'error') {
      meta.textContent = '';
    } else if (pct > 0 || job.eta_texto || job.transcurrido_texto) {
      meta.textContent = textoEta({ ...job, porcentaje: pct });
    } else {
      meta.textContent = '';
    }
  }

  document.querySelectorAll('.formatos label').forEach(lbl => {
    lbl.addEventListener('click', () => {
      document.querySelectorAll('.formatos label').forEach(l => l.classList.remove('activo'));
      lbl.classList.add('activo');
      actualizarVisibilidadCalidad();
    });
  });

  function cambiarModo(modo) {
    modoActual = modo;
    document.getElementById('modo-link').classList.toggle('activo', modo === 'link');
    document.getElementById('modo-buscar').classList.toggle('activo', modo === 'buscar');
    document.getElementById('grupo-link').classList.toggle('oculto', modo !== 'link');
    document.getElementById('grupo-buscar').classList.toggle('oculto', modo !== 'buscar');
  }

  function actualizarVisibilidadCalidad() {
    const formato = document.querySelector('input[name=formato]:checked').value;
    document.getElementById('grupo-calidad').classList.toggle('oculto', formato !== 'mp4');
  }
  actualizarVisibilidadCalidad();

  let tieneSpDc = true;

  function leerOpciones() {
    return {
      audio: document.getElementById('opt-audio').checked,
      letra: document.getElementById('opt-letra').checked,
      portada: document.getElementById('opt-portada').checked,
      canvas: document.getElementById('opt-canvas').checked,
    };
  }

  function necesitaGuiaSpDc(payload) {
    if (tieneSpDc) return false;
    if (payload && payload.canvas) return true;
    const u = String((payload && payload.url) || '').toLowerCase();
    return u.includes('spotify');
  }

  function irGuiaSpDc(msg) {
    if (msg) {
      try { sessionStorage.setItem('sp_dc_msg', msg); } catch (e) {}
    }
    location.href = '/guia-sp-dc';
  }

  function pintarMantEstado(s) {
    const el = document.getElementById('mant-estado');
    if (!el || !s) return;
    tieneSpDc = !!s.sp_dc;
    const ff = s.ffmpeg || {};
    const ffTxt = ff.ok
      ? `ffmpeg ${ff.version || 'ok'}${ff.local ? ' (local)' : ''}`
      : 'ffmpeg no encontrado';
    el.innerHTML = `yt-dlp ${esc(s.yt_dlp || '?')} · ${esc(ffTxt)}` +
      (s.sp_dc
        ? ' · sp_dc ok'
        : ' · <a href="/guia-sp-dc" style="color:#f0d48a">falta sp_dc — configurar</a>');
  }

  async function refrescarMant() {
    try {
      const r = await fetch('/mantenimiento/estado');
      const s = await r.json();
      pintarMantEstado(s);
    } catch (e) {}
  }

  async function esperarJobMant(jobId, btn, labelDone) {
    while (true) {
      await new Promise(r => setTimeout(r, 900));
      const r = await fetch('/mantenimiento/job/' + jobId);
      const j = await r.json();
      if (j.error && !j.estado) {
        document.getElementById('estado').textContent = j.error;
        break;
      }
      document.getElementById('estado').textContent =
        (j.mensaje || '…') + (j.porcentaje != null ? ` (${Number(j.porcentaje).toFixed(0)}%)` : '');
      if (j.estado === 'listo' || j.estado === 'error') {
        document.getElementById('estado').textContent = j.mensaje || j.error || j.estado;
        break;
      }
    }
    if (btn) {
      btn.disabled = false;
      btn.textContent = labelDone;
    }
    await refrescarMant();
  }

  async function actualizarDeps() {
    const btn = document.getElementById('btn-actualizar');
    const btnFf = document.getElementById('btn-ffmpeg');
    btn.disabled = true;
    btnFf.disabled = true;
    btn.textContent = 'Actualizando…';
    document.getElementById('estado').textContent = 'Actualizando yt-dlp y deps…';
    try {
      const r = await fetch('/mantenimiento/actualizar', { method: 'POST' });
      const d = await r.json();
      if (d.error) {
        document.getElementById('estado').textContent = d.error;
        btn.disabled = false;
        btnFf.disabled = false;
        btn.textContent = 'Actualizar yt-dlp';
        return;
      }
      await esperarJobMant(d.job_id, btn, 'Actualizar yt-dlp');
    } catch (e) {
      document.getElementById('estado').textContent = 'No se pudo actualizar.';
      btn.disabled = false;
      btn.textContent = 'Actualizar yt-dlp';
    }
    btnFf.disabled = false;
  }

  async function instalarFfmpeg() {
    const btn = document.getElementById('btn-ffmpeg');
    const btnUp = document.getElementById('btn-actualizar');
    btn.disabled = true;
    btnUp.disabled = true;
    btn.textContent = 'Descargando…';
    document.getElementById('estado').textContent = 'Descargando ffmpeg (puede tardar)…';
    try {
      const r = await fetch('/mantenimiento/ffmpeg', { method: 'POST' });
      const d = await r.json();
      if (d.error) {
        document.getElementById('estado').textContent = d.error;
        btn.disabled = false;
        btnUp.disabled = false;
        btn.textContent = 'Descargar ffmpeg';
        return;
      }
      await esperarJobMant(d.job_id, btn, 'Descargar ffmpeg');
    } catch (e) {
      document.getElementById('estado').textContent = 'No se pudo descargar ffmpeg.';
      btn.disabled = false;
      btn.textContent = 'Descargar ffmpeg';
    }
    btnUp.disabled = false;
  }

  fetch('/config')
    .then(r => r.json())
    .then(data => {
      document.getElementById('carpeta').value = data.carpeta_default || '';
      if (data.sistema) pintarMantEstado(data.sistema);
      else refrescarMant();
    })
    .catch(() => { refrescarMant(); });

  async function elegirCarpeta() {
    const input = document.getElementById('carpeta');
    const btn = document.getElementById('btn-carpeta');
    const estado = document.getElementById('estado');
    btn.disabled = true;
    btn.textContent = 'Abriendo...';
    estado.textContent = 'Elige la carpeta en la ventana del PC...';

    try {
      const resp = await fetch('/elegir-carpeta', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ carpeta: input.value })
      });
      const data = await resp.json();

      if (data.error) {
        estado.textContent = data.error;
      } else if (data.cancelado) {
        estado.textContent = '';
      } else if (data.carpeta) {
        input.value = data.carpeta;
        estado.textContent = '';
      }
    } catch (e) {
      estado.textContent = 'No se pudo abrir el selector de carpeta.';
    } finally {
      btn.disabled = false;
      btn.textContent = 'Elegir...';
    }
  }

  function esc(s) {
    return String(s || '').replace(/[&<>"']/g, c => ({
      '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'
    }[c]));
  }

  function construirPayloadBase() {
    const formato = document.querySelector('input[name=formato]:checked').value;
    const calidad = document.getElementById('calidad').value;
    const carpeta = document.getElementById('carpeta').value.trim();
    const opciones = leerOpciones();
    if (!opciones.audio && !opciones.letra && !opciones.portada && !opciones.canvas) {
      return { error: 'Marca al menos Audio, Letras, Portada o Canvas.' };
    }
    const payload = {
      formato,
      calidad,
      carpeta,
      ...opciones,
    };
    if (modoActual === 'buscar') {
      payload.artista = document.getElementById('artista').value.trim();
      payload.cancion = document.getElementById('cancion').value.trim();
      if (!payload.artista && !payload.cancion) {
        return { error: 'Escribe el artista y/o la canción.' };
      }
    } else {
      payload.url = document.getElementById('url').value.trim();
      if (!payload.url) {
        return { error: 'Pega un link primero.' };
      }
    }
    return { payload };
  }

  async function buscarVistaPrevia() {
    const btn = document.getElementById('btn-descargar');
    const estado = document.getElementById('estado');
    const zonaPreview = document.getElementById('zona-preview');
    const zonaResultado = document.getElementById('zona-resultado');
    const barra = document.getElementById('barra');

    const built = construirPayloadBase();
    if (built.error) {
      estado.textContent = built.error;
      return;
    }
    if (necesitaGuiaSpDc(built.payload)) {
      irGuiaSpDc('Configura sp_dc para usar Spotify/Canvas.');
      return;
    }

    btn.disabled = true;
    btn.textContent = 'Buscando...';
    barra.style.width = '0%';
    zonaResultado.innerHTML = '';
    zonaPreview.classList.add('oculto');
    zonaPreview.innerHTML = '';
    previewActual = null;

    const urlVal = (built.payload.url || '').toLowerCase();
    if (modoActual === 'buscar') {
      estado.textContent = 'Buscando en YouTube...';
    } else if (urlVal.includes('spotify') && urlVal.includes('playlist')) {
      estado.textContent = 'Leyendo playlist de Spotify y buscando en YouTube...';
    } else if (urlVal.includes('spotify') && urlVal.includes('album')) {
      estado.textContent = 'Leyendo álbum de Spotify y buscando en YouTube...';
    } else if (urlVal.includes('spotify')) {
      estado.textContent = 'Leyendo Spotify y buscando en YouTube...';
    } else {
      estado.textContent = 'Obteniendo datos de YouTube...';
    }

    try {
      const resp = await fetch('/preview', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(built.payload)
      });
      const data = await resp.json();
      if (data.redirect) {
        irGuiaSpDc(data.error || '');
        return;
      }
      if (data.error) {
        estado.textContent = data.error;
        btn.disabled = false;
        btn.textContent = 'Buscar y previsualizar';
        return;
      }
      mostrarPreview(data);
      estado.textContent = '¿Son estas las canciones? Confirma para descargar.';
    } catch (e) {
      estado.textContent = 'No se pudo obtener la vista previa.';
    } finally {
      btn.disabled = false;
      btn.textContent = 'Buscar y previsualizar';
    }
  }

  function queryDefaultTrack(t) {
    return (t.query || [t.artista_pedido, t.cancion_pedida].filter(Boolean).join(' - ') || t.titulo || '').trim();
  }

  function htmlTrackPreview(t, i) {
    const ok = !!t.ok;
    const checked = ok ? 'checked' : '';
    const disabled = ok ? '' : 'disabled';
    const pedida = [t.artista_pedido, t.cancion_pedida].filter(Boolean).join(' - ');
    const q = queryDefaultTrack(t);
    const thumb = t.miniatura
      ? `<img src="${esc(t.miniatura)}" alt="">`
      : `<img alt="" style="background:#111">`;
    return `
      <div class="preview-item ${ok ? '' : 'fallo'}" data-row="${i}" id="prev-row-${i}">
        <input type="checkbox" class="prev-check" data-index="${i}" ${checked} ${disabled}>
        ${thumb}
        <div class="preview-meta">
          <p class="yt-title">${esc(t.titulo || 'Sin título')}</p>
          <p class="yt-sub">Canal: ${esc(t.canal || '—')} · ${esc(t.duracion_texto || '—')}</p>
          ${pedida ? `<p class="yt-sub">Pedido: ${esc(pedida)}</p>` : ''}
          ${ok ? '' : `<p class="yt-sub">Error: ${esc(t.error || 'No encontrado')}</p>`}
          <div class="preview-rebusca">
            <input type="text" class="prev-query" data-index="${i}" value="${esc(q)}" placeholder="Texto para buscar en YouTube">
            <button type="button" class="btn-otra" onclick="rebuscarPista(${i}, 'otra')">Otra opción</button>
            <button type="button" class="btn-rebuscar" onclick="rebuscarPista(${i}, 'buscar')">Buscar texto</button>
            <input type="text" class="prev-yt-url" data-index="${i}" placeholder="O pega link de YouTube si no coincide…">
            <button type="button" class="btn-link" onclick="rebuscarPista(${i}, 'link')">Usar link</button>
          </div>
        </div>
      </div>`;
  }

  function mostrarPreview(data) {
    previewActual = data;
    const zona = document.getElementById('zona-preview');
    const meta = data.meta || {};
    const tracks = data.tracks || [];
    let encabezado = 'Resultados en YouTube';
    if (meta.tipo === 'playlist' && meta.album) {
      encabezado = `Playlist: ${meta.album} (${tracks.length})`;
    } else if (meta.tipo === 'album' && (meta.artista || meta.album)) {
      encabezado = `Álbum: ${meta.artista || ''} - ${meta.album || ''} (${tracks.length})`;
    } else if (meta.artista || meta.cancion) {
      encabezado = `Buscado: ${[meta.artista, meta.cancion].filter(Boolean).join(' - ')}`;
    }

    let html = `<p class="preview-titulo">${esc(encabezado)}</p>
      <div class="preview-lista">`;
    tracks.forEach((t, i) => {
      html += htmlTrackPreview(t, i);
    });
    html += `</div>
      <div class="preview-acciones">
        <button type="button" class="btn-cancelar" onclick="cancelarPreview()">Cancelar</button>
        <button type="button" class="btn-confirmar" id="btn-confirmar" onclick="confirmarDescarga()">Sí, descargar</button>
      </div>`;
    zona.innerHTML = html;
    zona.classList.remove('oculto');
  }

  function actualizarFilaPreview(index, track) {
    if (!previewActual || !previewActual.tracks) return;
    previewActual.tracks[index] = track;
    const row = document.getElementById('prev-row-' + index);
    if (!row) return;
    const wrap = document.createElement('div');
    wrap.innerHTML = htmlTrackPreview(track, index).trim();
    row.replaceWith(wrap.firstElementChild);
  }

  async function rebuscarPista(index, modo) {
    if (!previewActual || !previewActual.preview_id) {
      document.getElementById('estado').textContent = 'No hay vista previa activa.';
      return;
    }
    const input = document.querySelector(`.prev-query[data-index="${index}"]`);
    const inputUrl = document.querySelector(`.prev-yt-url[data-index="${index}"]`);
    const query = (input && input.value || '').trim();
    const youtubeUrl = (inputUrl && inputUrl.value || '').trim();
    const usarLink = modo === 'link';

    if (usarLink && !youtubeUrl) {
      document.getElementById('estado').textContent = 'Pega un link de YouTube para esa canción.';
      return;
    }
    if (!usarLink && !query) {
      document.getElementById('estado').textContent = 'Escribe un texto para buscar esa canción.';
      return;
    }

    const row = document.getElementById('prev-row-' + index);
    if (row) row.classList.add('rebuscando');
    const bots = row ? row.querySelectorAll('button') : [];
    bots.forEach(b => b.disabled = true);
    const msgBusy = usarLink
      ? `Aplicando link de YouTube (#${index + 1})...`
      : (modo === 'otra'
        ? `Probando otra opción (#${index + 1})...`
        : `Buscando con el texto (#${index + 1})...`);
    document.getElementById('estado').textContent = msgBusy;

    try {
      const body = {
        preview_id: previewActual.preview_id,
        index,
        query,
        otra_opcion: true
      };
      if (usarLink) body.youtube_url = youtubeUrl;

      const resp = await fetch('/preview/rebuscar', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
      });
      const data = await resp.json();
      if (data.error) {
        document.getElementById('estado').textContent = data.error;
        return;
      }
      actualizarFilaPreview(index, data.track);
      document.getElementById('estado').textContent = usarLink
        ? `Link aplicado en #${index + 1}. Revisa y confirma.`
        : `Canción #${index + 1} actualizada. Revisa y confirma.`;
    } catch (e) {
      document.getElementById('estado').textContent = 'No se pudo actualizar esa canción.';
    } finally {
      const row2 = document.getElementById('prev-row-' + index);
      if (row2) {
        row2.classList.remove('rebuscando');
        row2.querySelectorAll('button').forEach(b => b.disabled = false);
      }
    }
  }

  function cancelarPreview() {
    previewActual = null;
    const zona = document.getElementById('zona-preview');
    zona.classList.add('oculto');
    zona.innerHTML = '';
    document.getElementById('estado').textContent = 'Vista previa cancelada.';
  }

  async function confirmarDescarga() {
    if (!previewActual || !previewActual.preview_id) {
      document.getElementById('estado').textContent = 'No hay vista previa activa.';
      return;
    }
    const indices = [...document.querySelectorAll('.prev-check:checked')].map(el => Number(el.dataset.index));
    if (!indices.length) {
      document.getElementById('estado').textContent = 'Selecciona al menos una canción.';
      return;
    }

    const btn = document.getElementById('btn-confirmar');
    const btnMain = document.getElementById('btn-descargar');
    const estado = document.getElementById('estado');
    if (btn) btn.disabled = true;
    btnMain.disabled = true;
    estado.textContent = 'Descargando canciones confirmadas...';

    const opts = leerOpciones();
    if (!opts.audio && !opts.letra && !opts.portada && !opts.canvas) {
      estado.textContent = 'Marca al menos Audio, Letras, Portada o Canvas.';
      return;
    }
    if (necesitaGuiaSpDc(opts)) {
      irGuiaSpDc('Configura sp_dc para usar Spotify/Canvas.');
      return;
    }

    const resp = await fetch('/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        preview_id: previewActual.preview_id,
        indices,
        ...opts,
      })
    });
    const data = await resp.json();
    if (data.redirect) {
      irGuiaSpDc(data.error || '');
      return;
    }
    if (data.error) {
      estado.textContent = data.error;
      if (btn) btn.disabled = false;
      btnMain.disabled = false;
      return;
    }

    document.getElementById('zona-preview').classList.add('oculto');
    if (data.carpeta) {
      // no pisa la carpeta base del input; solo informa
    }
    if (data.tipo === 'playlist') {
      estado.textContent = `Descargando playlist (${data.total} canciones)...`;
    } else if (data.tipo === 'album') {
      estado.textContent = `Descargando álbum (${data.total} canciones)...`;
    } else {
      estado.textContent = 'Descargando...';
    }
    intervalo = setInterval(() => consultarEstado(data.job_id), 1000);
  }

  async function consultarEstado(jobId) {
    const resp = await fetch('/status/' + jobId);
    const job = await resp.json();
    const btn = document.getElementById('btn-descargar');
    const estado = document.getElementById('estado');
    const zonaResultado = document.getElementById('zona-resultado');

    pintarBarra(job);

    const esColeccion = job.tipo === 'album' || job.tipo === 'playlist';
    const hechos = (job.completadas || []).length + (job.errores || []).length;
    const activas = (job.activas || []).filter(Boolean);
    const faseLabel = job.fase_label || '';
    const faseProg = (job.fase_total != null && job.fase_total > 0)
      ? `[${job.fase_hechos || 0}/${job.fase_total}]`
      : `[${hechos}/${job.total}]`;
    const prefijoAlbum = esColeccion
      ? (faseLabel ? `${faseLabel} ${faseProg}` : faseProg)
        + (activas.length ? ` · ${activas.slice(0, 2).join(' · ')} — ` : ' — ')
      : '';
    const etaSuffix = job.eta_texto ? ` · ~${job.eta_texto} restantes` : '';

    if (job.estado === 'en_cola') {
      estado.textContent = 'En cola (esperando hueco de conversión)...';
    } else if (job.estado === 'buscando') {
      estado.textContent = prefijoAlbum + 'Buscando canción en YouTube...';
    } else if (job.estado === 'iniciando') {
      estado.textContent = 'Iniciando descarga...';
    } else if (job.estado === 'descargando') {
      const vel = job.velocidad ? ` (${job.velocidad})` : '';
      estado.textContent = `${prefijoAlbum}Descargando audios...${vel}${etaSuffix}`;
    } else if (job.estado === 'procesando') {
      estado.textContent = prefijoAlbum + 'Procesando archivo final...' + etaSuffix;
    } else if (job.estado === 'letra') {
      estado.textContent = `${prefijoAlbum}Buscando letras...${etaSuffix}`;
    } else if (job.estado === 'extras') {
      estado.textContent = `${prefijoAlbum}Portadas y canvas...${etaSuffix}`;
    } else if (job.estado === 'alineacion') {
      estado.textContent = `${prefijoAlbum}Alineando letras...${etaSuffix}`;
    } else if (job.estado === 'listo') {
      clearInterval(intervalo);
      pintarBarra({ ...job, estado: 'listo', porcentaje: 100 }, 100);
      let msg = '';
      if (esColeccion) {
        const ok = (job.completadas || []).length;
        const fail = (job.errores || []).length;
        const etiqueta = job.tipo === 'playlist' ? 'Playlist' : 'Álbum';
        msg = `¡${etiqueta} lista! ${ok}/${job.total} canciones` + (fail ? ` (${fail} con error)` : '');
        if (job.album) {
          msg = job.tipo === 'playlist'
            ? `"${job.album}" — ` + msg
            : `"${job.artista || ''} - ${job.album}" — ` + msg;
        }
        if (job.transcurrido_texto) msg += ` · ${job.transcurrido_texto}`;
        if (job.carpeta) msg += ` → ${job.carpeta}`;
      } else {
        msg = `¡Listo! "${job.titulo}"` + (job.carpeta ? ` → ${job.carpeta}` : '');
        if (job.archivo_letra) {
          msg += ` | Letra: ${job.archivo_letra}`;
        } else if (job.letra && job.letra.ok === false) {
          msg += ' | Sin letra encontrada';
        }
        if (job.transcurrido_texto) msg += ` · ${job.transcurrido_texto}`;
      }
      estado.textContent = msg;
      btn.disabled = false;
      btn.textContent = 'Buscar y previsualizar';
      if (!esColeccion && job.archivo) {
        let links = `<a class="link-descarga" href="/archivo/${encodeURIComponent(jobId)}/${encodeURIComponent(job.archivo)}">Descargar archivo al celular/PC</a>`;
        if (job.archivo_letra) {
          links += `<a class="link-descarga" href="/archivo/${encodeURIComponent(jobId)}/${encodeURIComponent(job.archivo_letra)}">Descargar letra (.txt)</a>`;
        }
        zonaResultado.innerHTML = links;
      } else if (esColeccion) {
        zonaResultado.innerHTML = `<div class="hint" style="text-align:center;margin-top:12px">Archivos guardados en la carpeta de la colección en esta PC.</div>`;
      }
    } else if (job.estado === 'error') {
      clearInterval(intervalo);
      pintarBarra({ ...job, estado: 'error' });
      estado.textContent = 'Error: ' + job.error;
      btn.disabled = false;
      btn.textContent = 'Buscar y previsualizar';
    }
  }
</script>
</body>
</html>
"""

if __name__ == "__main__":
    ip_local = obtener_ip_local()
    print("=" * 50)
    print("local-music-toolkit — servidor iniciado")
    print(f"En esta PC:        http://localhost:5000")
    print(f"Desde tu celular:  http://{ip_local}:5000")
    print(f"Conversiones a la vez: {MAX_CONCURRENTES}")
    print("(el celular debe estar en la MISMA red WiFi)")
    print("=" * 50)
    app.run(host="0.0.0.0", port=5000, debug=False)
