"""Búsqueda y guardado de letras (LRCLIB primero para LRC; Genius de respaldo)."""

from __future__ import annotations

import html as html_lib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from difflib import SequenceMatcher
from html.parser import HTMLParser

from ytdlp_config import _http_get, consulta_busqueda

_GENIUS_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0.0.0 Safari/537.36"
)
_LRCLIB_UA = "local-music-toolkit/1.0 (lyrics helper)"
# LRC: ±3s (la tolerancia ±1s es para elegir video en YouTube)
_TOLERANCIA_LRC_SEG = 3
_LRC_TAG_RE = re.compile(
    r"\[(\d{1,2}):(\d{2})(?:\.(\d{1,3}))?\]([^\n\[]*)"
)
_OFFSET_MIN_ABS = 0.12  # no tocar si el desfase es ruido
_OFFSET_MAX_ABS = 25.0  # seguridad: no destruir un LRC bueno
# El autoajuste por silencio/onset DESTROZA LRC buenos (intro ≠ 1ª línea).
# Se deja apagado: mejor el timing original de LRCLIB.
_AUTO_ALINEAR_LRC = False
_CLIP_EXTRA_SEG = 40.0  # segundos tras el último ancla a analizar
_CLIP_MIN_SEG = 55.0
_CLIP_MAX_SEG = 100.0
_MATCH_WINDOW_SEG = 14.0  # buscar frase solo cerca del ts LRC
_WHISPER_MODEL = None
_WHISPER_MODEL_NAME = "tiny"
_WHISPER_LOCK = threading.Lock()


def _limpiar_nombre_archivo(nombre: str) -> str:
    nombre = (nombre or "letra").strip() or "letra"
    nombre = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", nombre)
    return nombre[:180].rstrip(" .")


def _parse_artista_cancion_de_titulo(titulo: str) -> tuple[str, str]:
    """Intenta sacar artista/canción de títulos tipo 'Artist - Song'."""
    t = (titulo or "").strip()
    if not t:
        return "", ""
    for sep in (" - ", " – ", " — ", " | "):
        if sep in t:
            a, c = t.split(sep, 1)
            return a.strip(), c.strip()
    return "", t


def _norm(s: str) -> str:
    s = (s or "").lower().strip()
    s = s.replace("&", " and ")
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"\[[^\]]*\]", " ", s)
    s = re.sub(r"[^\w\s]", " ", s, flags=re.UNICODE)
    s = re.sub(r"\s+", " ", s).strip()
    # unifica conectores frecuentes tras quitar puntuación
    s = s.replace(" and ", " and ")
    return s


def _tokens(s: str) -> set[str]:
    stop = {"the", "a", "an", "and", "feat", "ft", "official", "audio", "lyrics", "video"}
    return {t for t in _norm(s).split() if t and t not in stop}


def _parece_lista_o_meta(title: str, url: str = "") -> bool:
    t = _norm(title)
    u = (url or "").lower()
    if re.search(r"\b(\d{2,}|top|best|playlist|songs?|tracks?|summer|winter)\b", t):
        # "250 summer songs", "top 100", etc.
        if re.search(r"\b\d{2,}\b", t) or "songs" in t or "playlist" in t:
            return True
    if u.endswith("-annotated") and "lyrics" not in u:
        return True
    if "traduction" in t or "translation" in t or "traducción" in t:
        return True
    return False


def _artista_coincide(esperado: str, candidato: str) -> bool:
    e = _norm(esperado)
    c = _norm(candidato)
    if not e or not c:
        return False
    if e == c or e in c or c in e:
        return True
    et, ct = _tokens(esperado), _tokens(candidato)
    if not et or not ct:
        return False
    return et.issubset(ct) or ct.issubset(et)


def _titulo_coincide(esperado: str, candidato: str) -> bool:
    e = _norm(esperado)
    c = _norm(candidato)
    if not e or not c:
        return False
    if e == c or e in c or c in e:
        return True
    et, ct = _tokens(esperado), _tokens(candidato)
    if not et or not ct:
        return False
    inter = et & ct
    # exige casi todos los tokens de la canción buscada
    return len(inter) >= max(1, int(round(len(et) * 0.75)))


def _http_genius(url: str, timeout: int = 20) -> bytes:
    """GET con User-Agent de navegador (Genius bloquea UAs cortos)."""
    import ssl
    import urllib.request

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _GENIUS_UA,
            "Accept": "application/json,text/html,*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://genius.com/",
        },
    )
    contexts = [None]
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    contexts.append(ctx)

    last_error = None
    for ssl_ctx in contexts:
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
                return resp.read()
        except urllib.error.URLError as e:
            last_error = e
            if "CERTIFICATE" not in str(e).upper() and "SSL" not in str(e).upper():
                raise
    raise last_error  # type: ignore[misc]


class _GeniusLyricsParser(HTMLParser):
    """Extrae texto de divs data-lyrics-container, ignorando UI de credits."""

    def __init__(self):
        super().__init__()
        self.depth = 0
        self.skip = 0
        self.buf: list[str] = []
        self.chunks: list[str] = []

    def handle_starttag(self, tag, attrs):
        ad = dict(attrs)
        if self.depth:
            if tag == "br":
                if not self.skip:
                    self.buf.append("\n")
            if self.skip or ad.get("data-exclude-from-selection") == "true":
                self.skip += 1
            self.depth += 1
            return
        if ad.get("data-lyrics-container") == "true":
            self.depth = 1
            self.skip = 0
            self.buf = []

    def handle_endtag(self, tag):
        if not self.depth:
            return
        if self.skip:
            self.skip -= 1
            self.depth -= 1
            return
        self.depth -= 1
        if self.depth == 0 and tag == "div":
            text = html_lib.unescape("".join(self.buf))
            text = re.sub(r"[ \t]+\n", "\n", text)
            text = re.sub(r"\n{3,}", "\n\n", text).strip()
            if text:
                self.chunks.append(text)
            self.buf = []

    def handle_data(self, data):
        if self.depth and not self.skip:
            self.buf.append(data)

    def handle_entityref(self, name):
        if self.depth and not self.skip:
            self.buf.append(html_lib.unescape(f"&{name};"))

    def handle_charref(self, name):
        if self.depth and not self.skip:
            self.buf.append(html_lib.unescape(f"&#{name};"))


