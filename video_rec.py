import threading
import time
import subprocess
import logging
import queue
import signal
from collections import deque
from picamera2 import Picamera2
from picamera2.previews import DrmPreview
from camera_config import aplicar_camara_config, CONFIG, picam2, load_config, changeRunningCamera, resolve_storage_dir, build_audio_monitor_plan, resolve_audio_monitor_plan, AudioMonitor
from camera_utils import release_camera_resources
import os
import shutil
from overlay_utils import start_overlay_updater
from hdmi_fallback import show_fallback_image

logger = logging.getLogger(__name__)

AUDIO_BITRATE = "192k"


def remux_recording_to_mp4(temp_path, final_path):
    try:
        remux_cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning", "-nostats",
            "-i", temp_path,
            "-c", "copy",
            "-movflags", "+faststart",
            final_path
        ]
        subprocess.run(remux_cmd, check=True)
        logger.info("✅ Remuxed recording to MP4: %s", final_path)
        return True
    except subprocess.CalledProcessError as e:
        logger.error("❌ Error remuxing %s to %s: %s", temp_path, final_path, e)
        return False


def remux_segments(segments, final_path):
    """Une los segmentos (1 o más) en el MP4 final."""
    if not segments:
        return False
    if len(segments) == 1:
        return remux_recording_to_mp4(segments[0], final_path)
    list_path = final_path + ".txt"
    with open(list_path, "w") as f:
        for s in segments:
            f.write(f"file '{os.path.abspath(s)}'\n")
    try:
        subprocess.run([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
            "-f", "concat", "-safe", "0", "-i", list_path,
            "-c", "copy", "-movflags", "+faststart", final_path
        ], check=True)
        logger.info("✅ Segmentos unidos en MP4: %s", final_path)
        return True
    except subprocess.CalledProcessError as e:
        logger.error("❌ Error concatenando segmentos: %s", e)
        return False
    finally:
        try:
            os.remove(list_path)
        except Exception:
            pass


def build_rec_cmd(path, width, height, fps, config, audio_plan):
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning", "-nostats",
        "-thread_queue_size", "8",
        "-f", "rawvideo", "-pix_fmt", "yuv420p",
        "-s", f"{width}x{height}", "-framerate", str(fps),
        "-i", "-",
    ]
    mic = config.get("mic")
    if mic:
        cmd += [
            "-thread_queue_size", "4096",
            "-f", "alsa", "-ar", "48000", "-ac", "2",
            "-itsoffset", "0.200",
            "-i", audio_plan.get("monitor_source") or mic,
        ]
    cmd += [
        "-c:v", "libx264", "-preset", config.get("preset") or "superfast",
        "-crf", "20", "-tune", "zerolatency", "-g", str(int(fps) * 2),
    ]
    if mic:
        cmd += [
            "-c:a", "aac", "-b:a", AUDIO_BITRATE,
            "-af", "aresample=async=1000",
            "-map", "0:v", "-map", "1:a",
        ]
    cmd += ["-max_muxing_queue_size", "4096", path]
    return cmd


def _pi_power_status():
    """Flags de energía/temperatura de la Pi para el log de diagnóstico."""
    parts = []
    try:
        out = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True,
                             text=True, timeout=1).stdout
        val = int(out.strip().split("=")[1], 16)
        if val & 0x1:
            parts.append("SUBTENSION")
        if val & 0x4:
            parts.append("THROTTLED")
        if val & 0x8:
            parts.append("TEMP_LIMIT")
    except Exception:
        pass
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            parts.append(f"{int(f.read()) / 1000:.0f}C")
    except Exception:
        pass
    return " ".join(parts)


