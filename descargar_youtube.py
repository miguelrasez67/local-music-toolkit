"""
local-music-toolkit — CLI con yt-dlp
------------------------------------
Proyecto educativo. Uso: contenido propio, libre, o con permiso.

Requisitos:
    pip install -r requirements.txt
    ffmpeg en el PATH
"""

import os
import sys

from batch_download import descargar_pista, descargar_tracks_paralelo, workers_recomendados
from preview import armar_tracks_desde_resuelto, previsualizar_tracks
from ytdlp_config import es_coleccion_spotify, limpiar_nombre_carpeta, resolver_entrada


def descargar_album(resuelto: dict, formato: str, carpeta_salida: str = "descargas", con_letra: bool = True):
    tracks = resuelto.get("tracks") or []
    if not tracks:
        print("El álbum no tiene canciones.")
        return

    artista_album = resuelto.get("artista") or "Album"
    nombre_album = resuelto.get("album") or "Album"
    if resuelto.get("fuente") == "spotify_playlist":
        sub = limpiar_nombre_carpeta(f"Playlist - {nombre_album}")
        etiqueta = f"Playlist: {nombre_album}"
    else:
        sub = limpiar_nombre_carpeta(f"{artista_album} - {nombre_album}")
        etiqueta = f"Álbum: {artista_album} - {nombre_album}"
    carpeta = os.path.join(carpeta_salida, sub)
    os.makedirs(carpeta, exist_ok=True)
    n_workers = workers_recomendados(formato, len(tracks))
    print(f"{etiqueta} ({len(tracks)} canciones)")
    print(f"Paralelo: {n_workers} a la vez | Carpeta: {os.path.abspath(carpeta)}")

    def on_inicio(i, track, activas):
        print(f"→ Inicia: {track.get('artista', '')} - {track.get('cancion', '')} | activas: {len(activas)}")

    def on_ok(i, track, item, comp, errs, activas):
        print(f"✓ [{len(comp)}/{len(tracks)}] {item.get('titulo', '')}")

    def on_error(i, track, err, comp, errs, activas):
        print(f"✗ {err.get('artista', '')} - {err.get('cancion', '')}: {err.get('error', '')}")

    es_album = resuelto.get("fuente") == "spotify_album"
    portada_album = ""
    if es_album:
        portada_album = resuelto.get("portada_url") or (
            tracks[0].get("portada_url") if tracks else ""
        )
    resultado = descargar_tracks_paralelo(
        tracks=tracks,
        formato=formato,
        carpeta=carpeta,
        con_letra=con_letra,
        workers=n_workers,
        on_inicio=on_inicio,
        on_ok=on_ok,
        on_error=on_error,
        portada_album_url=portada_album,
        portada_playlist_url=(
            "" if es_album else (resuelto.get("portada_url") or "")
        ),
        es_album=es_album,
        album_artista=resuelto.get("artista") or "",
        album_nombre=resuelto.get("album") or "",
    )
    ok = len(resultado["completadas"])
    print(f"\nÁlbum terminado: {ok}/{len(tracks)} ok → {os.path.abspath(carpeta)}")

def confirmar_y_filtrar(resuelto: dict) -> list[dict] | None:
    tracks_base = armar_tracks_desde_resuelto(resuelto)
    if not tracks_base:
        print("No hay canciones para previsualizar.")
        return None

    print("\nBuscando coincidencias en YouTube (vista previa)...")
    previews = previsualizar_tracks(tracks_base)
    print("")
    for i, t in enumerate(previews, 1):
        if t.get("ok"):
            pedida = " - ".join(p for p in (t.get("artista_pedido"), t.get("cancion_pedida")) if p)
            print(f"{i}. [{t.get('duracion_texto', '—')}] {t.get('titulo')}")
            print(f"   Canal: {t.get('canal') or '—'}")
            if pedida:
                print(f"   Pedido: {pedida}")
        else:
            print(f"{i}. ERROR: {t.get('cancion_pedida') or t.get('titulo')} — {t.get('error')}")
    print("")
    resp = (input("¿Descargar estas canciones? (s/n): ").strip().lower() or "s")
    if resp not in ("s", "si", "sí", "y", "yes"):
        print("Cancelado.")
        return None
    return [
        {
            "artista": t.get("artista_pedido") or "",
            "cancion": t.get("cancion_pedida") or t.get("titulo") or "",
            "origen": t.get("origen"),
            "spotify_track_id": t.get("spotify_track_id") or "",
            "portada_url": t.get("portada_url") or "",
            "portada_compartida": resuelto.get("fuente") == "spotify_album",
            "duracion": t.get("duracion") or 0,
            "duracion_spotify": t.get("duracion_spotify") or resuelto.get("duracion") or 0,
            "indice": t.get("indice"),
        }
        for t in previews
        if t.get("ok") and t.get("origen")
    ]