def _genius_buscar_cancion(artista: str, cancion: str, titulo: str = "") -> dict | None:
    query = consulta_busqueda(artista, cancion, titulo)
    if not query:
        return None

    url = "https://genius.com/api/search?" + urllib.parse.urlencode({"q": query})
    data = json.loads(_http_genius(url).decode("utf-8", "replace"))
    hits = data.get("response", {}).get("hits") or []
    if not hits:
        return None

    cancion_obj = cancion or ""
    if not cancion_obj and titulo:
        # si solo hay título tipo "Artist - Song", ya se parseó arriba en buscar_letra
        cancion_obj = titulo

    candidatos: list[tuple[tuple, dict]] = []
    for hit in hits:
        result = hit.get("result") or {}
        r_title = result.get("title") or ""
        r_url = result.get("url") or ""
        r_artist = (
            (result.get("primary_artist") or {}).get("name")
            or result.get("artist_names")
            or ""
        )

        if _parece_lista_o_meta(r_title, r_url):
            continue

        # Preferir páginas de letra reales
        es_lyrics = r_url.rstrip("/").endswith("-lyrics") or "/lyrics" in r_url.lower()
        if not es_lyrics and result.get("lyrics_state") != "complete":
            continue

        art_ok = _artista_coincide(artista, r_artist) if artista else True
        title_ok = _titulo_coincide(cancion_obj, r_title) if cancion_obj else True

        # Si conocemos artista, no aceptar covers/traducciones de otro artista
        if artista and not art_ok:
            continue
        if cancion_obj and not title_ok:
            continue

        exact_title = 1 if _norm(r_title) == _norm(cancion_obj) else 0
        exact_artist = 1 if artista and _norm(r_artist) == _norm(artista) else 0
        lyrics_bonus = 1 if es_lyrics else 0
        # Penaliza covers aunque el título coincida parcialmente
        cover_penal = 0 if re.search(r"\b(cover|remix|sped up|nightcore)\b", r_title, re.I) else 1

        score = (
            exact_artist + art_ok,
            exact_title + title_ok,
            lyrics_bonus,
            cover_penal,
            hit.get("nb_exact_words") or 0,
        )
        candidatos.append((score, result))

    if not candidatos:
        return None

    candidatos.sort(key=lambda x: x[0], reverse=True)
    best = candidatos[0][1]
    return best if best.get("url") else None


def _genius_extraer_letra(page_url: str) -> str:
    html = _http_genius(page_url).decode("utf-8", "replace")
    parser = _GeniusLyricsParser()
    parser.feed(html)
    texto = "\n".join(parser.chunks).strip()
    texto = re.sub(r"\n{3,}", "\n\n", texto)
    # Genius a veces mete placeholders
    if not texto or texto.lower() in {"instrumental", "[instrumental]"}:
        return ""
    return texto


def _buscar_en_genius(artista: str, cancion: str, titulo: str = "") -> dict | None:
    try:
        song = _genius_buscar_cancion(artista, cancion, titulo)
    except Exception:
        return None
    if not song:
        return None

    try:
        texto = _genius_extraer_letra(song["url"])
    except Exception:
        return None
    if not texto:
        return None

    return {
        "artista": (song.get("primary_artist") or {}).get("name")
        or song.get("artist_names")
        or artista,
        "cancion": song.get("title") or cancion,
        "texto": texto,
        "sincronizada": "",
        "fuente": "genius",
        "url": song.get("url") or "",
    }


def _lrclib_http_get(url: str, timeout: int = 15) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _LRCLIB_UA,
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _duraciones_compatibles(a, b, tolerancia: int = _TOLERANCIA_LRC_SEG) -> bool:
    try:
        da = float(a or 0)
        db = float(b or 0)
    except (TypeError, ValueError):
        return False
    if da <= 0 or db <= 0:
        return False
    return abs(da - db) <= max(1, int(tolerancia))


def _es_remix_titulo(s: str) -> bool:
    return bool(re.search(r"\bremix\b", s or "", re.I))


def _norm_titulo_cmp(s: str) -> str:
    s = (s or "").lower()
    s = s.replace("&", " and ")
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"\[[^\]]*\]", " ", s)
    s = re.sub(r"[^\w\s]", " ", s, flags=re.UNICODE)
    return re.sub(r"\s+", " ", s).strip()


def _titulo_lrc_compatible(pedido: str, encontrado: str) -> bool:
    """
    Evita pegar LRC de otra versión: remix vs original, títulos muy distintos.
    """
    p = (pedido or "").strip()
    e = (encontrado or "").strip()
    if not p or not e:
        return True  # sin dato → no bloquear (duración ya filtra)
    if _es_remix_titulo(p) != _es_remix_titulo(e):
        return False
    np, ne = _norm_titulo_cmp(p), _norm_titulo_cmp(e)
    if not np or not ne:
        return True
    if np == ne or np in ne or ne in np:
        return True
    ratio = SequenceMatcher(None, np, ne).ratio()
    return ratio >= 0.55