class RecWriter:
    """Escribe frames a ffmpeg con timeline CFR exacto y sobrevive a caídas del encoder."""

    def __init__(self, build_cmd, base_path, fps, max_queue=45, max_restarts=5):
        self.build_cmd = build_cmd
        self.base = base_path
        self.fps = float(fps)
        self.q = queue.Queue(maxsize=max_queue)   # ~1.5s de frames a 30fps
        self.max_restarts = max_restarts
        self.segments = []
        self.proc = None
        self.log = open("rec_log.txt", "wb")   # un log por grabación; los segmentos lo comparten
        self.log.write(f"=== REC {time.strftime('%Y-%m-%d %H:%M:%S')} fps={fps} ===\n".encode())
        self.log.flush()
        self.stop_evt = threading.Event()
        self.done = threading.Event()
        self.dead = False
        self.write_started = None
        self.t0 = None
        self.written = 0
        self.last = None
        self.n_dup = self.n_skip = self.n_qdrop = self.restarts = 0
        self.events = deque()                 # (t, tipo, cantidad) para health()
        self._ev_lock = threading.Lock()
        self._first_pending = True            # hasta que ffmpeg lea el primer frame
        self._last_push_ts = None
        self._wsum = 0.0
        self._wn = 0
        self._wmax = 0.0
        self._last_diag = time.monotonic()
        self._spawn()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.watchdog = threading.Thread(target=self._watch, daemon=True)
        self.thread.start()
        self.watchdog.start()

    # --- salud (la lee el overlay) ---
    def _note(self, kind, n=1):
        # durante el arranque de ffmpeg la cola se llena sin que sea un problema real
        if self._first_pending and kind == "qdrop":
            return
        with self._ev_lock:
            self.events.append((time.monotonic(), kind, n))

    def health(self):
        """Estado de los últimos 10s: ok / warn / crit.
        - enc_drops: frames descartados porque ffmpeg no llega (encoder/disco)
        - cam_gaps:  frames que la cámara/loop de captura nunca entregó"""
        now = time.monotonic()
        sg = qd = rs = 0
        with self._ev_lock:
            while self.events and now - self.events[0][0] > 15.0:
                self.events.popleft()
            for t, kind, n in self.events:
                if now - t > 10.0:
                    continue
                if kind == "sgap":
                    sg += n
                elif kind == "qdrop":
                    qd += n
                elif kind == "restart":
                    rs += n
        fill = self.q.qsize() / max(1, self.q.maxsize)
        fps = self.fps
        cands = []
        if self.dead:
            cands.append(("crit", "ENCODER CAIDO"))
        if rs:
            cands.append(("crit", "ENCODER REINICIADO"))
        if not self._first_pending:
            if qd >= fps * 0.5 or fill >= 0.9:
                cands.append(("crit", "ENCODER SATURADO"))
            elif qd >= 3:
                cands.append(("warn", "ENCODER LENTO"))
        if sg >= fps:
            cands.append(("crit", "CAPTURA PIERDE FRAMES"))
        elif sg >= 6:
            cands.append(("warn", "CAPTURA PIERDE FRAMES"))
        rank = {"warn": 1, "crit": 2}
        level, msg = ("ok", "")
        if cands:
            level, msg = max(cands, key=lambda c: rank[c[0]])
        return {"active": True, "level": level, "message": msg,
                "enc_drops": qd, "cam_gaps": sg, "restarts": self.restarts,
                "queue": round(fill, 2)}

    def _log_diag(self, now):
        dt = max(now - self._last_diag, 0.001)
        self._last_diag = now
        n, tot, mx = self._wn, self._wsum, self._wmax
        self._wn, self._wsum, self._wmax = 0, 0.0, 0.0
        h = self.health()
        log = logger.warning if h["level"] != "ok" else logger.info
        try:
            load = os.getloadavg()[0]
        except Exception:
            load = 0.0
        msg = ("Rec diag: out=%.1ffps write_avg=%.0fms write_max=%.0fms cola=%d/%d "
               "cam_gaps=%d enc_drops=%d load=%.1f %s" % (
                   n / dt, (tot / n * 1000) if n else 0.0, mx * 1000,
                   self.q.qsize(), self.q.maxsize, h["cam_gaps"], h["enc_drops"],
                   load, _pi_power_status()))
        log(msg)
        try:
            self.log.write((time.strftime("%H:%M:%S ") + msg + "\n").encode())
            self.log.flush()
        except Exception:
            pass

    # --- ffmpeg ---
    def _spawn(self):
        path = f"{self.base}_p{len(self.segments) + 1}.mkv"
        self.segments.append(path)
        self.proc = subprocess.Popen(
            self.build_cmd(path), stdin=subprocess.PIPE,
            stdout=self.log, stderr=subprocess.STDOUT
        )
        self.t0, self.written, self.last = None, 0, None   # re-anclar timeline
        self._first_pending = True

    def _kill(self):
        p = self.proc
        try:
            p.stdin.close()
        except Exception:
            pass
        try:
            p.kill()
            p.wait(timeout=2)
        except Exception:
            pass

    def _restart(self):
        self.restarts += 1
        self._note("restart")
        logger.error("❌ ffmpeg murió/trabado, segmento nuevo (%d/%d)", self.restarts, self.max_restarts)
        self._kill()
        if self.restarts > self.max_restarts:
            self.dead = True
            return False
        try:                       # frames viejos: se tiran
            while True:
                self.q.get_nowait()
        except queue.Empty:
            pass
        self._spawn()
        return True

    def _write(self, frame):
        t = time.monotonic()
        self.write_started = t
        try:
            self.proc.stdin.write(memoryview(frame))
            return True
        except (BrokenPipeError, OSError, ValueError):
            return False
        finally:
            self.write_started = None
            if not self._first_pending:
                dt = time.monotonic() - t
                self._wsum += dt
                self._wn += 1
                if dt > self._wmax:
                    self._wmax = dt

    # --- hilos ---
    def _run(self):
        while not self.dead:
            try:
                frame, ts = self.q.get(timeout=0.2)
            except queue.Empty:
                if self.stop_evt.is_set():
                    break
                continue
            if self.t0 is None:
                self.t0 = ts - int(self.written * 1e9 / self.fps)
            target = round((ts - self.t0) / 1e9 * self.fps)   # índice que le toca a este frame
            if target < self.written:                          # su slot ya estaba cubierto
                self.n_skip += 1
                continue
            fill = target - self.written                       # huecos a rellenar
            if fill > 1:
                logger.warning("⚠️ Rellenando %d frames (hueco de %.0f ms)", fill, fill * 1000 / self.fps)
            ok = True
            for _ in range(fill):
                ok = self._write(self.last if self.last is not None else frame)
                if not ok:
                    break
                self.written += 1
                self.n_dup += 1
            if ok:
                ok = self._write(frame)
                if ok:
                    self.written += 1
            if not ok:
                if not self._restart():
                    break
                continue
            self.last = frame
            if self._first_pending:
                # ffmpeg ya está leyendo: se tira lo acumulado durante su arranque
                # y el timeline sigue desde el frame vivo (sin ráfaga de repetidos)
                self._first_pending = False
                try:
                    while True:
                        self.q.get_nowait()
                except queue.Empty:
                    pass
                self.t0 = None
        self.done.set()

    def _watch(self):
        while not self.done.is_set():
            time.sleep(0.5)
            ws = self.write_started
            if ws and time.monotonic() - ws > 3.0:
                logger.error("⚠️ write a ffmpeg trabado >3s, matando encoder")
                try:
                    self.proc.kill()      # el write salta con BrokenPipe y _run reinicia
                except Exception:
                    pass
            now = time.monotonic()
            if now - self._last_diag >= 10.0:
                try:
                    self._log_diag(now)
                except Exception:
                    pass

    # --- API ---
    def push(self, frame, ts):
        if self._last_push_ts is not None:
            missed = round((ts - self._last_push_ts) / 1e9 * self.fps) - 1
            if missed > 0:
                self._note("sgap", missed)      # la cámara/loop no entregó esos frames
        self._last_push_ts = ts
        try:
            self.q.put_nowait((frame, ts))
        except queue.Full:            # encoder atrasado: tiro el más viejo, el pacing rellena luego
            try:
                self.q.get_nowait()
            except queue.Empty:
                pass
            self.n_qdrop += 1
            self._note("qdrop")
            try:
                self.q.put_nowait((frame, ts))
            except queue.Full:
                pass

    def stats(self):
        return (f"frames={self.written} dup={self.n_dup} skip={self.n_skip} "
                f"qdrop={self.n_qdrop} restarts={self.restarts}")

    def stop(self):
        self.stop_evt.set()
        self.thread.join(timeout=15)
        p = self.proc
        try:
            p.stdin.close()
        except Exception:
            pass
        try:
            p.send_signal(signal.SIGINT)     # cierre limpio (el audio alsa no da EOF solo)
            p.wait(timeout=10)
        except Exception:
            try:
                p.kill()
                p.wait(timeout=2)
            except Exception:
                pass
        try:
            self.log.close()
        except Exception:
            pass
        return [s for s in self.segments if os.path.exists(s) and os.path.getsize(s) > 0]