def descargar(
    url: str,
    formato: str,
    carpeta_salida: str = "descargas",
    artista: str = "",
    cancion: str = "",
    con_letra: bool = True,
    portada_url: str = "",
    spotify_track_id: str = "",
    duracion_objetivo=None,
):
    """formato: 'mp4', 'm4a' o 'wav'."""
    if formato not in ("mp4", "m4a", "wav"):
        print("Formato no válido. Usa 'mp4', 'm4a' o 'wav'.")
        return

    os.makedirs(carpeta_salida, exist_ok=True)
    print(f"Descargando en formato {formato.upper()}...")
    item = descargar_pista(
        origen=url,
        formato=formato,
        carpeta=carpeta_salida,
        artista=artista,
        cancion=cancion,
        con_letra=con_letra,
        carpeta_por_cancion=True,
        portada_url=portada_url,
        spotify_track_id=spotify_track_id,
        duracion_objetivo=duracion_objetivo,
    )
    print("¡Listo! Carpeta:", item.get("carpeta") or os.path.abspath(carpeta_salida))
    print(f"Título: {item.get('titulo')}")
    print(f"Archivo: {item.get('ruta')}")
    if item.get("archivo_lrc"):
        print(f"LRC: {item['archivo_lrc']}")
    if item.get("archivo_txt"):
        print(f"Letra: {item['archivo_txt']}")
    elif item.get("archivo_letra"):
        print(f"Letra: {item['archivo_letra']}")
    elif con_letra:
        print("Sin letra encontrada.")
    if item.get("archivo_portada"):
        print(f"Portada: {item['archivo_portada']}")
    if item.get("archivo_canvas"):
        print(f"Canvas: {item['archivo_canvas']}")
    elif spotify_track_id:
        from canvas import canvas_disponible_config
        if not canvas_disponible_config():
            print("Canvas: sin sp_dc.txt (opcional; ver sp_dc.ejemplo.txt)")


if __name__ == "__main__":
    # Uso desde terminal:
    #   python descargar_youtube.py <url|busqueda> <mp4|wav>
    #   python descargar_youtube.py --artista "Mac Miller" --cancion "Aquarium" wav
    if len(sys.argv) >= 2 and sys.argv[1] in ("--artista", "-a"):
        artista = ""
        cancion = ""
        formato_deseado = "m4a"
        args = sys.argv[1:]
        i = 0
        while i < len(args):
            if args[i] in ("--artista", "-a") and i + 1 < len(args):
                artista = args[i + 1]
                i += 2
            elif args[i] in ("--cancion", "-c") and i + 1 < len(args):
                cancion = args[i + 1]
                i += 2
            elif args[i].lower() in ("mp4", "wav", "m4a"):
                formato_deseado = args[i].lower()
                i += 1
            else:
                i += 1
        try:
            resuelto = resolver_entrada(artista=artista, cancion=cancion)
        except Exception as e:
            print(e)
            sys.exit(1)
        elegidos = confirmar_y_filtrar(resuelto)
        if not elegidos:
            sys.exit(0)
        t0 = elegidos[0]
        descargar(
            t0["origen"],
            formato_deseado,
            artista=t0.get("artista", ""),
            cancion=t0.get("cancion", ""),
            portada_url=t0.get("portada_url", ""),
            spotify_track_id=t0.get("spotify_track_id", ""),
            duracion_objetivo=t0.get("duracion_spotify") or t0.get("duracion") or None,
        )
    elif len(sys.argv) == 3:
        try:
            resuelto = resolver_entrada(url=sys.argv[1], busqueda=sys.argv[1])
        except Exception as e:
            print(e)
            sys.exit(1)
        formato_deseado = sys.argv[2].lower()
        elegidos = confirmar_y_filtrar(resuelto)
        if not elegidos:
            sys.exit(0)
        if len(elegidos) > 1 or es_coleccion_spotify(resuelto.get("fuente") or ""):
            resuelto = {**resuelto, "tracks": elegidos}
            descargar_album(resuelto, formato_deseado)
        else:
            t0 = elegidos[0]
            descargar(
                t0["origen"],
                formato_deseado,
                artista=t0.get("artista", ""),
                cancion=t0.get("cancion", ""),
                portada_url=t0.get("portada_url", ""),
                spotify_track_id=t0.get("spotify_track_id", ""),
                duracion_objetivo=t0.get("duracion_spotify") or t0.get("duracion") or None,
            )
    else:
        # Modo interactivo si no se pasan argumentos
        print("1) Pegar link de YouTube o Spotify (canción/álbum/playlist)")
        print("2) Buscar por artista y canción")
        modo = input("Elige (1/2): ").strip() or "1"
        try:
            if modo == "2":
                artista = input("Artista: ").strip()
                cancion = input("Canción: ").strip()
                resuelto = resolver_entrada(artista=artista, cancion=cancion)
            else:
                texto = input("Pega el link (YouTube/Spotify) o artista - canción: ").strip()
                resuelto = resolver_entrada(url=texto, busqueda=texto)
        except Exception as e:
            print(e)
            sys.exit(1)
        formato_deseado = input("Formato deseado (m4a/mp4/wav) [m4a]: ").strip().lower() or "m4a"
        con_letra = (input("¿Descargar letra si hay? (s/n): ").strip().lower() or "s") != "n"
        elegidos = confirmar_y_filtrar(resuelto)
        if not elegidos:
            sys.exit(0)
        if len(elegidos) > 1 or es_coleccion_spotify(resuelto.get("fuente") or ""):
            resuelto = {**resuelto, "tracks": elegidos}
            descargar_album(resuelto, formato_deseado, con_letra=con_letra)
        else:
            t0 = elegidos[0]
            descargar(
                t0["origen"],
                formato_deseado,
                artista=t0.get("artista", ""),
                cancion=t0.get("cancion", ""),
                con_letra=con_letra,
                portada_url=t0.get("portada_url", ""),
                spotify_track_id=t0.get("spotify_track_id", ""),
                duracion_objetivo=t0.get("duracion_spotify") or t0.get("duracion") or None,
            )