def _lrclib_get(
    artista: str,
    cancion: str,
    duracion: int | float | None = None,
) -> dict | None:
    params = {
        "artist_name": artista,
        "track_name": cancion,
    }
    if duracion and float(duracion) > 0:
        params["duration"] = str(int(round(float(duracion))))
    url = f"https://lrclib.net/api/get?{urllib.parse.urlencode(params)}"
    try:
        raw = _lrclib_http_get(url, timeout=15)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    data = json.loads(raw.decode("utf-8"))
    if data.get("instrumental"):
        return None
    return data


def _lrclib_search(
    query: str,
    duracion: int | float | None = None,
) -> dict | None:
    q = (query or "").strip()
    if not q:
        return None
    params = urllib.parse.urlencode({"q": q})
    url = f"https://lrclib.net/api/search?{params}"
    resultados = json.loads(_lrclib_http_get(url, timeout=15).decode("utf-8"))
    if not isinstance(resultados, list) or not resultados:
        return None

    objetivo = float(duracion or 0)
    candidatos = []
    for item in resultados:
        if item.get("instrumental"):
            continue
        if not (item.get("plainLyrics") or item.get("syncedLyrics")):
            continue
        score = 0
        if item.get("syncedLyrics"):
            score += 10
        if objetivo > 0:
            d = float(item.get("duration") or 0)
            if d > 0:
                diff = abs(d - objetivo)
                if diff <= 2:
                    score += 20
                elif diff <= 5:
                    score += 12
                elif diff <= 10:
                    score += 4
                else:
                    score -= 8
        candidatos.append((score, item))

    if not candidatos:
        return None
    candidatos.sort(key=lambda x: x[0], reverse=True)
    return candidatos[0][1]


def _variantes_titulo_letra(cancion: str) -> list[str]:
    """Variantes de título para peinar LRCLIB/Genius (remix, feat, etc.)."""
    c = (cancion or "").strip()
    if not c:
        return []
    out = [c]
    # FE!N → FEIN / Fein
    sin_exc = c.replace("!", "").replace("¡", "")
    if sin_exc != c:
        out.append(sin_exc)
    # Quita (feat. ...) / [feat ...]
    sin_feat = re.sub(
        r"[\(\[]\s*(feat\.?|ft\.?|with)\s+.*?[\)\]]",
        "",
        c,
        flags=re.I,
    ).strip(" -")
    if sin_feat and sin_feat.lower() not in {x.lower() for x in out}:
        out.append(sin_feat)
    # "Mi Error Remix" → "Mi Error (remix)" (NO caer al original: LRC distinto)
    m = re.match(r"^(.*?)[\s\-]+remix\b.*$", c, re.I)
    if m:
        base = m.group(1).strip(" -")
        if base:
            out.append(f"{base} (remix)")
            out.append(f"{base} Remix")
    # Quita " - Remastered" / "Radio Edit"
    limpio = re.sub(
        r"[\(\[]?\s*(remaster(ed)?|radio edit|explicit|clean version)\s*[\)\]]?",
        "",
        c,
        flags=re.I,
    ).strip(" -")
    if limpio and limpio.lower() not in {x.lower() for x in out}:
        out.append(limpio)
    # dedupe case-insensitive
    vistos = set()
    uniq = []
    for x in out:
        k = x.lower()
        if k in vistos:
            continue
        vistos.add(k)
        uniq.append(x)
    return uniq


def _buscar_en_lrclib(
    artista: str,
    cancion: str,
    titulo: str = "",
    duracion: int | float | None = None,
) -> dict | None:
    data = None
    variantes = _variantes_titulo_letra(cancion) or [cancion]
    if artista:
        for var in variantes:
            try:
                data = _lrclib_get(artista, var, duracion=duracion)
            except Exception:
                data = None
            if data:
                break
            if duracion:
                # Sin filtrar por duración (a veces el get es estricto)
                try:
                    data = _lrclib_get(artista, var, duracion=None)
                except Exception:
                    data = None
                if data:
                    break

    if not data:
        for var in variantes:
            query = consulta_busqueda(artista, var, titulo)
            try:
                data = _lrclib_search(query, duracion=duracion)
            except Exception:
                data = None
            if data:
                break
            try:
                data = _lrclib_search(query, duracion=None)
            except Exception:
                data = None
            if data:
                break

    if not data:
        return None

    texto = (data.get("plainLyrics") or "").strip()
    sync = (data.get("syncedLyrics") or "").strip()
    if not texto and sync:
        texto = re.sub(r"\[\d{1,2}:\d{2}(?:\.\d+)?\]\s*", "", sync).strip()

    if not texto and not sync:
        return None

    dur_lrc = data.get("duration")
    track_lrc = (data.get("trackName") or "").strip()
    sync_ok = bool(sync)
    if sync_ok and duracion and float(duracion) > 0:
        # Si el audio descargado no cuadra con la versión del LRC, no usar sync
        if not _duraciones_compatibles(dur_lrc, duracion):
            sync_ok = False
    if sync_ok and not _titulo_lrc_compatible(cancion or titulo, track_lrc):
        # Remix/edit distinto aunque la duración sea parecida
        sync_ok = False

    return {
        "artista": data.get("artistName") or artista,
        "cancion": data.get("trackName") or cancion,
        "texto": texto,
        "sincronizada": sync if sync_ok else "",
        "duracion": dur_lrc or 0,
        "fuente": "lrclib",
        "sync_descartada": bool(sync) and not sync_ok,
    }