def start_drm_preview(picam2):
    if picam2 is None:
        return False
    opcion_hdmi = CONFIG.get("hdmi")
    if opcion_hdmi == "Off":
        return False
    try:
        if hasattr(picam2, 'stop_preview'):
            try:
                picam2.stop_preview()
            except Exception:
                pass
        time.sleep(0.2)
        picam2.start_preview(DrmPreview(x=0, y=0, width=1920, height=1080)) #LA SALIDA POR HDMI ESTA FIJADO A 2k
        logger.info("✅ DrmPreview iniciado para HDMI")
        return True
    except Exception as e:
        logger.error(f"⚠️ No se pudo iniciar DrmPreview: {e}")
        return False


def request_hdmi_restart():
    if picam2 is None:
        logger.warning("No hay cámara activa para reiniciar HDMI")
        return False
    logger.info("🔁 Reiniciando HDMI/DrmPreview")
    return start_drm_preview(picam2)

video_thread = None
video_thread_running = threading.Event()

# Writer de grabación activo (lo lee el overlay para mostrar alertas del encoder)
_active_writer = None


def get_rec_health():
    w = _active_writer
    if w is None:
        return {"active": False}
    try:
        return w.health()
    except Exception:
        return {"active": False}

# Overlay control
overlay_thread = None
overlay_stop = None

