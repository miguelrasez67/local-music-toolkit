"""Actualizar yt-dlp/deps e instalar ffmpeg local (tools/)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile

_BASE = os.path.dirname(os.path.abspath(__file__))
_TOOLS = os.path.join(_BASE, "tools")
_FFMPEG_ROOT = os.path.join(_TOOLS, "ffmpeg")
_REQ = os.path.join(_BASE, "requirements.txt")
_UA = "local-music-toolkit/1.0 (mantenimiento)"

_lock = threading.Lock()
_jobs: dict[str, dict] = {}


def _http_get(url: str, timeout: int = 60) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _http_download(url: str, destino: str, on_progress=None, timeout: int = 600) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        hecho = 0
        os.makedirs(os.path.dirname(destino) or ".", exist_ok=True)
        with open(destino, "wb") as f:
            while True:
                chunk = resp.read(1024 * 256)
                if not chunk:
                    break
                f.write(chunk)
                hecho += len(chunk)
                if on_progress and total > 0:
                    on_progress(min(99.0, 100.0 * hecho / total), hecho, total)


def ruta_ffmpeg_local() -> str:
    """ffmpeg.exe en tools/ffmpeg/.../bin o tools/ffmpeg/bin."""
    candidatos = [
        os.path.join(_FFMPEG_ROOT, "bin", "ffmpeg.exe"),
        os.path.join(_FFMPEG_ROOT, "bin", "ffmpeg"),
    ]
    for c in candidatos:
        if os.path.isfile(c):
            return c
    if os.path.isdir(_FFMPEG_ROOT):
        for root, _dirs, files in os.walk(_FFMPEG_ROOT):
            for nombre in ("ffmpeg.exe", "ffmpeg"):
                if nombre in files:
                    return os.path.join(root, nombre)
    return ""


def asegurar_path_ffmpeg() -> str:
    """Mete el bin local de ffmpeg al PATH del proceso."""
    exe = ruta_ffmpeg_local()
    if not exe:
        return shutil.which("ffmpeg") or ""
    bin_dir = os.path.dirname(exe)
    path = os.environ.get("PATH") or ""
    partes = path.split(os.pathsep)
    if bin_dir not in partes:
        os.environ["PATH"] = bin_dir + os.pathsep + path
    return exe


def _version_cmd(cmd: list[str]) -> str:
    try:
        out = subprocess.check_output(
            cmd, stderr=subprocess.STDOUT, timeout=20, text=True, errors="replace"
        )
    except Exception:
        return ""
    line = (out or "").strip().splitlines()
    return line[0].strip() if line else ""


def _yt_dlp_version() -> str:
    try:
        import yt_dlp

        return getattr(yt_dlp, "version", None) and str(yt_dlp.version.__version__) or ""
    except Exception:
        return ""


def estado_sistema() -> dict:
    asegurar_path_ffmpeg()
    ff_local = ruta_ffmpeg_local()
    ff_which = shutil.which("ffmpeg") or ""
    ff_ver = _version_cmd(["ffmpeg", "-version"]) if (ff_local or ff_which) else ""
    m = re.search(r"ffmpeg version\s+(\S+)", ff_ver or "", re.I)
    return {
        "python": sys.version.split()[0],
        "yt_dlp": _yt_dlp_version(),
        "ffmpeg": {
            "ok": bool(ff_local or ff_which),
            "ruta": ff_local or ff_which,
            "local": bool(ff_local),
            "version": (m.group(1) if m else "") or "",
        },
        "sp_dc": bool(
            os.path.isfile(os.path.join(_BASE, "sp_dc.txt"))
            or os.environ.get("SP_DC")
            or os.environ.get("SP_DC_COOKIE")
        ),
        "tools_dir": _TOOLS,
    }


def _set_job(job_id: str, **kwargs) -> None:
    with _lock:
        job = _jobs.setdefault(job_id, {})
        job.update(kwargs)
        job["updated"] = time.time()


def get_job(job_id: str) -> dict | None:
    with _lock:
        j = _jobs.get(job_id)
        return dict(j) if j else None


def _pip_upgrade() -> dict:
    cmd = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "-U",
        "-r",
        _REQ,
    ]
    try:
        out = subprocess.check_output(
            cmd, stderr=subprocess.STDOUT, timeout=600, text=True, errors="replace"
        )
        ok = True
        msg = "Dependencias actualizadas (yt-dlp, flask, …)."
    except subprocess.CalledProcessError as e:
        ok = False
        out = e.output or str(e)
        msg = "Falló pip install -U."
    except Exception as e:
        ok = False
        out = str(e)
        msg = f"Error actualizando: {e}"

    # Refresca secretos TOTP de Spotify (cache)
    spotify_msg = ""
    try:
        import canvas

        with canvas._lock:
            canvas._totp_cache["secret_b32"] = ""
            canvas._totp_cache["ver"] = ""
            canvas._totp_cache["fetched"] = 0.0
        if canvas.leer_sp_dc():
            canvas._asegurar_totp()
            spotify_msg = " Secretos Spotify TOTP refrescados."
        else:
            spotify_msg = " (sin sp_dc.txt; omití TOTP Spotify)."
    except Exception as e:
        spotify_msg = f" (TOTP Spotify: {e})"

    return {
        "ok": ok,
        "mensaje": msg + spotify_msg,
        "log": (out or "")[-4000:],
        "yt_dlp": _yt_dlp_version(),
    }


def iniciar_actualizacion() -> str:
    job_id = f"upd-{int(time.time() * 1000)}"
    _set_job(job_id, estado="corriendo", porcentaje=5, mensaje="Actualizando pip packages…")

    def _run():
        try:
            _set_job(job_id, porcentaje=20, mensaje="pip install -U -r requirements.txt…")
            res = _pip_upgrade()
            _set_job(
                job_id,
                estado="listo" if res["ok"] else "error",
                porcentaje=100,
                mensaje=res["mensaje"],
                log=res.get("log") or "",
                yt_dlp=res.get("yt_dlp") or "",
                error="" if res["ok"] else res["mensaje"],
            )
        except Exception as e:
            _set_job(job_id, estado="error", porcentaje=100, mensaje=str(e), error=str(e))

    threading.Thread(target=_run, daemon=True).start()
    return job_id


def _url_ffmpeg_windows() -> str:
    # 1) Gyan essentials (más liviano)
    gyan = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
    try:
        req = urllib.request.Request(gyan, method="HEAD", headers={"User-Agent": _UA})
        with urllib.request.urlopen(req, timeout=20) as resp:
            if 200 <= getattr(resp, "status", 200) < 400:
                return gyan
    except Exception:
        pass

    # 2) BtbN / FFmpeg-Builds vía API
    api = "https://api.github.com/repos/BtbN/FFmpeg-Builds/releases?per_page=8"
    try:
        data = json.loads(_http_get(api, timeout=30).decode("utf-8"))
    except Exception:
        data = []
    mejor = ""
    fallback = ""
    for rel in data or []:
        for asset in rel.get("assets") or []:
            name = (asset.get("name") or "").lower()
            url = asset.get("browser_download_url") or ""
            if not name.endswith(".zip") or "win64-gpl" not in name:
                continue
            if "shared" in name:
                continue
            if not fallback:
                fallback = url
            if re.search(r"ffmpeg-n\d+\.\d+-latest-win64-gpl", name):
                mejor = url
                break
        if mejor:
            break
    return mejor or fallback or gyan


def _instalar_ffmpeg_windows(job_id: str) -> dict:
    if sys.platform != "win32":
        return {
            "ok": False,
            "mensaje": "En este SO instala ffmpeg con el gestor de paquetes (brew/apt).",
        }

    _set_job(job_id, porcentaje=5, mensaje="Resolviendo descarga de ffmpeg…")
    url = _url_ffmpeg_windows()
    os.makedirs(_TOOLS, exist_ok=True)
    zip_path = os.path.join(_TOOLS, "ffmpeg-download.zip")

    def _prog(pct, hecho, total):
        mb = hecho / (1024 * 1024)
        tot = total / (1024 * 1024) if total else 0
        _set_job(
            job_id,
            porcentaje=min(85.0, 5 + pct * 0.75),
            mensaje=f"Descargando ffmpeg… {mb:.0f}/{tot:.0f} MB" if tot else f"Descargando ffmpeg… {mb:.0f} MB",
        )

    try:
        _http_download(url, zip_path, on_progress=_prog)
    except Exception as e:
        return {"ok": False, "mensaje": f"No se pudo descargar ffmpeg: {e}"}

    _set_job(job_id, porcentaje=88, mensaje="Descomprimiendo ffmpeg…")
    tmp_extract = os.path.join(_TOOLS, "_ffmpeg_extract")
    if os.path.isdir(tmp_extract):
        shutil.rmtree(tmp_extract, ignore_errors=True)
    if os.path.isdir(_FFMPEG_ROOT):
        shutil.rmtree(_FFMPEG_ROOT, ignore_errors=True)
    os.makedirs(tmp_extract, exist_ok=True)

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(tmp_extract)
    except Exception as e:
        return {"ok": False, "mensaje": f"ZIP inválido: {e}"}
    finally:
        try:
            os.remove(zip_path)
        except OSError:
            pass

    # El zip suele traer una carpeta raíz ffmpeg-xxx/
    entradas = [os.path.join(tmp_extract, n) for n in os.listdir(tmp_extract)]
    raiz = None
    for e in entradas:
        if os.path.isdir(e):
            raiz = e
            break
    if not raiz:
        raiz = tmp_extract

    shutil.move(raiz, _FFMPEG_ROOT)
    if os.path.isdir(tmp_extract):
        shutil.rmtree(tmp_extract, ignore_errors=True)

    exe = asegurar_path_ffmpeg()
    if not exe:
        return {"ok": False, "mensaje": "Se descomprimió pero no hallé ffmpeg.exe"}

    ver = _version_cmd([exe, "-version"])
    m = re.search(r"ffmpeg version\s+(\S+)", ver or "", re.I)
    return {
        "ok": True,
        "mensaje": f"ffmpeg listo: {exe}",
        "ruta": exe,
        "version": (m.group(1) if m else "") or "",
    }


def iniciar_ffmpeg() -> str:
    job_id = f"ff-{int(time.time() * 1000)}"
    _set_job(job_id, estado="corriendo", porcentaje=1, mensaje="Preparando ffmpeg…")

    def _run():
        try:
            res = _instalar_ffmpeg_windows(job_id)
            _set_job(
                job_id,
                estado="listo" if res["ok"] else "error",
                porcentaje=100,
                mensaje=res["mensaje"],
                error="" if res["ok"] else res["mensaje"],
                ruta=res.get("ruta") or "",
                version=res.get("version") or "",
            )
        except Exception as e:
            _set_job(job_id, estado="error", porcentaje=100, mensaje=str(e), error=str(e))

    threading.Thread(target=_run, daemon=True).start()
    return job_id


# Al importar, si ya hay ffmpeg local, úsalo
asegurar_path_ffmpeg()
