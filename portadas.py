"""Descarga de portadas de Spotify."""

from __future__ import annotations

import os
import re
import urllib.error

from ytdlp_config import _entity_desde_embed, _http_get, limpiar_nombre_carpeta


def mejor_url_imagen(images) -> str:
    if not images:
        return ""
    if isinstance(images, dict):
        # coverArt.sources style
        sources = images.get("sources") or []
        if sources:
            return mejor_url_imagen(sources)
        return (images.get("url") or "").strip()
    if not isinstance(images, list):
        return ""
    try:
        mejor = max(
            images,
            key=lambda x: (x.get("maxWidth") or x.get("width") or 0),
        )
    except Exception:
        mejor = images[0] if images else {}
    return (mejor.get("url") or "").strip()


def portada_desde_entity(entity: dict) -> str:
    if not entity:
        return ""
    cover = entity.get("coverArt")
    url = mejor_url_imagen(cover)
    if url:
        return url
    imgs = (entity.get("visualIdentity") or {}).get("image") or []
    return mejor_url_imagen(imgs)


def portada_desde_track_id(track_id: str) -> str:
    tid = (track_id or "").strip()
    if not tid:
        return ""
    try:
        entity = _entity_desde_embed("track", tid)
        url = portada_desde_entity(entity)
        if url:
            return url
    except Exception:
        pass
    # Fallback og:image de la página pública
    try:
        html = _http_get(f"https://open.spotify.com/track/{tid}").decode("utf-8", "replace")
        m = re.search(r'property="og:image"\s+content="([^"]+)"', html)
        if m:
            return m.group(1).strip()
    except Exception:
        pass
    return ""


def _extension_desde_url_o_bytes(url: str, data: bytes) -> str:
    low = (url or "").lower()
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        if ext in low.split("?")[0]:
            return ".jpg" if ext == ".jpeg" else ext
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ".jpg"


def descargar_portada(url: str, carpeta: str, nombre_base: str = "portada") -> str | None:
    """Descarga la imagen a carpeta. Devuelve ruta o None."""
    url = (url or "").strip()
    if not url:
        return None
    os.makedirs(carpeta, exist_ok=True)
    try:
        data = _http_get(url, timeout=20)
    except Exception:
        return None
    if not data:
        return None
    ext = _extension_desde_url_o_bytes(url, data)
    base = limpiar_nombre_carpeta(nombre_base) or "portada"
    if base.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
        ruta = os.path.join(carpeta, base)
    else:
        ruta = os.path.join(carpeta, base + ext)
    with open(ruta, "wb") as f:
        f.write(data)
    return ruta


def asegurar_portada_pista(
    carpeta: str,
    portada_url: str = "",
    spotify_track_id: str = "",
    portada_bytes: bytes | None = None,
    portada_ext: str = ".jpg",
    preferir_track: bool = False,
) -> str | None:
    """
    Guarda portada en la carpeta de la pista.
    - Si hay bytes (álbum compartido), los escribe.
    - Si preferir_track o no hay URL, busca arte del track_id (playlists).
    - Si no, descarga desde URL.
    """
    os.makedirs(carpeta, exist_ok=True)
    if portada_bytes and not preferir_track:
        ruta = os.path.join(carpeta, "portada" + (portada_ext or ".jpg"))
        with open(ruta, "wb") as f:
            f.write(portada_bytes)
        return ruta

    url = (portada_url or "").strip()
    tid = (spotify_track_id or "").strip()
    # Playlist / per-track: el cover de la colección NO debe ganar al del track
    if tid and (preferir_track or not url):
        url_track = portada_desde_track_id(tid)
        if url_track:
            url = url_track
    if not url:
        return None
    return descargar_portada(url, carpeta, "portada")
