"""
local-music-toolkit — interfaz gráfica (Tk)
-------------------------------------------
Proyecto educativo. Uso: contenido propio, libre, o con permiso.

Requisitos:
    pip install -r requirements.txt
    ffmpeg en el PATH

Para ejecutar:
    python descargar_youtube_gui.py
"""

import os
import threading
import time
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, simpledialog

from batch_download import descargar_pista, descargar_tracks_paralelo, workers_recomendados
from preview import armar_tracks_desde_resuelto, previsualizar_tracks, rebuscar_cancion
from ytdlp_config import es_coleccion_spotify, limpiar_nombre_carpeta, resolver_entrada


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


class ToolkitApp:
    def __init__(self, root):
        self.root = root
        root.title("local-music-toolkit")
        root.geometry("540x480")
        root.resizable(False, False)

        self.carpeta_salida = os.path.join(os.getcwd(), "descargas")
        self.modo = tk.StringVar(value="link")

        # --- Modo ---
        frame_modo = tk.Frame(root)
        frame_modo.pack(pady=(15, 5))
        tk.Radiobutton(
            frame_modo, text="Link YT/Spotify", variable=self.modo, value="link",
            font=("Segoe UI", 10), command=self.actualizar_modo,
        ).pack(side="left", padx=10)
        tk.Radiobutton(
            frame_modo, text="Buscar canción", variable=self.modo, value="buscar",
            font=("Segoe UI", 10), command=self.actualizar_modo,
        ).pack(side="left", padx=10)

        # Contenedor del modo activo (link o búsqueda)
        self.frame_entrada = tk.Frame(root)
        self.frame_entrada.pack(fill="x", padx=20)

        self.frame_link = tk.Frame(self.frame_entrada)
        tk.Label(self.frame_link, text="Link de YouTube o Spotify:", font=("Segoe UI", 10)).pack(pady=(8, 3))
        self.entry_url = tk.Entry(self.frame_link, width=62, font=("Segoe UI", 10))
        self.entry_url.pack()
        tk.Label(
            self.frame_link,
            text="Spotify: canción, álbum o playlist pública (con vista previa).",
            font=("Segoe UI", 8), fg="gray",
        ).pack(pady=(4, 0))

        self.frame_buscar = tk.Frame(self.frame_entrada)
        tk.Label(self.frame_buscar, text="Artista:", font=("Segoe UI", 10)).pack(pady=(8, 3))
        self.entry_artista = tk.Entry(self.frame_buscar, width=62, font=("Segoe UI", 10))
        self.entry_artista.pack()
        tk.Label(self.frame_buscar, text="Canción:", font=("Segoe UI", 10)).pack(pady=(8, 3))
        self.entry_cancion = tk.Entry(self.frame_buscar, width=62, font=("Segoe UI", 10))
        self.entry_cancion.pack()
        tk.Label(
            self.frame_buscar,
            text="Busca el primer resultado en YouTube y lo descarga solo.",
            font=("Segoe UI", 8), fg="gray",
        ).pack(pady=(4, 0))

        # --- Formato ---
        frame_formato = tk.Frame(root)
        frame_formato.pack(pady=15)
        self.formato = tk.StringVar(value="m4a")
        tk.Radiobutton(frame_formato, text="M4A", variable=self.formato,
                        value="m4a", font=("Segoe UI", 10)).pack(side="left", padx=8)
        tk.Radiobutton(frame_formato, text="MP4", variable=self.formato,
                        value="mp4", font=("Segoe UI", 10)).pack(side="left", padx=8)
        tk.Radiobutton(frame_formato, text="WAV", variable=self.formato,
                        value="wav", font=("Segoe UI", 10)).pack(side="left", padx=8)

        # --- Carpeta de destino ---
        frame_carpeta = tk.Frame(root)
        frame_carpeta.pack(pady=5)
        self.label_carpeta = tk.Label(frame_carpeta, text=f"Carpeta: {self.carpeta_salida}",
                                       font=("Segoe UI", 8), fg="gray")
        self.label_carpeta.pack(side="left")
        tk.Button(frame_carpeta, text="Cambiar...", command=self.elegir_carpeta,
                  font=("Segoe UI", 8)).pack(side="left", padx=8)

        # --- Letra ---
        self.con_letra = tk.BooleanVar(value=True)
        tk.Checkbutton(
            root,
            text="También descargar letra (.txt) si está disponible",
            variable=self.con_letra,
            font=("Segoe UI", 9),
        ).pack(pady=(8, 0))

        # --- Botón descargar ---
        self.boton_descargar = tk.Button(root, text="Buscar y previsualizar", font=("Segoe UI", 11, "bold"),
                                          bg="#e53935", fg="white", padx=20, pady=8,
                                          command=self.iniciar_descarga)
        self.boton_descargar.pack(pady=15)

        # --- Barra de progreso ---
        self.progreso = ttk.Progressbar(root, orient="horizontal", length=480, mode="determinate")
        self.progreso.pack(pady=5)
        self.label_eta = tk.Label(root, text="", font=("Segoe UI", 9), fg="#555")
        self.label_eta.pack(pady=(0, 2))

        # --- Estado ---
        self.label_estado = tk.Label(root, text="Esperando enlace o búsqueda...", font=("Segoe UI", 9), fg="gray")
        self.label_estado.pack(pady=5)
        self._inicio_ts = None
        self._eta_suave = None

        self.actualizar_modo()

    def actualizar_modo(self):
        self.frame_link.pack_forget()
        self.frame_buscar.pack_forget()
        if self.modo.get() == "buscar":
            self.frame_buscar.pack(fill="x")
            self.label_estado.config(text="Escribe artista y canción...")
        else:
            self.frame_link.pack(fill="x")
            self.label_estado.config(text="Esperando enlace...")

    def elegir_carpeta(self):
        carpeta = filedialog.askdirectory()
        if carpeta:
            self.carpeta_salida = carpeta
            self.label_carpeta.config(text=f"Carpeta: {self.carpeta_salida}")

    def iniciar_descarga(self):
        if self.modo.get() == "buscar":
            artista = self.entry_artista.get().strip()
            cancion = self.entry_cancion.get().strip()
            args = {"artista": artista, "cancion": cancion}
            mensaje_inicio = "Buscando en YouTube..."
        else:
            url = self.entry_url.get().strip()
            if not url:
                messagebox.showwarning("Falta el link", "Pega un link de YouTube o Spotify.")
                return
            args = {"url": url, "busqueda": url}
            if "spotify" in url.lower():
                mensaje_inicio = "Leyendo Spotify..."
            else:
                mensaje_inicio = "Iniciando descarga..."

        self.boton_descargar.config(state="disabled", text="Buscando...")
        self.progreso["value"] = 0
        self.label_eta.config(text="")
        self._inicio_ts = time.time()
        self._eta_suave = None
        self.label_estado.config(text=mensaje_inicio, fg="gray")

        hilo = threading.Thread(target=self.preparar_y_descargar, args=(args,), daemon=True)
        hilo.start()

    def _texto_preview(self, previews, meta):
        lineas = []
        for i, t in enumerate(previews, 1):
            if t.get("ok"):
                pedida = " - ".join(
                    p for p in (t.get("artista_pedido"), t.get("cancion_pedida")) if p
                )
                lineas.append(
                    f"{i}. [{t.get('duracion_texto', '—')}] {t.get('titulo', '')}\n"
                    f"    Canal: {t.get('canal', '—')}"
                    + (f"\n    Pedido: {pedida}" if pedida else "")
                )
            else:
                lineas.append(
                    f"{i}. ERROR: {t.get('cancion_pedida') or t.get('titulo')} — {t.get('error')}"
                )

        encabezado = "¿Descargar estos resultados de YouTube?\n\n"
        if meta.get("fuente") == "spotify_playlist" and meta.get("album"):
            encabezado = (
                f"Playlist: {meta.get('album', '')}\n"
                "¿Descargar estos resultados de YouTube?\n\n"
            )
        elif meta.get("album"):
            encabezado = (
                f"Álbum: {meta.get('artista', '')} - {meta.get('album', '')}\n"
                "¿Descargar estos resultados de YouTube?\n\n"
            )
        msg = encabezado + "\n\n".join(lineas[:40])
        if len(lineas) > 40:
            msg += f"\n\n... y {len(lineas) - 40} más"
        msg += "\n\nSí = descargar | No = cancelar | en el siguiente paso puedes rebuscar una."
        return msg

    def confirmar_preview(self, previews, meta):
        """Confirma lista; permite rebuscar canciones sueltas si alguna está mal."""
        lista = list(previews)
        while True:
            msg = self._texto_preview(lista, meta)
            ok = messagebox.askyesnocancel(
                "Confirmar canciones",
                msg + "\n\nCancelar = rebuscar una canción.",
            )
            if ok is True:
                es_album = meta.get("fuente") == "spotify_album"
                return [
                    {
                        "artista": t.get("artista_pedido") or "",
                        "cancion": t.get("cancion_pedida") or t.get("titulo") or "",
                        "origen": t.get("origen"),
                        "spotify_track_id": t.get("spotify_track_id") or "",
                        # Playlist: portada por track_id al descargar (no cover de playlist)
                        "portada_url": (t.get("portada_url") or "") if es_album else "",
                        "portada_compartida": es_album,
                        "duracion": t.get("duracion") or 0,
                        "duracion_spotify": t.get("duracion_spotify") or meta.get("duracion") or 0,
                        "indice": t.get("indice"),
                    }
                    for t in lista
                    if t.get("ok") and t.get("origen")
                ]
            if ok is False:
                return None

            # Cancelar → rebuscar una pista
            num = simpledialog.askinteger(
                "Rebuscar",
                f"Número de canción a rebuscar (1-{len(lista)}):",
                minvalue=1,
                maxvalue=len(lista),
                parent=self.root,
            )
            if not num:
                continue
            t = lista[num - 1]
            usar_link = messagebox.askyesno(
                "Reemplazar",
                "¿Pegar un link de YouTube?\n\nSí = usar link\nNo = buscar otra opción",
                parent=self.root,
            )
            youtube_url = ""
            q = ""
            if usar_link:
                youtube_url = simpledialog.askstring(
                    "Link de YouTube",
                    "Pega el link de YouTube correcto:",
                    parent=self.root,
                ) or ""
                if not youtube_url.strip():
                    continue
            else:
                q_default = t.get("query") or " - ".join(
                    p for p in (t.get("artista_pedido"), t.get("cancion_pedida")) if p
                )
                q = simpledialog.askstring(
                    "Otra opción",
                    "Texto para buscar en YouTube (se excluye el video actual):",
                    initialvalue=q_default,
                    parent=self.root,
                )
                if not q:
                    continue
            try:
                self.label_estado.config(
                    text=("Aplicando link..." if youtube_url else f"Rebuscando #{num}..."),
                    fg="gray",
                )
                self.root.update_idletasks()
                nuevo = rebuscar_cancion(
                    artista=t.get("artista_pedido") or "",
                    cancion=t.get("cancion_pedida") or "",
                    query=(q or "").strip(),
                    duracion_objetivo=t.get("duracion_spotify") or None,
                    excluir_ids=[t.get("id")] if t.get("id") and not youtube_url else None,
                    youtube_url=youtube_url.strip(),
                    isrc=t.get("isrc") or "",
                    spotify_track_id=t.get("spotify_track_id") or "",
                )
                nuevo["artista_pedido"] = t.get("artista_pedido") or ""
                nuevo["cancion_pedida"] = t.get("cancion_pedida") or ""
                nuevo["spotify_track_id"] = t.get("spotify_track_id") or ""
                nuevo["isrc"] = nuevo.get("isrc") or t.get("isrc") or ""
                nuevo["portada_url"] = t.get("portada_url") or ""
                nuevo["duracion_spotify"] = t.get("duracion_spotify") or 0
                nuevo["indice"] = t.get("indice")
                nuevo["ok"] = True
                lista[num - 1] = nuevo
            except Exception as e:
                messagebox.showerror("Rebuscar", str(e))


    def preparar_y_descargar(self, args):
        try:
            resuelto = resolver_entrada(**args)
            tracks_base = armar_tracks_desde_resuelto(resuelto)
            if not tracks_base:
                raise ValueError("Falta el link o el artista/canción.")

            self.root.after(
                0,
                lambda: self.label_estado.config(text="Previsualizando en YouTube...", fg="gray"),
            )
            previews = previsualizar_tracks(tracks_base)
            meta = {
                "artista": resuelto.get("artista", ""),
                "album": resuelto.get("album", ""),
                "cancion": resuelto.get("cancion", ""),
                "fuente": resuelto.get("fuente", ""),
            }

            elegidos_holder = {"tracks": None}

            def pedir_confirmacion():
                elegidos_holder["tracks"] = self.confirmar_preview(previews, meta)
                self.root.event_generate("<<PreviewDone>>", when="tail")

            done = threading.Event()

            def on_done(_event=None):
                done.set()

            self.root.bind("<<PreviewDone>>", on_done)
            self.root.after(0, pedir_confirmacion)
            done.wait(timeout=600)
            self.root.unbind("<<PreviewDone>>")

            elegidos = elegidos_holder["tracks"]
            if not elegidos:
                self.root.after(0, lambda: (
                    self.label_estado.config(text="Cancelado.", fg="gray"),
                    self.boton_descargar.config(state="normal", text="Buscar y previsualizar"),
                ))
                return

            if len(elegidos) > 1 or es_coleccion_spotify(resuelto.get("fuente") or ""):
                resuelto_album = {
                    **resuelto,
                    "tracks": elegidos,
                }
                self.descargar_album(resuelto_album, self.formato.get(), self.con_letra.get())
            else:
                t0 = elegidos[0]
                self.descargar(
                    t0["origen"],
                    self.formato.get(),
                    artista=t0.get("artista", ""),
                    cancion=t0.get("cancion", ""),
                    con_letra=self.con_letra.get(),
                    portada_url=t0.get("portada_url", ""),
                    spotify_track_id=t0.get("spotify_track_id", ""),
                    duracion_objetivo=t0.get("duracion_spotify") or t0.get("duracion") or None,
                )
        except Exception as e:
            self.root.after(0, self.descarga_error, str(e))
            return

    def descargar_album(self, resuelto, formato, con_letra=False):
        tracks = resuelto.get("tracks") or []
        artista_album = resuelto.get("artista") or "Album"
        nombre_album = resuelto.get("album") or "Album"
        if resuelto.get("fuente") == "spotify_playlist":
            sub = limpiar_nombre_carpeta(f"Playlist - {nombre_album}")
        else:
            sub = limpiar_nombre_carpeta(f"{artista_album} - {nombre_album}")
        carpeta = os.path.join(self.carpeta_salida, sub)
        os.makedirs(carpeta, exist_ok=True)
        total = len(tracks)
        n_workers = workers_recomendados(formato, total)

        hechos_ref = {"n": 0, "fase": "audio", "pct": 0.0}
        self._inicio_ts = time.time()
        self._eta_suave = None

        _labels = {
            "audio": "Audios",
            "letra": "Letras",
            "extras": "Portadas/canvas",
            "alineacion": "Alineando",
        }

        def _ui(hechos, activas, fase=None, pct=None, hechos_fase=None, total_fase=None):
            label = _labels.get(fase or hechos_ref["fase"], "Descargando")
            if hechos_fase is not None and total_fase:
                txt = f"{label} [{hechos_fase}/{total_fase}]"
            else:
                txt = f"{label} [{hechos}/{total}]"
            if activas:
                txt += " · " + " · ".join(activas[:2])
            valor = pct if pct is not None else (hechos / max(total, 1)) * 100
            self.progreso["value"] = valor
            eta_txt = self._texto_eta(valor)
            if eta_txt:
                txt += f" · {eta_txt}"
            self.label_estado.config(text=txt, fg="gray")

        try:
            def on_inicio(i, track, activas):
                act = list(activas)
                self.root.after(
                    0,
                    lambda: _ui(
                        hechos_ref["n"],
                        act,
                        fase=hechos_ref["fase"],
                        pct=hechos_ref["pct"],
                    ),
                )

            def on_progress(i, track, item_or_err, comp, errs, activas):
                hechos_ref["n"] = len(comp) + len(errs)
                n = hechos_ref["n"]
                act = list(activas)
                self.root.after(
                    0,
                    lambda: _ui(n, act, fase=hechos_ref["fase"], pct=hechos_ref["pct"]),
                )

            def on_fase(fase, hechos, tot, activas, pct):
                hechos_ref["fase"] = fase
                hechos_ref["pct"] = pct
                act = list(activas)
                self.root.after(
                    0,
                    lambda: _ui(
                        hechos_ref["n"],
                        act,
                        fase=fase,
                        pct=pct,
                        hechos_fase=hechos,
                        total_fase=tot,
                    ),
                )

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
                on_ok=on_progress,
                on_error=on_progress,
                on_fase=on_fase,
                portada_album_url=portada_album,
                portada_playlist_url=(
                    "" if es_album else (resuelto.get("portada_url") or "")
                ),
                es_album=es_album,
                album_artista=resuelto.get("artista") or "",
                album_nombre=resuelto.get("album") or "",
            )
            ok = len(resultado["completadas"])
            errores = [
                f"{e.get('artista', '')} - {e.get('cancion', '')}: {e.get('error', '')}"
                for e in resultado["errores"]
            ]
            msg = f"Álbum listo: {ok}/{total} canciones ({n_workers} en paralelo).\nCarpeta:\n{carpeta}"
            if errores:
                msg += f"\n\nErrores ({len(errores)}):\n" + "\n".join(errores[:8])

            def _fin(m=msg, t=f"{artista_album} - {nombre_album}"):
                self.progreso["value"] = 100
                dur = ""
                if self._inicio_ts:
                    dur = f" · {_fmt_duracion(time.time() - self._inicio_ts)}"
                self.label_eta.config(text="100% · listo")
                self.label_estado.config(text=f"¡Álbum listo! {ok}/{total}{dur}", fg="green")
                self.boton_descargar.config(state="normal", text="Buscar y previsualizar")
                messagebox.showinfo("Álbum descargado", f"{t}\n\n{m}")

            self.root.after(0, _fin)
        except Exception as e:
            self.root.after(0, self.descarga_error, str(e))

    def _texto_eta(self, porcentaje) -> str:
        """Actualiza label_eta y devuelve sufijo corto para el estado."""
        try:
            pct = float(porcentaje or 0)
        except (TypeError, ValueError):
            pct = 0.0
        if self._inicio_ts is None:
            self._inicio_ts = time.time()
        elapsed = max(0.0, time.time() - self._inicio_ts)
        trans = _fmt_duracion(elapsed)
        if pct >= 99.5:
            self.label_eta.config(text=f"100% · {trans} transcurridos")
            self._eta_suave = 0
            return "listo"
        if pct < 4.0 or elapsed < 2.5:
            self.label_eta.config(text=f"{pct:.1f}%" + (f" · {trans} transcurridos" if trans else ""))
            return ""
        eta = elapsed * (100.0 - pct) / pct
        if isinstance(self._eta_suave, (int, float)) and self._eta_suave >= 0:
            eta = 0.7 * float(self._eta_suave) + 0.3 * eta
        self._eta_suave = eta
        eta_txt = _fmt_duracion(eta)
        self.label_eta.config(text=f"{pct:.1f}% · queda ~{eta_txt} · {trans} transcurridos")
        return f"~{eta_txt} restantes"

    def hook_progreso(self, d):
        if d["status"] == "downloading":
            if self._inicio_ts is None:
                self._inicio_ts = time.time()
            porcentaje_str = d.get("_percent_str", "0%").strip().replace("%", "")
            try:
                porcentaje = float(porcentaje_str)
            except ValueError:
                porcentaje = 0
            self.progreso["value"] = porcentaje
            velocidad = d.get("_speed_str", "").strip()
            eta = self._texto_eta(porcentaje)
            extra = f" ({velocidad})" if velocidad else ""
            if eta:
                extra += f" · {eta}"
            self.label_estado.config(text=f"Descargando... {porcentaje:.1f}%{extra}")
        elif d["status"] == "finished":
            self.label_estado.config(text="Procesando archivo final (puede tardar unos segundos)...")

    def descargar(
        self,
        url,
        formato,
        artista="",
        cancion="",
        con_letra=False,
        portada_url="",
        spotify_track_id="",
        duracion_objetivo=None,
    ):
        os.makedirs(self.carpeta_salida, exist_ok=True)
        self._inicio_ts = time.time()
        self._eta_suave = None
        try:
            item = descargar_pista(
                origen=url,
                formato=formato,
                carpeta=self.carpeta_salida,
                artista=artista,
                cancion=cancion,
                con_letra=con_letra,
                progress_hooks=[self.hook_progreso],
                carpeta_por_cancion=True,
                portada_url=portada_url,
                spotify_track_id=spotify_track_id,
                duracion_objetivo=duracion_objetivo,
            )
            extra = ""
            if item.get("archivo_lrc"):
                extra += f"\nLRC: {item['archivo_lrc']}"
            if item.get("archivo_txt"):
                extra += f"\nLetra: {item['archivo_txt']}"
            elif item.get("archivo_letra"):
                extra += f"\nLetra: {item['archivo_letra']}"
            elif con_letra:
                extra += "\nSin letra encontrada."
            if item.get("archivo_portada"):
                extra += f"\nPortada: {item['archivo_portada']}"
            if item.get("archivo_canvas"):
                extra += f"\nCanvas: {item['archivo_canvas']}"
            carpeta = item.get("carpeta") or self.carpeta_salida
            self.root.after(
                0,
                self.descarga_completa,
                item.get("titulo", "archivo"),
                extra,
                carpeta,
            )
        except Exception as e:
            self.root.after(0, self.descarga_error, str(e))

    def descarga_completa(self, titulo, msg_letra="", carpeta=None):
        self.progreso["value"] = 100
        dur = ""
        if self._inicio_ts:
            dur = f" · {_fmt_duracion(time.time() - self._inicio_ts)}"
        self.label_eta.config(text=f"100% · listo{dur}")
        self.label_estado.config(text=f"¡Listo! '{titulo}' descargado.", fg="green")
        self.boton_descargar.config(state="normal", text="Buscar y previsualizar")
        messagebox.showinfo(
            "Descarga completa",
            f"'{titulo}' se guardó en:\n{carpeta or self.carpeta_salida}{msg_letra}",
        )

    def descarga_error(self, mensaje_error):
        self.label_eta.config(text="")
        self.label_estado.config(text="Ocurrió un error.", fg="red")
        self.boton_descargar.config(state="normal", text="Buscar y previsualizar")
        messagebox.showerror("Error al descargar", mensaje_error)


if __name__ == "__main__":
    root = tk.Tk()
    app = ToolkitApp(root)
    root.mainloop()