def buscar_letra(
    artista: str = "",
    cancion: str = "",
    titulo: str = "",
    duracion: int | float | None = None,
) -> dict | None:
    """
    Busca letra: LRCLIB primero (para LRC), Genius de respaldo para texto.
    Solo conserva sincronizada si la duración es compatible con el audio.
    """
    artista = (artista or "").strip()
    cancion = (cancion or "").strip()
    titulo = (titulo or "").strip()

    if not artista and not cancion and titulo:
        artista, cancion = _parse_artista_cancion_de_titulo(titulo)

    lrclib = _buscar_en_lrclib(artista, cancion, titulo, duracion=duracion)
    if lrclib and (lrclib.get("sincronizada") or "").strip():
        return lrclib

    # Sin sync usable → Genius (texto). Si LRCLIB solo tenía plano, Genius puede ser mejor.
    genius = None
    for var in _variantes_titulo_letra(cancion) or [cancion]:
        genius = _buscar_en_genius(artista, var, titulo)
        if genius and (genius.get("texto") or "").strip():
            break

    if genius and (genius.get("texto") or "").strip():
        if lrclib and (lrclib.get("texto") or "").strip() and not (lrclib.get("sincronizada") or "").strip():
            # Conserva texto Genius (suele venir más limpio) si no hay LRC
            return genius
        return genius

    if lrclib and (lrclib.get("texto") or "").strip():
        return lrclib

    return genius or lrclib


def limpiar_texto_letra(texto: str) -> str:
    """
    Quita encabezados típicos de Genius/LRCLIB que no son letra:
    - título 'Artista - Canción'
    - líneas 'Fuente: genius'
    - [Letra de "CANCIÓN" ft. ...]
    - [Lyrics of "..."]
    """
    if not texto:
        return ""
    lineas = texto.replace("\r\n", "\n").replace("\r", "\n").split("\n")

    def _es_titulo_artista_cancion(s: str) -> bool:
        return bool(
            re.match(r"^[^\[\]]+\s[-–—]\s.+", s)
            and not re.match(r"^\[.+\]$", s)
            and len(s) < 120
        )

    def _es_meta_encabezado(s: str) -> bool:
        if not s:
            return True
        if re.match(r"^(fuente|source)\s*:", s, re.I):
            return True
        if re.match(r"^\[?\s*letra\s+(de|para)\b", s, re.I):
            return True
        if re.match(r"^\[?\s*lyrics?\s+(of|for|to)\b", s, re.I):
            return True
        if re.match(r'^\[Letra de ".+"[^\]]*\]$', s, re.I):
            return True
        if re.match(r'^\[Lyrics? .+\]$', s, re.I):
            return True
        return False

    while lineas:
        s = lineas[0].strip()
        if _es_meta_encabezado(s):
            lineas.pop(0)
            continue
        if _es_titulo_artista_cancion(s):
            siguiente = next((x.strip() for x in lineas[1:] if x.strip()), "")
            # Solo quita el título si lo que sigue sigue pareciendo encabezado/sección
            if not siguiente or _es_meta_encabezado(siguiente) or siguiente.startswith("["):
                lineas.pop(0)
                continue
        break

    return "\n".join(lineas).strip()


def _lrc_ts_a_segundos(m: re.Match) -> float:
    mins = int(m.group(1))
    segs = int(m.group(2))
    frac = m.group(3) or "0"
    # .5 -> 0.5; .50 -> 0.50; .500 -> 0.500
    frac_val = int(frac) / (10 ** len(frac))
    return mins * 60 + segs + frac_val


def _segundos_a_lrc_ts(seg: float) -> str:
    if seg < 0:
        seg = 0.0
    total_cs = int(round(seg * 100))
    mins, cs = divmod(total_cs, 6000)
    secs, cs = divmod(cs, 100)
    return f"{mins:02d}:{secs:02d}.{cs:02d}"


def _norm_palabra_lyric(s: str) -> str:
    s = (s or "").lower().strip()
    s = s.replace("’", "'").replace("`", "'")
    # K.I.D.S / M.A.A.D → kids / maad (evita tokens de 1 letra)
    s = re.sub(
        r"\b(?:[a-z0-9]\.){2,}[a-z0-9]\.?\b",
        lambda m: m.group(0).replace(".", ""),
        s,
    )
    s = re.sub(r"[^\w\s']", " ", s, flags=re.UNICODE)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _tokens_lyric(s: str) -> list[str]:
    return [t for t in _norm_palabra_lyric(s).split() if t]


def _linea_ancla_fuerte(lineas: list[tuple[float, str]]) -> tuple[float, str, list[str]] | None:
    """
    Elige una línea temprana con palabras 'fuertes' para anclar el offset.
    Evita intros tipo 'K.I.D.S' / 'Yeah' que Whisper suele oír mal.
    """
    candidatas: list[tuple[float, str, list[str]]] = []
    for ts, texto in lineas:
        t = (texto or "").strip()
        if not t or re.fullmatch(r"\[.+\]", t):
            continue
        if t in {"♪", "♫", "...", "…", "-", "—"}:
            continue
        toks = _tokens_lyric(t)
        if not toks:
            continue
        candidatas.append((ts, t, toks))

    if not candidatas:
        return None

    def _fuerza(toks: list[str]) -> tuple:
        largas = [x for x in toks if len(x) >= 3]
        return (len(largas), len(toks), sum(len(x) for x in toks))

    # Entre las primeras ~8 líneas, prefiere la más fuerte
    ventana = candidatas[:8]
    ventana.sort(key=lambda x: _fuerza(x[2]), reverse=True)
    best = ventana[0]
    # Si la mejor sigue siendo débil (1 letra suelta), usa la primera con texto
    if _fuerza(best[2])[0] == 0:
        return candidatas[0]
    return best


