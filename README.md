# local-music-toolkit

App **local** en Python/Flask para estudiar cómo se resuelve un flujo real:

metadatos → matching de pistas → descarga con yt-dlp → letras / portada / canvas.

**No está pensada para promover abuso ni piratería.** El objetivo es aprender arquitectura de software, APIs públicas/no documentadas, pipelines en paralelo y UX de confirmación antes de bajar.

Usala solo con contenido propio, con licencia libre, o cuando tengas permiso. Respeta derechos de autor y los términos de YouTube / Spotify / Apple.

---

## Qué hace (a grandes rasgos)

1. Entrada: link de YouTube o Spotify, o búsqueda artista/canción.
2. Preview: muestra candidatos de YouTube para confirmar.
3. Matching más preciso con **ISRC** (Spotify → fallback Apple Music).
4. Descarga opcional por casillas: audio, letras, portada, canvas.
5. Letras sync vía LRCLIB (y texto vía Genius si hace falta).
6. Canvas de Spotify; si no hay, motion de Apple Music.

Detalle de uso y mapa del código: **[GUIA.md](GUIA.md)**.

---

## Requisitos

- Python 3.10+
- ffmpeg (en PATH, o con el botón **Descargar ffmpeg** de la UI)
- (Opcional) cookie `sp_dc` de Spotify para Canvas / mejor matching — ver guía en la app (`/guia-sp-dc`) o `sp_dc.ejemplo.txt`

---

## Arranque rápido (Windows)

```bat
iniciar.bat
```

O a mano:

```bat
python -m pip install -r requirements.txt
python server.py
```

Abrí `http://localhost:5000`.

---

## Archivos importantes

| Archivo | Rol |
|---------|-----|
| `server.py` | UI web + API |
| `preview.py` | Vista previa YouTube |
| `ytdlp_config.py` | Resolución de links / ISRC / yt-dlp |
| `batch_download.py` | Pipeline por fases |
| `letras.py` | LRCLIB / Genius |
| `canvas.py` | Spotify (token, canvas, ISRC) |
| `apple_motion.py` | Apple Music motion + ISRC |
| `mantenimiento.py` | Actualizar yt-dlp / bajar ffmpeg |

---

## Privacidad al clonar o publicar

**No subas nunca:**

- `sp_dc.txt` (sesión de Spotify)
- `descargas/`
- `tools/` (binarios locales de ffmpeg)

Ya están en `.gitignore`. Si alguien te pasó un zip con cookie adentro, borrala y regenerá sesión en Spotify.

---

## Aviso legal (corto)

Este repo es material de estudio. Quien lo ejecute es responsable de cumplir la ley y los términos de cada servicio. No ofrecemos soporte para saltarse restricciones de plataformas.