recTake = False

# Crear carpeta si no existe
carpeta = resolve_storage_dir("videos", CONFIG)
os.makedirs(carpeta, exist_ok=True)

def ensure_xdg_runtime_dir():
    xr = os.environ.get("XDG_RUNTIME_DIR")
    if xr and os.path.isdir(xr):
        return
    try:
        uid = os.getuid()
    except Exception:
        uid = None
    if uid:
        candidate = f"/run/user/{uid}"
        if os.path.isdir(candidate):
            os.environ["XDG_RUNTIME_DIR"] = candidate
            return
    fallback = f"/tmp/xdg-runtime-{os.getpid()}"
    try:
        os.makedirs(fallback, exist_ok=True)
        os.chmod(fallback, 0o700)
        os.environ["XDG_RUNTIME_DIR"] = fallback
    except Exception:
        os.environ["XDG_RUNTIME_DIR"] = "/tmp"

def video_stream_thread():
    global overlay_thread, overlay_stop
    video_thread_running.set()
    logger.info("📡 Hilo de captura de rec iniciado.")
    
    global picam2, recTake, _active_writer
    from gpio_control import start_blink, stop_blink

    CONFIG = load_config()
    mic_path = CONFIG.get("mic")
    is_mic_enabled = mic_path and not mic_path.startswith('!')
    if is_mic_enabled:
        logger.info(f"Micrófono detectado y activo: {mic_path}")
    else:
        CONFIG["mic"] = ""
        logger.info("Micrófono desactivado o comentado con '!'. Solo de video.")
    audio_plan = resolve_audio_monitor_plan(CONFIG)
    if audio_plan["enabled"]:
        logger.info("🎧 Monitor de audio activado para grabación: %s -> %s", audio_plan["monitor_source"], audio_plan["monitor_output"])
    else:
        logger.warning("⚠️ Monitor de audio desactivado para grabación: dispositivo ALSA no válido o no configurado")
    WIDTH, HEIGHT = map(int, CONFIG["resolution"].lower().split("x"))
    TARGET_FPS = CONFIG["fps"]

    import camera_config
    picam2 = Picamera2()
    camera_config.picam2 = picam2
    config = picam2.create_video_configuration(
        main={"format": "YUV420", "size": (WIDTH, HEIGHT)},
        controls={"FrameRate": int(TARGET_FPS)},
        buffer_count=8,
    )
    picam2.configure(config)
    picam2.start()
    time.sleep(0.2)
    drm_started = start_drm_preview(picam2)
    if not drm_started:
        try:
            show_fallback_image(CONFIG, force=True)
        except Exception as exc:
            logger.warning("No se pudo mostrar la imagen de fallback: %s", exc)
    # start overlay thread if enabled
    try:
        cfg = load_config()
        if cfg.get("hdmi_overlay", True):
            overlay_thread, overlay_stop = start_overlay_updater(picam2, interval=1.0)
        else:
            logger.info("Overlay HDMI desactivado por configuración (hdmi_overlay=False)")
    except Exception:
        logger.debug("No se pudo iniciar overlay updater thread (rec)")
    aplicar_camara_config(picam2, True)
    
    changeRunningCamera(True)
    
    stop_error = False
    recording = False
    writer = None
    monitor = None
    final_output_name = None
    
    try:
        while video_thread_running.is_set() and not stop_error:
            request = picam2.capture_request()
            try:
                frame = request.make_array("main")
                sensor_ts = request.get_metadata().get("SensorTimestamp") or time.monotonic_ns()
            finally:
                request.release()
            # DrmPreview maneja la salida HDMI automáticamente
            
            if recTake and not recording:
                print("🎬 Iniciando grabación...")
                carpeta = resolve_storage_dir("videos", load_config())
                os.makedirs(carpeta, exist_ok=True)
                base = os.path.join(carpeta, time.strftime("record_%Y%m%d_%H%M%S"))
                final_output_name = base + ".mp4"

                if audio_plan.get("enabled"):
                    monitor_output = audio_plan.get("monitor_output") or "default"
                    monitor_source = audio_plan.get("monitor_source")

                    def build_monitor_cmd(gain, src=monitor_source, out=monitor_output):
                        return [
                            "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning", "-nostats",
                            "-thread_queue_size", "4096",
                            "-f", "alsa", "-ar", "48000", "-ac", "1",
                            "-i", src,
                            "-vn", "-af", f"volume={gain:.2f}",
                            "-f", "alsa", "-acodec", "pcm_s16le", "-ar", "48000", "-ac", "1",
                            out
                        ]

                    monitor = AudioMonitor(build_monitor_cmd)
                    monitor.start()

                writer = RecWriter(
                    lambda p: build_rec_cmd(p, WIDTH, HEIGHT, TARGET_FPS, CONFIG, audio_plan),
                    base, TARGET_FPS
                )
                _active_writer = writer
                recording = True
                start_blink()

            elif not recTake and recording:
                print("🛑 Deteniendo grabación...")
                _active_writer = None
                segs = writer.stop()
                logger.info("Rec stats: %s", writer.stats())
                if monitor:
                    monitor.stop()
                if remux_segments(segs, final_output_name):
                    for s in segs:
                        try:
                            os.remove(s)
                        except Exception:
                            pass
                writer = None
                monitor = None
                final_output_name = None
                recording = False
                stop_blink()

            if recording and writer:
                if writer.dead:
                    logger.error("❌ Encoder irrecuperable, se corta la grabación")
                    recTake = False
                else:
                    writer.push(frame, sensor_ts)
            # DrmPreview maneja la salida HDMI automáticamente
    except Exception as e:
        stop_error = True
        logger.error("❌ Error en hilo video: %s", e)
        stop_blink()
        changeRunningCamera(False)
    finally:
        video_thread_running.clear()
        _active_writer = None
        # si se cortó el hilo grabando, cerrar y rescatar lo grabado
        if writer:
            try:
                segs = writer.stop()
                logger.info("Rec stats: %s", writer.stats())
                if final_output_name and remux_segments(segs, final_output_name):
                    for s in segs:
                        try:
                            os.remove(s)
                        except Exception:
                            pass
            except Exception:
                pass
        if monitor:
            monitor.stop()
        try:
            release_camera_resources(picam2, wait_seconds=0.2)
        except Exception:
            pass
        # DrmPreview se cierra automaticamente con picam2
        print("🔴 Hilo de captura de rec parado.")
        stop_blink()
        # stop overlay thread if running
        try:
            if overlay_stop:
                overlay_stop.set()
            if overlay_thread and overlay_thread.is_alive():
                overlay_thread.join(timeout=1)
            overlay_stop = None
            overlay_thread = None
        except Exception:
            pass
        changeRunningCamera(False)