def _parse_lineas_lrc(sync: str) -> list[tuple[float, str]]:
    out: list[tuple[float, str]] = []
    for raw in (sync or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.strip()
        if not line:
            continue
        # Una línea puede traer varios tags [mm:ss.xx]texto
        matches = list(_LRC_TAG_RE.finditer(line))
        if not matches:
            continue
        for i, m in enumerate(matches):
            texto = (m.group(4) or "").strip()
            if not texto and i + 1 < len(matches):
                continue
            if not texto and i == len(matches) - 1:
                # tag solo al final de la línea con texto previo ya capturado
                resto = line[m.end() :].strip()
                texto = resto
            out.append((_lrc_ts_a_segundos(m), texto))
    return out


def _desplazar_lrc(sync: str, offset: float) -> str:
    """Suma offset (segundos) a todos los timestamps del LRC."""

    def _repl(m: re.Match) -> str:
        nuevo = _lrc_ts_a_segundos(m) + offset
        return f"[{_segundos_a_lrc_ts(nuevo)}]{m.group(4)}"

    return _LRC_TAG_RE.sub(_repl, sync or "")


def _ffmpeg_bin() -> str | None:
    return shutil.which("ffmpeg")


def _extraer_clip_wav(
    ruta_audio: str,
    destino_wav: str,
    hasta_seg: float,
) -> bool:
    ffmpeg = _ffmpeg_bin()
    if not ffmpeg or not ruta_audio or not os.path.isfile(ruta_audio):
        return False
    hasta = max(5.0, float(hasta_seg))
    cmd = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        ruta_audio,
        "-t",
        f"{hasta:.2f}",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-vn",
        destino_wav,
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return False
    return os.path.isfile(destino_wav) and os.path.getsize(destino_wav) > 1024


def _get_whisper_model():
    global _WHISPER_MODEL
    if _WHISPER_MODEL is not None:
        return _WHISPER_MODEL
    with _WHISPER_LOCK:
        if _WHISPER_MODEL is not None:
            return _WHISPER_MODEL
        try:
            from faster_whisper import WhisperModel
        except ImportError:
            return None
        # CPU int8: liviano y suficiente para localizar la 1ª palabra
        _WHISPER_MODEL = WhisperModel(
            _WHISPER_MODEL_NAME, device="cpu", compute_type="int8"
        )
        return _WHISPER_MODEL


def _sim_palabra(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    # "runnin" vs "running", "kids" vs "k.i.d.s"
    a2 = a.replace("'", "")
    b2 = b.replace("'", "")
    if a2 == b2 or a2.startswith(b2) or b2.startswith(a2):
        return 0.92
    return SequenceMatcher(None, a2, b2).ratio()


def _buscar_inicio_frase(
    palabras_audio: list[tuple[str, float]],
    frase: list[str],
    ts_esperado: float | None = None,
    ventana_seg: float = _MATCH_WINDOW_SEG,
) -> float | None:
    """
    Busca la mejor aparición (fuzzy) de la frase objetivo cerca del timestamp LRC.
    Devuelve el start time de la primera palabra coincidente.
    """
    if not palabras_audio or not frase:
        return None
    n = len(frase)
    esperado = float(ts_esperado) if ts_esperado is not None else None
    mejor = None  # (rank, start)
    for i in range(len(palabras_audio)):
        ventana = palabras_audio[i : i + n]
        if len(ventana) < n:
            break
        start = ventana[0][1]
        if esperado is not None and abs(start - esperado) > ventana_seg:
            continue
        scores = [_sim_palabra(ventana[j][0], frase[j]) for j in range(n)]
        score = sum(scores) / n
        # primera palabra un poco más estricta
        if scores[0] < 0.72 or score < 0.78:
            continue
        if esperado is None:
            dist_pen = start * 0.01
        else:
            dist_pen = abs(start - esperado) * 0.04
        rank = score * 10.0 - dist_pen + n * 0.15
        if mejor is None or rank > mejor[0]:
            mejor = (rank, start)
    return None if mejor is None else mejor[1]


def _es_ancla_util(texto: str, toks: list[str]) -> bool:
    t = (texto or "").strip()
    if not t or re.fullmatch(r"\[.+\]", t):
        return False
    if t in {"♪", "♫", "♬", "...", "…", "-", "—"}:
        return False
    # "Q-Tip:" / "Phife:" etc.
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .'\-]{0,30}:", t):
        return False
    largas = [x for x in toks if len(x) >= 3]
    if len(largas) >= 2:
        return True
    return bool(toks) and len(toks[0]) >= 4


def _mediana(vals: list[float]) -> float:
    xs = sorted(vals)
    n = len(xs)
    if n == 0:
        return 0.0
    mid = n // 2
    if n % 2:
        return xs[mid]
    return (xs[mid - 1] + xs[mid]) / 2.0


def _cargar_wav_mono_f32(ruta_wav: str):
    """Carga WAV 16-bit mono sin PyAV (evita bugs de av.open en algunos Python)."""
    import wave

    import numpy as np

    with wave.open(ruta_wav, "rb") as wf:
        if wf.getnchannels() != 1 or wf.getsampwidth() != 2:
            return None
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    return audio, sr


def _transcribir_inicio(
    ruta_wav: str,
    prompt: str,
) -> list[tuple[str, float]]:
    model = _get_whisper_model()
    if model is None:
        return []
    cargado = _cargar_wav_mono_f32(ruta_wav)
    if not cargado:
        return []
    audio, _sr = cargado
    segs, _info = model.transcribe(
        audio,
        language=None,
        task="transcribe",
        word_timestamps=True,
        # VAD en canciones suele comerse intros habladas/rapeadas
        vad_filter=False,
        condition_on_previous_text=False,
        initial_prompt=(prompt or "")[:220] or None,
        beam_size=1,
        best_of=1,
    )
    out: list[tuple[str, float]] = []
    for seg in segs:
        words = getattr(seg, "words", None) or []
        for w in words:
            tok = _norm_palabra_lyric(getattr(w, "word", "") or "")
            if not tok:
                continue
            # word puede ser " hey," → ya normalizado a tokens
            for pieza in tok.split():
                start = float(getattr(w, "start", 0.0) or 0.0)
                out.append((pieza, start))
    return out


def _primer_sonido_seg(ruta_audio: str, hasta_seg: float = 40.0) -> float | None:
    """
    Detecta el fin del silencio inicial con ffmpeg (rápido).
    Devuelve segundos desde el inicio, o 0 si ya hay audio, o None si falla.
    """
    ffmpeg = _ffmpeg_bin()
    if not ffmpeg or not ruta_audio or not os.path.isfile(ruta_audio):
        return None
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostats",
        "-i",
        ruta_audio,
        "-t",
        f"{max(5.0, float(hasta_seg)):.2f}",
        "-af",
        "silencedetect=noise=-38dB:d=0.25",
        "-f",
        "null",
        "-",
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=60, encoding="utf-8", errors="replace"
        )
    except (OSError, subprocess.SubprocessError):
        return None
    log = (proc.stderr or "") + "\n" + (proc.stdout or "")
    # Si empieza en silencio: silence_end es el inicio real
    ends = [float(x) for x in re.findall(r"silence_end:\s*([0-9.]+)", log)]
    if ends:
        return max(0.0, ends[0])
    # Sin silencios detectados → el audio arranca de inmediato
    if "silence_start" not in log:
        return 0.0
    return 0.0


def alinear_lrc_por_silencio_inicial(
    ruta_audio: str,
    sync_lrc: str,
) -> dict:
    """
    DEPRECADO / INSEGURO: asumir que 'primer sonido' == 'primera línea LRC'
    rompe casi todo (beats, tags, intros). No desplaza el LRC.
    """
    sync = (sync_lrc or "").strip()
    return {
        "ok": True,
        "sincronizada": sync,
        "offset": 0.0,
        "ajustado": False,
        "mensaje": "Autoajuste por silencio desactivado (deforma LRC de LRCLIB).",
    }


def alinear_lrc_por_primera_palabra(
    ruta_audio: str,
    sync_lrc: str,
) -> dict:
    """
    Detecta cuándo empieza la primera frase/palabra cantada en el audio
    y desplaza TODO el LRC por ese offset (corrige delay global).

    Returns dict: ok, sincronizada, offset, palabra, ts_lrc, ts_audio, mensaje
    """
    sync = (sync_lrc or "").strip()
    if not sync or not ruta_audio or not os.path.isfile(ruta_audio):
        return {"ok": False, "sincronizada": sync, "mensaje": "Sin LRC o audio."}

    if _get_whisper_model() is None:
        return {
            "ok": False,
            "sincronizada": sync,
            "mensaje": "Falta faster-whisper (pip install faster-whisper).",
        }

    lineas = _parse_lineas_lrc(sync)
    # Candidatas ÚNICAS (evita 8 repeticiones del mismo sample/coro)
    anclas: list[tuple[float, str, list[str]]] = []
    vistos: set[str] = set()
    for ts, texto in lineas:
        t = (texto or "").strip()
        toks = _tokens_lyric(t)
        if not _es_ancla_util(t, toks):
            continue
        clave = " ".join(toks[:6])
        if clave in vistos:
            continue
        vistos.add(clave)
        anclas.append((ts, t, toks))
        if len(anclas) >= 12:
            break

    if not anclas:
        debil = _linea_ancla_fuerte(lineas)
        if debil:
            anclas = [debil]

    if not anclas:
        return {"ok": False, "sincronizada": sync, "mensaje": "LRC sin líneas cantadas."}

    ts_ref = anclas[0][0]
    clip_hasta = min(
        _CLIP_MAX_SEG,
        max(_CLIP_MIN_SEG, max(a[0] for a in anclas) + _CLIP_EXTRA_SEG),
    )

    with tempfile.TemporaryDirectory(prefix="lrc_align_") as tmp:
        wav = os.path.join(tmp, "clip.wav")
        if not _extraer_clip_wav(ruta_audio, wav, clip_hasta):
            return {
                "ok": False,
                "sincronizada": sync,
                "mensaje": "No se pudo extraer clip de audio (ffmpeg).",
            }
        prompt = " ".join(t for _, t in lineas[:12] if t)
        palabras = _transcribir_inicio(wav, prompt=prompt)

    if not palabras:
        return {
            "ok": False,
            "sincronizada": sync,
            "mensaje": "Whisper no detectó palabras al inicio.",
        }

    # Varias anclas → mediana del offset (más estable que un solo match)
    matches: list[tuple[float, list[str], float, float]] = []
    for ts_lrc, _texto, tokens in anclas:
        variantes: list[list[str]] = []
        if len(tokens) >= 4:
            variantes.append(tokens[:4])
        if len(tokens) >= 3:
            variantes.append(tokens[:3])
        if len(tokens) >= 2 and sum(1 for x in tokens[:2] if len(x) >= 3) >= 1:
            variantes.append(tokens[:2])
        if len(tokens) >= 1 and len(tokens[0]) >= 5:
            variantes.append(tokens[:1])

        mejor_linea = None  # (n_palabras, offset, frase, ts_audio)
        for frase in variantes:
            ts_audio = _buscar_inicio_frase(palabras, frase, ts_esperado=ts_lrc)
            if ts_audio is None:
                continue
            offset = float(ts_audio) - float(ts_lrc)
            if abs(offset) > _OFFSET_MAX_ABS:
                continue
            cand = (len(frase), offset, frase, float(ts_audio))
            if mejor_linea is None or cand[0] > mejor_linea[0]:
                mejor_linea = cand
        if mejor_linea is not None:
            _n, offset, frase, ts_audio = mejor_linea
            matches.append((offset, frase, ts_lrc, ts_audio))

    if not matches:
        return {
            "ok": False,
            "sincronizada": sync,
            "mensaje": "No se pudo localizar la primera frase en el audio.",
            "palabra": " ".join(anclas[0][2][:3]),
            "ts_lrc": ts_ref,
        }

    offset = _mediana([m[0] for m in matches])
    # Ancla representativa: la más cercana a la mediana
    frase, ts_lrc, ts_audio = min(
        ((m[1], m[2], m[3]) for m in matches),
        key=lambda x: abs((x[2] - x[1]) - offset),
    )

    if abs(offset) < _OFFSET_MIN_ABS:
        return {
            "ok": True,
            "sincronizada": sync,
            "offset": 0.0,
            "ajustado": False,
            "palabra": " ".join(frase),
            "ts_lrc": ts_lrc,
            "ts_audio": ts_audio,
            "matches": len(matches),
            "mensaje": f"Ya estaba alineado ({len(matches)} anclas).",
        }

    nuevo = _desplazar_lrc(sync, offset)
    return {
        "ok": True,
        "sincronizada": nuevo,
        "offset": offset,
        "ajustado": True,
        "palabra": " ".join(frase),
        "ts_lrc": ts_lrc,
        "ts_audio": ts_audio,
        "matches": len(matches),
        "mensaje": (
            f"LRC desplazado {offset:+.2f}s "
            f"({len(matches)} anclas, mediana) en '{' '.join(frase)}'."
        ),
    }


def guardar_letra(
    carpeta: str,
    nombre_base: str,
    letra: dict,
    preferir_lrc: bool = True,
) -> dict:
    """
    Guarda letra limpia. Si hay LRC válido, escribe .lrc y también .txt.
    Devuelve dict con rutas/archivos.
    """
    if not letra:
        return {}

    os.makedirs(carpeta, exist_ok=True)
    base = _limpiar_nombre_archivo(nombre_base)

    sync = limpiar_texto_letra((letra.get("sincronizada") or "").strip())
    texto = limpiar_texto_letra((letra.get("texto") or "").strip())
    if not texto and sync:
        texto = re.sub(r"\[\d{1,2}:\d{2}(?:\.\d+)?\]\s*", "", sync).strip()

    out: dict = {}
    if preferir_lrc and sync:
        ruta_lrc = os.path.join(carpeta, f"{base}.lrc")
        with open(ruta_lrc, "w", encoding="utf-8") as f:
            f.write(sync.rstrip() + "\n")
        out["ruta_lrc"] = ruta_lrc
        out["archivo_lrc"] = os.path.basename(ruta_lrc)

    if texto:
        ruta_txt = os.path.join(carpeta, f"{base}.txt")
        with open(ruta_txt, "w", encoding="utf-8") as f:
            f.write(texto.rstrip() + "\n")
        out["ruta_txt"] = ruta_txt
        out["archivo_txt"] = os.path.basename(ruta_txt)

    # Compat: ruta/archivo principal (prioriza LRC)
    if out.get("ruta_lrc"):
        out["ruta"] = out["ruta_lrc"]
        out["archivo"] = out["archivo_lrc"]
    elif out.get("ruta_txt"):
        out["ruta"] = out["ruta_txt"]
        out["archivo"] = out["archivo_txt"]

    return out


def _escribir_align_txt(carpeta: str, nombre_base: str, alineacion: dict) -> str | None:
    if not alineacion:
        return None
    try:
        if (nombre_base or "").strip().lower() == "letra":
            ruta_align = os.path.join(carpeta, "letra_align.txt")
        else:
            ruta_align = os.path.join(
                carpeta, f"{_limpiar_nombre_archivo(nombre_base)}_align.txt"
            )
        lineas_align = [
            alineacion.get("mensaje") or "",
            f"ok={bool(alineacion.get('ok'))}",
            f"ajustado={bool(alineacion.get('ajustado'))}",
            f"offset={alineacion.get('offset')}",
            f"palabra={alineacion.get('palabra')}",
            f"ts_lrc={alineacion.get('ts_lrc')}",
            f"ts_audio={alineacion.get('ts_audio')}",
            f"matches={alineacion.get('matches')}",
        ]
        with open(ruta_align, "w", encoding="utf-8") as f:
            f.write("\n".join(lineas_align).rstrip() + "\n")
        return ruta_align
    except OSError:
        return None


def alinear_letra_en_carpeta(
    carpeta: str,
    ruta_audio: str,
    nombre_base: str = "letra",
    modo: str = "ninguno",
) -> dict:
    """
    Por defecto NO toca el LRC (LRCLIB ya viene sincronizado).
    modo='whisper' solo si se pide explícito (lento y poco fiable en música).
    modo='silencio' está desactivado (no desplaza).
    """
    base = _limpiar_nombre_archivo(nombre_base)
    ruta_lrc = os.path.join(carpeta, f"{base}.lrc")
    if not os.path.isfile(ruta_lrc):
        return {"ok": False, "mensaje": "No hay LRC para alinear."}
    if not ruta_audio or not os.path.isfile(ruta_audio):
        return {"ok": False, "mensaje": "No hay audio para alinear."}

    try:
        with open(ruta_lrc, encoding="utf-8") as f:
            sync = f.read()
    except OSError as e:
        return {"ok": False, "mensaje": f"No se pudo leer LRC: {e}"}

    modo_l = (modo or "ninguno").lower().strip()
    if modo_l in {"", "ninguno", "none", "off", "silencio", "silence", "onset"}:
        alineacion = {
            "ok": True,
            "sincronizada": sync,
            "offset": 0.0,
            "ajustado": False,
            "mensaje": "LRC intacto (sin autoajuste).",
        }
    elif modo_l == "whisper":
        try:
            alineacion = alinear_lrc_por_primera_palabra(ruta_audio, sync)
        except Exception as e:
            alineacion = {"ok": False, "mensaje": f"Error alineando LRC: {e}"}
    else:
        alineacion = {
            "ok": False,
            "sincronizada": sync,
            "mensaje": f"Modo de alineación desconocido: {modo}",
        }

    if alineacion.get("ok") and alineacion.get("ajustado") and alineacion.get("sincronizada"):
        try:
            with open(ruta_lrc, "w", encoding="utf-8") as f:
                f.write(alineacion["sincronizada"].rstrip() + "\n")
        except OSError as e:
            return {
                "ok": False,
                "mensaje": f"Alineado pero no se pudo guardar: {e}",
                **{k: alineacion.get(k) for k in ("offset", "palabra", "ts_lrc", "ts_audio")},
            }

    # No escribe letra_align.txt si no hubo ajuste real
    ruta_align = None
    if alineacion.get("ajustado") or not alineacion.get("ok"):
        ruta_align = _escribir_align_txt(carpeta, nombre_base, alineacion)
    return {
        "ok": bool(alineacion.get("ok")),
        "ajustado": bool(alineacion.get("ajustado")),
        "offset": alineacion.get("offset"),
        "palabra": alineacion.get("palabra"),
        "ts_lrc": alineacion.get("ts_lrc"),
        "ts_audio": alineacion.get("ts_audio"),
        "matches": alineacion.get("matches"),
        "mensaje": alineacion.get("mensaje"),
        "ruta_lrc": ruta_lrc if os.path.isfile(ruta_lrc) else None,
        "ruta_align": ruta_align,
        "archivo_align": os.path.basename(ruta_align) if ruta_align else None,
    }


def descargar_letra_si_existe(
    carpeta: str,
    nombre_base: str,
    artista: str = "",
    cancion: str = "",
    titulo: str = "",
    duracion: int | float | None = None,
    ruta_audio: str | None = None,
    alinear_lrc: bool = False,
) -> dict:
    """
    Busca y guarda letra (+ LRC si la duración del audio cuadra).
    Por defecto NO autoajusta timestamps: el LRC de LRCLIB se deja intacto.
    """
    letra = buscar_letra(
        artista=artista,
        cancion=cancion,
        titulo=titulo,
        duracion=duracion,
    )
    if not letra:
        return {"ok": False, "mensaje": "No se encontró letra para esta canción."}

    alineacion: dict = {}
    # Autoajuste desactivado: silencio/onset y Whisper empeoran más de lo que ayudan.
    if alinear_lrc and _AUTO_ALINEAR_LRC and ruta_audio and (letra.get("sincronizada") or "").strip():
        try:
            alineacion = alinear_lrc_por_primera_palabra(
                ruta_audio, letra["sincronizada"]
            )
        except Exception as e:
            alineacion = {
                "ok": False,
                "sincronizada": letra["sincronizada"],
                "mensaje": f"Error alineando LRC: {e}",
            }
        if alineacion.get("ok") and alineacion.get("ajustado"):
            letra["sincronizada"] = alineacion["sincronizada"]
            letra["offset_lrc"] = alineacion.get("offset", 0.0)
        elif alineacion.get("ok"):
            letra["offset_lrc"] = 0.0

    guardado = guardar_letra(carpeta, nombre_base, letra, preferir_lrc=True)
    if not guardado.get("ruta"):
        return {"ok": False, "mensaje": "Se encontró letra pero no se pudo guardar."}

    if alineacion and alineacion.get("ajustado"):
        ruta_align = _escribir_align_txt(carpeta, nombre_base, alineacion)
        if ruta_align:
            guardado["ruta_align"] = ruta_align
            guardado["archivo_align"] = os.path.basename(ruta_align)

    return {
        "ok": True,
        "archivo": guardado.get("archivo"),
        "ruta": guardado.get("ruta"),
        "archivo_lrc": guardado.get("archivo_lrc"),
        "archivo_txt": guardado.get("archivo_txt"),
        "ruta_lrc": guardado.get("ruta_lrc"),
        "ruta_txt": guardado.get("ruta_txt"),
        "archivo_align": guardado.get("archivo_align"),
        "artista": letra.get("artista", ""),
        "cancion": letra.get("cancion", ""),
        "fuente": letra.get("fuente", ""),
        "tiene_lrc": bool(guardado.get("archivo_lrc")),
        "sync_descartada": bool(letra.get("sync_descartada")),
        "offset_lrc": letra.get("offset_lrc"),
        "alineacion": {
            "ok": bool(alineacion.get("ok")),
            "ajustado": bool(alineacion.get("ajustado")),
            "offset": alineacion.get("offset"),
            "palabra": alineacion.get("palabra"),
            "ts_lrc": alineacion.get("ts_lrc"),
            "ts_audio": alineacion.get("ts_audio"),
            "matches": alineacion.get("matches"),
            "mensaje": alineacion.get("mensaje"),
        }
        if alineacion
        else None,
    }
