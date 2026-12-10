# Guía — local-music-toolkit

Toolkit **local** y educativo: pegas un link (YouTube o Spotify), confirmas qué video es cada canción, y baja audio + letra + portada + canvas (lo que marques).

No uses esto para saltarte derechos de autor ni los términos de las plataformas. Solo contenido propio, libre, o con permiso.

---

## 1. Arrancar

1. Tener **Python** instalado.
2. **ffmpeg**: en el PATH, o con el botón **Descargar ffmpeg** de la UI.
3. Cookie Spotify (`sp_dc`): si marcas **Canvas** o pegas un link de Spotify sin tenerla, la app te manda a `/guia-sp-dc` (o crea `sp_dc.txt` a mano — ver `sp_dc.ejemplo.txt`).
4. Doble clic en `iniciar.bat` **o**:

```bat
python -m pip install -r requirements.txt
python server.py
```

5. Abrí `http://localhost:5000`.

### Botones de mantenimiento (abajo en la UI)
- **Actualizar yt-dlp** — `pip install -U -r requirements.txt` + refresca secretos TOTP de Spotify.
- **Descargar ffmpeg** — baja un build Windows a `tools/ffmpeg/`.

---

## 2. Cómo usarlo (UI)

### Modos
- **Link YT/Spotify**: YouTube, o Spotify (canción, álbum o playlist pública).
- **Buscar canción**: artista + canción.

### Casillas
- **Audio** — archivo de YouTube (M4A / WAV / MP4)
- **Letras** — `.txt` y `.lrc` si hay sync (LRCLIB)
- **Portada** — carátula
- **Canvas** — loop de Spotify; si no hay, motion de Apple Music

Al menos una casilla marcada.

### Flujo
1. Carpeta, formato y casillas.
2. **Buscar y previsualizar**.
3. Revisar pistas (desmarcar las que no quieras).
4. Si no coincide: **Otra opción**, **Buscar texto**, o link de YT + **Usar link**.
5. **Sí, descargar**.

### Tips
- **M4A** = rápido y buena calidad.
- **WAV** = sin pérdida, más pesado.
- **MP4** = video (aparece selector de calidad).
- Canvas necesita `sp_dc`. Sin cookie, la UI te guía a configurarla.

---

## 3. Qué hace por dentro (mapa del código)

| Archivo | Rol |
|---------|-----|
| `server.py` | Web UI (Flask) + API `/preview`, `/start`, `/status` |
| `preview.py` | Busca en YouTube y arma la vista previa |
| `ytdlp_config.py` | Links Spotify/YouTube, ISRC, queries yt-dlp |
| `batch_download.py` | Pipeline de descarga por fases |
| `letras.py` | LRCLIB (sync) → Genius (texto) |
| `portadas.py` | Imagen de portada |
| `canvas.py` | Token Spotify + Canvas + ISRC Spotify |
| `apple_motion.py` | Motion art Apple + ISRC Apple (fallback) |
| `mantenimiento.py` | Actualizar deps / instalar ffmpeg |

### Pipeline

```
Entrada (link / artista-canción)
        │
        ▼
 resolver_entrada / metadatos Spotify
        │
        ▼
 ISRC (Spotify → si no, Apple)
        │
        ▼
 Búsqueda YouTube:  "ISRC"  (si falla → artista - canción)
        │
        ▼
 Preview (confirmación)
        │
        ▼
 Fases en batch_download:
   1. audio   (yt-dlp)
   2. letra   (LRCLIB)
   3. extras  portada + canvas/Apple
```

### ISRC
Identifica la grabación exacta. Buscar en YouTube `"USUG11904206"` (con comillas) suele devolver la misma versión que en Spotify.

### Letras sync
1. LRCLIB con artista + canción + duración de Spotify (±3 s).
2. Si el LRC cuadra → `.lrc`.
3. Si no → Genius (texto sin tiempos).

### Canvas
1. Spotify Canvas con `sp_dc` + track id.
2. Si no hay → Apple Music motion (ffmpeg + m3u8).

---

## 4. Privacidad

No compartas:
- `sp_dc.txt`
- `descargas/`
- `tools/`

Sí: código, `requirements.txt`, `iniciar.bat`, `sp_dc.ejemplo.txt`, `README.md` y esta guía.