last_restart_time = 0
debounce_delay = 1.0  # segundos

def restart_rec_thread():
    global video_thread, picam2, last_restart_time
    
    now = time.time()
    if now - last_restart_time < debounce_delay:
        logger.debug("⏳ Ignorado: debounce activo.")
        return
    last_restart_time = now

    if video_thread and video_thread.is_alive():
        logger.info("🔁 Deteniendo hilo de captura...")
    video_thread_running.clear()
    if video_thread and video_thread.is_alive():
        video_thread.join(timeout=3)
    if picam2 is not None:
        try:
            release_camera_resources(picam2, wait_seconds=0.2)
        except Exception:
            pass
        picam2 = None
    time.sleep(0.5)

    logger.info("▶️ Iniciando nuevos hilos de rec...")
    video_thread_running.set()
    video_thread = threading.Thread(target=video_stream_thread, daemon=True)
    video_thread.start()


def capture_rec():
    global recTake, last_restart_time
    
    now = time.time()
    if now - last_restart_time < debounce_delay:
        logger.debug("⏳ Ignorado: debounce activo.")
        return
    last_restart_time = now
    
    recTake = not recTake

def apply_config_to_active_camera_rec(todo=False):
    global picam2, CONFIG
    if picam2 is not None:
        # Guardar valores críticos actuales
        old_resolution = str(CONFIG.get("resolution", ""))
        old_fps = str(CONFIG.get("fps", ""))
        old_bitrate = str(CONFIG.get("bitrate", ""))
        old_mic = str(CONFIG.get("mic", ""))

        # Aplicar configuración a la cámara activa
        aplicar_camara_config(picam2, todo)
        CONFIG = load_config()

        # Valores nuevos tras aplicar configuración
        new_resolution = str(CONFIG.get("resolution", ""))
        new_fps = str(CONFIG.get("fps", ""))
        new_bitrate = str(CONFIG.get("bitrate", ""))
        new_mic = str(CONFIG.get("mic", ""))

        # Si hay cambios en resolución, fps, bitrate o micrófono, reiniciar hilo de grabación
        if todo or (old_resolution != new_resolution) or (old_fps != new_fps) or (old_bitrate != new_bitrate) or (old_mic != new_mic):
            logger.info("🔁 Cambios críticos en config detectados; reiniciando hilo de grabación.")
            try:
                restart_rec_thread()
            except Exception as e:
                logger.error("❌ Error reiniciando hilo rec: %s", e)

ESTIMADO_MB_POR_MINUTO = 370
minutos_restantes = 0

def minutos_disponibles(path="/home/pi/Unicam/videos"):
    # Obtiene espacio libre en MB
    total, usado, libre = shutil.disk_usage(path)
    libre_mb = libre / (1024 * 1024)
    # Calcula minutos disponibles
    return int(libre_mb / ESTIMADO_MB_POR_MINUTO)