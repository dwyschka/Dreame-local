"""Lokale Kamera-Steuerung fuer Dreame-Roboter (z. B. L20 Ultra).

Bietet zwei Modi:
1. 100 % Offline (ohne Cloud, ohne Internet, ohne Root):
   - GET  /api/camera/snapshot.jpg  (Einzelbild via TAKE_PHOTO + lokaler OSS-Upload + AES-256-CBC-Entschluesselung)
   - GET  /api/camera/mjpeg?fps=2   (100 % offline Live-MJPEG-Stream fuer Browser/HA/Frigate)
   - POST /api/camera/record/start  ({"offline": true} oder automatischer Fallback bei fehlendem Internet -> lokale H.264-MP4)
2. Hybrid Live-Video (H.264, 30 fps, Video 100 % lokal im LAN):
   - POST /api/camera/start / stop  (lokale Freischaltung + Aliyun Start-Trigger + RTMP-0x04-Decrypt-Shim -> MediaMTX)
   - POST /api/camera/mtx-auth      (On-Demand-Hook fuer MediaMTX + automatischer Offline-RTMP-Fallback)
   - POST /api/camera/record/start / stop + GET /api/camera/recordings (lokale MP4-Aufnahme)
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any
from urllib import request as urlrequest

from aiohttp import web
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import i18n
from camera_hybrid import AliyunStreamTrigger, RtmpDecryptServer
from paths import safe_path

log = logging.getLogger("camera")

SIID = 10001
AIID_STREAM_VIDEO = 1      # operation start/stop, keep_alive (piid 6), take_photo (piid 5)
AIID_STREAM_PROPERTY = 3   # piid 9: {"value":"101","session":..}
AIID_STREAM_CODE = 4       # piid 1100 Session, piid 1102 Verify-Code
PIID_VIDEO = 1
PIID_TAKE_PHOTO = 5
PIID_KEEP_ALIVE = 6
PIID_PROPERTY = 9
PIID_SESSION = 1100
PIID_VERIFY = 1102

# Statischer Firmware-IV fuer AES-256-CBC verschluesselte Kamera-/Hindernis-JPEGs
PHOTO_AES_IV = b"aebf8c52e26a4767"


def decrypt_obstacle_photo(raw: bytes, key_str: str) -> bytes:
    """Entschluesselt ein per oss_upload_url hochgeladenes AES-256-CBC-JPEG.

    Schluesselableitung der Dreame-Firmware:
        key = md5(key_str).hexdigest().encode("ascii")   # 32 Bytes = AES-256
        iv  = b"aebf8c52e26a4767"                        # 16 Bytes, statisch
    """
    if not key_str or raw[:3] == b"\xff\xd8\xff" or len(raw) < 16 or len(raw) % 16 != 0:
        return raw
    k = hashlib.md5(key_str.encode("utf-8")).hexdigest().encode("ascii")
    dec = Cipher(algorithms.AES(k), modes.CBC(PHOTO_AES_IV)).decryptor()
    pt = dec.update(raw) + dec.finalize()
    pad = pt[-1]
    if 1 <= pad <= 16 and pt[-pad:] == bytes([pad]) * pad:
        pt = pt[:-pad]
    return pt if pt[:3] == b"\xff\xd8\xff" else raw


def handle_obstacle_upload(device: Any, target: Path, name: str, max_keep: int = 30) -> int:
    """Nachbearbeitung fuer hochgeladene Hindernis-/Kamera-JPEGs (obstacles/*.jpg).

    - Entschluesselt die Datei in-place mit dem bei oss_upload_url gemerkten Key.
    - Benachrichtigt wartende Snapshot-/MJPEG-Anfragen (device.photo_waiters).
    - Haelt maximal ``max_keep`` temporaere JPEGs im Upload-Ordner.
    """
    safe_name = name.split("/")[-1]
    key_str = getattr(device, "photo_keys", {}).pop(safe_name, "")
    raw_bytes = target.read_bytes()
    dec_bytes = decrypt_obstacle_photo(raw_bytes, key_str)
    if dec_bytes is not raw_bytes:
        target.write_bytes(dec_bytes)
    size = len(dec_bytes)

    waiters = getattr(device, "photo_waiters", None)
    if waiters:
        for fut in list(waiters):
            if not fut.done():
                fut.set_result((safe_name, dec_bytes))
        waiters.clear()

    if max_keep > 0:
        try:
            jpgs = sorted(target.parent.glob("*.jpg"), key=lambda x: x.stat().st_mtime, reverse=True)
            for old_f in jpgs[max_keep:]:
                old_f.unlink(missing_ok=True)
        except OSError:
            pass
    return size


def resolve_verify_oldcode(pin: str = "", oldcode: str = "") -> str:
    """Gibt den SHA-256-Hash des Video-PINs zurueck (direkter Hash hat Vorrang)."""
    cleaned_code = (oldcode or "").strip()
    if cleaned_code:
        return cleaned_code
    cleaned_pin = (pin or "").strip()
    if cleaned_pin:
        return hashlib.sha256(cleaned_pin.encode("utf-8")).hexdigest()
    return ""


def _read_env_file(path: str) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path or not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None or value == "":
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _ok(res: Any) -> bool:
    for item in res if isinstance(res, list) else [res]:
        if isinstance(item, dict) and item.get("code") not in (0, None):
            return False
    return True


class CameraController:
    """Kapselt Lifecycle (optionaler RTMP-Shim) und Zustand der Kamera-Endpunkte."""

    def __init__(self, shim: RtmpDecryptServer, rtmp_enabled: bool) -> None:
        self.shim = shim
        self.rtmp_enabled = rtmp_enabled

    def start(self) -> None:
        if self.rtmp_enabled:
            self.shim.start()

    def stop(self) -> None:
        self.shim.stop()


def register_camera(
    app: web.Application,
    device: Any,
    data_dir: Path | str | None = None,
    opts: dict[str, Any] | None = None,
) -> CameraController:
    cfg = opts or {}
    language = cfg.get("ui_language")
    base_dir = Path(str(data_dir)) if data_dir else Path("/data")
    photos_dir = base_dir / "photos"

    def _opt(key: str, env_key: str, file_env: dict[str, str], default: str = "") -> str:
        val = cfg.get(key)
        if val is not None and str(val).strip() != "":
            return str(val).strip()
        env_val = os.environ.get(env_key, "").strip()
        if env_val:
            return env_val
        file_val = file_env.get(env_key, "").strip()
        if file_val:
            return file_val
        return default

    cred_file_opt = str(
        cfg.get("camera_cred_file")
        or os.environ.get("CAMERA_CRED_FILE")
        or (base_dir / "camera_credentials.env")
    )
    file_env = _read_env_file(cred_file_opt)

    device_name = _opt("device_name", "DEVICE_NAME", file_env, "Dreame")
    lan_ip = _opt("lan_ip", "LAN_IP", file_env, "127.0.0.1")
    web_port = int(_opt("web_port", "WEB_PORT", file_env, "8099"))
    region = _opt("region", "REGION", file_env, getattr(device, "region", "eu") or "eu")
    mtx_host = _opt("mtx_host", "MTX_HOST", file_env, "mediamtx")
    mtx_api_host = _opt("mtx_api_host", "MTX_API_HOST", file_env, mtx_host)
    mtx_rtsp_port = int(_opt("mtx_rtsp_port", "MTX_RTSP_PORT", file_env, "8554"))
    mtx_hls_port = int(_opt("mtx_hls_port", "MTX_HLS_PORT", file_env, "8888"))
    shim_port = int(
        _opt("camera_rtmp_port", "CAMERA_RTMP_PORT", file_env, "")
        or os.environ.get("SHIM_PORT", "8600")
    )
    stream_path = _opt("mtx_path", "MTX_PATH", file_env, "vacuum")
    keepalive_interval = float(_opt("camera_keepalive_s", "CAMERA_KEEPALIVE_S", file_env, "5"))
    max_stream_duration = float(_opt("camera_max_duration_s", "CAMERA_MAX_DURATION_S", file_env, "0"))
    idle_stop_s = float(_opt("camera_idle_stop_s", "CAMERA_IDLE_STOP_S", file_env, "60"))

    # RTMP-Shim ist opt-in (damit Nutzer ohne Kamera/MediaMTX keinen Port 8600 binden).
    # Wird automatisch aktiviert, wenn camera_rtmp=true gesetzt ist oder MTX_HOST/SHIM_PORT
    # explizit konfiguriert wurden.
    rtmp_opt = cfg.get("camera_rtmp")
    if rtmp_opt is not None and str(rtmp_opt) != "":
        rtmp_enabled = _as_bool(rtmp_opt, default=False)
    elif os.environ.get("CAMERA_RTMP"):
        rtmp_enabled = _as_bool(os.environ.get("CAMERA_RTMP"), default=False)
    else:
        rtmp_enabled = bool(
            os.environ.get("MTX_HOST")
            or os.environ.get("SHIM_PORT")
            or cfg.get("mtx_host")
        )

    recordings_dir = base_dir / "recordings" / stream_path

    rtsp_url = f"rtsp://{lan_ip}:{mtx_rtsp_port}/{stream_path}"
    hls_url = f"http://{lan_ip}:{mtx_hls_port}/{stream_path}/index.m3u8"
    mtx_api_base = f"http://{mtx_api_host}:9997"
    mtx_api = f"{mtx_api_base}/v3/paths/get/{stream_path}"

    verify_oldcode = resolve_verify_oldcode(
        pin=_opt("camera_pin", "CAMERA_PIN", file_env, ""),
        oldcode=_opt("camera_oldcode", "CAMERA_OLDCODE", file_env, ""),
    )
    default_channel = _opt("camera_channel", "CAMERA_CHANNEL", file_env, "")
    area = _opt("camera_area", "CAMERA_AREA", file_env, "4")

    trigger = AliyunStreamTrigger(
        cred_file=cred_file_opt,
        user=_opt("camera_dreame_user", "CAMERA_DREAME_USER", file_env, ""),
        password=_opt("camera_dreame_pass", "CAMERA_DREAME_PASS", file_env, ""),
        region=region,
    )
    shim = RtmpDecryptServer(
        listen_port=shim_port,
        mtx_host=mtx_host,
        mtx_port=1935,
        stream_path=stream_path,
    )

    if not hasattr(device, "photo_waiters"):
        device.photo_waiters = []

    state: dict[str, Any] = {
        "session": None,
        "keepalive_task": None,
        "started_at": 0.0,
        "photo_session": None,
        "photo_session_ts": 0.0,
        "photo_lock": asyncio.Lock(),
        "last_jpg": b"",
        "last_jpg_name": "",
        "last_jpg_ts": 0.0,
        "recording": False,
        "rec_mode": None,  # "hybrid" | "offline" | None
        "offline_rec_stop": None,
        "offline_rec_task": None,
        "offline_rec_file": None,
        "start_lock": asyncio.Lock(),
        "offline_rtmp_stop": None,
        "offline_rtmp_task": None,
        "last_reader_ts": 0.0,
        "idle_task": None,
        "last_ondemand_fail": 0.0,
    }

    def _mtx_status() -> dict[str, Any]:
        if not rtmp_enabled:
            return {"ready": False, "disabled": True}
        try:
            with urlrequest.urlopen(mtx_api, timeout=3) as r:  # noqa: S310
                d = json.loads(r.read().decode("utf-8", "replace"))
            return {
                "ready": bool(d.get("ready")),
                "tracks": d.get("tracks", []),
                "bytesReceived": d.get("bytesReceived", 0),
                "readers": len(d.get("readers") or []),
            }
        except Exception as exc:
            return {"ready": False, "error": str(exc)}

    async def _mtx_status_async() -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, _mtx_status)

    def _mtx_set_record(enabled: bool) -> dict[str, Any]:
        url = f"{mtx_api_base}/v3/config/paths/patch/{stream_path}"
        body = json.dumps({"record": bool(enabled)}).encode()
        req = urlrequest.Request(url, data=body, headers={"Content-Type": "application/json"}, method="PATCH")
        with urlrequest.urlopen(req, timeout=4) as r:  # noqa: S310
            txt = r.read().decode("utf-8", "replace")
        return {"ok": True, "record": bool(enabled), "raw": txt}

    async def _mtx_set_record_async(enabled: bool) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, _mtx_set_record, enabled)

    async def _stop_keepalive() -> None:
        task = state.get("keepalive_task")
        state["keepalive_task"] = None
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _keepalive_loop(session: str) -> None:
        t0 = time.time()
        try:
            while max_stream_duration <= 0 or (time.time() - t0 < max_stream_duration):
                await asyncio.sleep(keepalive_interval)
                try:
                    await device.raw_action(
                        SIID,
                        AIID_STREAM_VIDEO,
                        [{"piid": PIID_KEEP_ALIVE, "value": json.dumps({"operType": "keep_alive", "session": session})}],
                    )
                except Exception as exc:
                    log.warning("Kamera Keep-Alive fehlgeschlagen: %s", exc)
            log.info("Kamera Max-Dauer (%ds) erreicht -> automatischer Stopp", int(max_stream_duration))
            try:
                await device.raw_action(
                    SIID,
                    AIID_STREAM_VIDEO,
                    [{"piid": PIID_VIDEO, "value": json.dumps({"operType": "monitor", "operation": "stop", "session": session})}],
                )
            except Exception:
                pass
            shim.close_active()
        except asyncio.CancelledError:
            raise

    async def _ensure_photo_session(force: bool = False) -> str:
        now = time.time()
        if not force and state["photo_session"] and (now - state["photo_session_ts"] < 240):
            return str(state["photo_session"])
        if not verify_oldcode:
            raise RuntimeError("Kamera-PIN fehlt (camera_pin oder camera_oldcode konfigurieren)")
        sess = uuid.uuid4().hex
        await device.raw_action(SIID, AIID_STREAM_CODE, [{"piid": PIID_SESSION, "value": json.dumps({"session": sess})}])
        await device.raw_action(
            SIID,
            AIID_STREAM_CODE,
            [{"piid": PIID_VERIFY, "value": json.dumps({"oldcode": verify_oldcode, "lazymode": 0, "session": sess})}],
        )
        state["photo_session"] = sess
        state["photo_session_ts"] = now
        return sess

    async def _capture_offline_jpeg(timeout: float = 6.0, max_age: float = 0.0) -> tuple[str, bytes]:
        """100 % offline Kamera-Foto ueber dreame-local (TAKE_PHOTO + lokaler OSS-Upload)."""
        async with state["photo_lock"]:
            if max_age > 0 and state["last_jpg"] and (time.time() - state["last_jpg_ts"] < max_age):
                return str(state["last_jpg_name"]), bytes(state["last_jpg"])
            loop = asyncio.get_running_loop()
            for attempt in range(2):
                sess = await _ensure_photo_session(force=(attempt > 0))
                fut: asyncio.Future[tuple[str, bytes]] = loop.create_future()
                device.photo_waiters.append(fut)
                try:
                    res = await device.raw_action(
                        SIID, AIID_STREAM_VIDEO, [{"piid": PIID_TAKE_PHOTO, "value": json.dumps({"session": sess})}]
                    )
                    if not _ok(res):
                        if not fut.done():
                            fut.cancel()
                        if fut in device.photo_waiters:
                            device.photo_waiters.remove(fut)
                        if attempt == 0:
                            state["photo_session"] = None
                            continue
                        raise RuntimeError(f"TAKE_PHOTO abgelehnt: {res}")
                    name, jpg = await asyncio.wait_for(fut, timeout=timeout)
                    now = time.time()
                    state["photo_session_ts"] = now
                    state["last_jpg"] = jpg
                    state["last_jpg_name"] = name
                    state["last_jpg_ts"] = now
                    return name, jpg
                except asyncio.TimeoutError:
                    if fut in device.photo_waiters:
                        device.photo_waiters.remove(fut)
                    if attempt == 0:
                        state["photo_session"] = None
                        continue
                    raise RuntimeError("Timeout beim lokalen Foto-Upload")
        raise RuntimeError("Foto-Aufnahme fehlgeschlagen")

    async def _offline_record_loop(out_path: Path, fps: float, stop_ev: asyncio.Event) -> None:
        interval = 1.0 / fps
        frames = 0
        out_path.parent.mkdir(parents=True, exist_ok=True)
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "-framerate",
            f"{fps:.2f}",
            "-i",
            "pipe:0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(out_path),
            stdin=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        log.info("Offline-MP4-Aufnahme gestartet: %s (%.1f fps)", out_path.name, fps)
        try:
            while not stop_ev.is_set():
                t0 = time.time()
                try:
                    _name, jpg = await _capture_offline_jpeg(timeout=5.0, max_age=interval * 0.6)
                    if proc.stdin is None or proc.returncode is not None:
                        break
                    proc.stdin.write(jpg)
                    await proc.stdin.drain()
                    frames += 1
                except Exception as exc:
                    log.warning("Offline-Aufnahme Frame-Fehler: %s", exc)
                    await asyncio.sleep(0.5)
                    continue
                rem = interval - (time.time() - t0)
                if rem > 0:
                    try:
                        await asyncio.wait_for(stop_ev.wait(), timeout=rem)
                    except asyncio.TimeoutError:
                        pass
        finally:
            if proc.stdin and not proc.stdin.is_closing():
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            try:
                _out, err = await asyncio.wait_for(proc.communicate(), timeout=15.0)
                if proc.returncode not in (0, None):
                    log.warning(
                        "Offline-MP4 ffmpeg rc=%s: %s",
                        proc.returncode,
                        (err or b"").decode("utf-8", "replace").strip(),
                    )
            except Exception as exc:
                log.warning("Offline-MP4 Finalisierung fehlgeschlagen: %s", exc)
                try:
                    proc.kill()
                except Exception:
                    pass
            if frames == 0 and out_path.exists():
                try:
                    out_path.unlink()
                except OSError:
                    pass
            log.info("Offline-MP4-Aufnahme beendet: %s (%d Frames)", out_path.name, frames)

    async def _start_offline_recording(fps: float = 2.0) -> str:
        if not shutil.which("ffmpeg"):
            raise RuntimeError("ffmpeg ist nicht installiert (fuer lokale MP4-Aufnahme erforderlich)")
        recordings_dir.mkdir(parents=True, exist_ok=True)
        out_name = f"offline_{time.strftime('%Y-%m-%d_%H-%M-%S')}.mp4"
        out_path = recordings_dir / out_name
        stop_ev = asyncio.Event()
        state["offline_rec_stop"] = stop_ev
        state["offline_rec_file"] = out_name
        state["offline_rec_task"] = asyncio.create_task(_offline_record_loop(out_path, fps, stop_ev))
        state["recording"] = True
        state["rec_mode"] = "offline"
        return out_name

    async def _stop_any_recording() -> dict[str, Any]:
        mode = state.get("rec_mode")
        fname = state.get("offline_rec_file")
        if state.get("offline_rec_stop") is not None:
            state["offline_rec_stop"].set()
        task = state.get("offline_rec_task")
        if task and not task.done():
            try:
                await asyncio.wait_for(task, timeout=20.0)
            except Exception as exc:
                log.warning("Offline-Aufnahme Stopp-Timeout: %s", exc)
                task.cancel()
        state["offline_rec_stop"] = None
        state["offline_rec_task"] = None
        state["offline_rec_file"] = None
        mtx_res = None
        if mode == "hybrid" or (state["recording"] and rtmp_enabled):
            try:
                mtx_res = await _mtx_set_record_async(False)
            except Exception:
                pass
        state["recording"] = False
        state["rec_mode"] = None
        return {"ok": True, "recording": False, "mode": mode, "file": fname, "mediamtx": mtx_res}

    async def _stop_offline_rtmp() -> None:
        ev = state.get("offline_rtmp_stop")
        if ev is not None:
            ev.set()
        task = state.get("offline_rtmp_task")
        state["offline_rtmp_stop"] = None
        state["offline_rtmp_task"] = None
        if task and not task.done():
            try:
                await asyncio.wait_for(task, timeout=5.0)
            except Exception:
                task.cancel()

    async def _offline_rtmp_loop(fps: float, stop_ev: asyncio.Event) -> None:
        """100 % Offline-Fallback: schiebt entschluesselte TAKE_PHOTO-Frames als H.264-RTMP in MediaMTX."""
        interval = 1.0 / fps
        rtmp_url = f"rtmp://{mtx_host}:1935/{stream_path}"
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-re",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "-framerate",
            f"{fps:.2f}",
            "-i",
            "pipe:0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-tune",
            "zerolatency",
            "-pix_fmt",
            "yuv420p",
            "-g",
            str(max(2, int(fps * 2))),
            "-f",
            "flv",
            rtmp_url,
            stdin=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        log.info("100%% Offline-RTMP-Fallback nach MediaMTX gestartet (%.1f fps)", fps)
        try:
            while not stop_ev.is_set():
                t0 = time.time()
                try:
                    _name, jpg = await _capture_offline_jpeg(timeout=5.0, max_age=interval * 0.6)
                    if proc.stdin is None or proc.returncode is not None:
                        break
                    proc.stdin.write(jpg)
                    await proc.stdin.drain()
                except Exception as exc:
                    log.warning("Offline-RTMP Frame-Fehler: %s", exc)
                    await asyncio.sleep(1.0)
                    continue
                rem = interval - (time.time() - t0)
                if rem > 0:
                    try:
                        await asyncio.wait_for(stop_ev.wait(), timeout=rem)
                    except asyncio.TimeoutError:
                        pass
        finally:
            if proc.stdin and not proc.stdin.is_closing():
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            log.info("100%% Offline-RTMP-Fallback beendet")

    async def _start_offline_rtmp(fps: float = 1.0) -> None:
        if not shutil.which("ffmpeg"):
            raise RuntimeError("ffmpeg ist nicht installiert (fuer Offline-RTMP-Fallback erforderlich)")
        await _stop_offline_rtmp()
        stop_ev = asyncio.Event()
        state["offline_rtmp_stop"] = stop_ev
        state["offline_rtmp_task"] = asyncio.create_task(_offline_rtmp_loop(fps, stop_ev))
        for _ in range(15):
            if (await _mtx_status_async()).get("ready"):
                break
            await asyncio.sleep(0.3)

    async def _ensure_idle_watchdog() -> None:
        task = state.get("idle_task")
        if task and not task.done():
            return

        async def _watch() -> None:
            if idle_stop_s <= 0:
                return
            try:
                while True:
                    await asyncio.sleep(15.0)
                    mtx = await _mtx_status_async()
                    keep_alive = state.get("keepalive_task")
                    off_rtmp = state.get("offline_rtmp_task")
                    active = (
                        mtx.get("ready")
                        or (keep_alive and not keep_alive.done())
                        or (off_rtmp and not off_rtmp.done())
                    )
                    if not active:
                        continue
                    if mtx.get("readers", 0) > 0 or state["recording"]:
                        state["last_reader_ts"] = time.time()
                        continue
                    if time.time() - state["last_reader_ts"] >= idle_stop_s:
                        log.info("Kein Stream-Reader seit %ds -> Kamera automatisch gestoppt", int(idle_stop_s))
                        await _stop_keepalive()
                        await _stop_offline_rtmp()
                        sess = state.get("session")
                        state["session"] = None
                        shim.close_active()
                        if sess:
                            try:
                                await device.raw_action(
                                    SIID,
                                    AIID_STREAM_VIDEO,
                                    [{"piid": PIID_VIDEO, "value": json.dumps({"operType": "monitor", "operation": "stop", "session": sess})}],
                                )
                            except Exception:
                                pass
            except asyncio.CancelledError:
                pass

        state["idle_task"] = asyncio.create_task(_watch())

    async def _ensure_stream_on_demand() -> None:
        """Startet Hybrid-30fps-Stream (oder 100%-Offline-RTMP-Fallback bei Internetausfall) im Hintergrund."""
        state["last_reader_ts"] = time.time()
        await _ensure_idle_watchdog()
        if time.time() - state["last_ondemand_fail"] < 8.0:
            return
        if state["start_lock"].locked():
            return
        async with state["start_lock"]:
            if (await _mtx_status_async()).get("ready"):
                return
            if not getattr(device, "online", True):
                state["last_ondemand_fail"] = time.time()
                return
            try:
                await _stop_offline_rtmp()
                await _start_hybrid_stream(uuid.uuid4().hex, default_channel, wait_ready=True)
                if (await _mtx_status_async()).get("ready"):
                    state["last_reader_ts"] = time.time()
                    return
            except Exception as exc:
                msg = str(exc)
                if "nicht verbunden" in msg:
                    state["last_ondemand_fail"] = time.time()
                    return
                log.warning("On-Demand Hybrid-Start fehlgeschlagen (%s) -> 100%% Offline-RTMP-Fallback", exc)
            try:
                await _start_offline_rtmp(fps=1.0)
                state["last_reader_ts"] = time.time()
            except Exception as exc:
                state["last_ondemand_fail"] = time.time()
                log.warning("On-Demand Offline-Fallback fehlgeschlagen: %s", exc)

    async def _run_start_sequence(session: str, channel: str) -> dict[str, Any]:
        if not verify_oldcode:
            raise RuntimeError("Kamera-PIN fehlt (camera_pin oder camera_oldcode konfigurieren)")
        steps: dict[str, Any] = {}
        steps["session"] = await device.raw_action(
            SIID, AIID_STREAM_CODE, [{"piid": PIID_SESSION, "value": json.dumps({"session": session})}]
        )
        steps["verify"] = await device.raw_action(
            SIID,
            AIID_STREAM_CODE,
            [{"piid": PIID_VERIFY, "value": json.dumps({"oldcode": verify_oldcode, "lazymode": 0, "session": session})}],
        )
        steps["property"] = await device.raw_action(
            SIID, AIID_STREAM_PROPERTY, [{"piid": PIID_PROPERTY, "value": json.dumps({"value": "101", "session": session})}]
        )
        r4 = await device.raw_action(
            SIID,
            AIID_STREAM_VIDEO,
            [
                {
                    "piid": PIID_VIDEO,
                    "value": json.dumps(
                        {
                            "token": "alify",
                            "channelId": channel,
                            "area": area,
                            "operType": "monitor",
                            "operation": "start",
                            "session": session,
                        }
                    ),
                }
            ],
        )
        steps["start"] = r4
        key = None
        for item in r4 if isinstance(r4, list) else [r4]:
            if isinstance(item, dict):
                for out in item.get("out", []):
                    if out.get("piid") == PIID_VIDEO:
                        key = out.get("value")
        return {"encryptionKey": key, "steps": steps}

    async def _start_hybrid_stream(
        session: str, channel: str, skip_cloud: bool = False, wait_ready: bool = True
    ) -> dict[str, Any]:
        await _stop_keepalive()
        await _stop_offline_rtmp()
        state["last_reader_ts"] = time.time()
        await _ensure_idle_watchdog()
        out = await _run_start_sequence(session, channel)
        cloud_info: dict[str, Any] = {}
        if not skip_cloud:
            loop = asyncio.get_running_loop()
            qres = await loop.run_in_executor(None, trigger.trigger_stream, channel)
            shim.set_key(qres.get("key"), qres.get("iv"))
            cloud_info = {"triggered": True, "hasKey": bool(qres.get("key"))}

        state["session"] = session
        state["started_at"] = time.time()
        state["keepalive_task"] = asyncio.create_task(_keepalive_loop(session))

        mtx = await _mtx_status_async()
        if wait_ready and not skip_cloud:
            for _ in range(15):
                mtx = await _mtx_status_async()
                if mtx.get("ready"):
                    break
                await asyncio.sleep(0.4)

        return {
            "ok": out["encryptionKey"] is not None,
            "session": session,
            "channelId": channel,
            "rtsp": rtsp_url,
            "hls": hls_url,
            "mediamtx": mtx,
            "shim": shim.stats(),
            "cloud": cloud_info,
        }

    async def camera_start(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        session = str(body.get("session") or uuid.uuid4().hex)
        channel = str(body.get("channelId") or default_channel)
        skip_cloud = bool(body.get("local_only", False))
        wait_ready = bool(body.get("wait", True))
        force = bool(body.get("force", False))
        task = state.get("keepalive_task")
        mtx = await _mtx_status_async()
        if not force and mtx.get("ready") and task and not task.done():
            return web.json_response(
                {
                    "ok": True,
                    "already_running": True,
                    "session": state.get("session"),
                    "channelId": channel,
                    "rtsp": rtsp_url,
                    "hls": hls_url,
                    "mediamtx": mtx,
                    "shim": shim.stats(),
                }
            )
        try:
            res = await _start_hybrid_stream(session, channel, skip_cloud=skip_cloud, wait_ready=wait_ready)
            return web.json_response(res)
        except Exception as exc:
            log.warning("camera_start fehlgeschlagen: %s", exc)
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def camera_stop(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        if bool(body.get("if_idle", False)):
            await asyncio.sleep(2.0)
            mtx_now = await _mtx_status_async()
            if state["recording"] or mtx_now.get("readers", 0) > 0:
                return web.json_response(
                    {"ok": True, "skipped": True, "reason": "active_reader_or_recording", "mediamtx": mtx_now}
                )
        session = str(body.get("session") or state.get("session") or uuid.uuid4().hex)
        await _stop_keepalive()
        await _stop_offline_rtmp()
        state["session"] = None
        if state["recording"]:
            await _stop_any_recording()
        shim.close_active()
        try:
            res = await device.raw_action(
                SIID,
                AIID_STREAM_VIDEO,
                [{"piid": PIID_VIDEO, "value": json.dumps({"operType": "monitor", "operation": "stop", "session": session})}],
            )
            return web.json_response({"ok": _ok(res), "result": res, "mediamtx": await _mtx_status_async()})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def camera_snapshot(request: web.Request) -> web.Response:
        """100 % offline Einzelbild (image/jpeg)."""
        save = request.query.get("save") in ("1", "true", "yes")
        try:
            name, jpg = await _capture_offline_jpeg()
            if save:
                photos_dir.mkdir(parents=True, exist_ok=True)
                target = safe_path(photos_dir, Path(name).name)
                if target is not None:
                    target.write_bytes(jpg)
            return web.Response(
                body=jpg,
                content_type="image/jpeg",
                headers={
                    "Cache-Control": "no-store, no-cache, must-revalidate",
                    "X-Photo-Filename": name,
                },
            )
        except Exception as exc:
            log.warning("Offline-Snapshot fehlgeschlagen: %s", exc)
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def camera_mjpeg(request: web.Request) -> web.StreamResponse:
        """100 % offline MJPEG-Stream (multipart/x-mixed-replace) fuer Browser, HA und Frigate."""
        try:
            fps = float(request.query.get("fps", "2"))
        except ValueError:
            fps = 2.0
        fps = max(0.2, min(5.0, fps))
        interval = 1.0 / fps

        resp = web.StreamResponse(
            status=200,
            reason="OK",
            headers={
                "Content-Type": "multipart/x-mixed-replace; boundary=frame",
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "Pragma": "no-cache",
            },
        )
        await resp.prepare(request)
        log.info("Offline-MJPEG-Client verbunden (%.1f fps)", fps)
        try:
            while True:
                t0 = time.time()
                try:
                    _name, jpg = await _capture_offline_jpeg(timeout=5.0, max_age=interval * 0.6)
                except Exception as exc:
                    log.warning("Offline-MJPEG Frame-Fehler: %s", exc)
                    await asyncio.sleep(1.0)
                    continue
                header = (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    + f"Content-Length: {len(jpg)}\r\n\r\n".encode("ascii")
                )
                await resp.write(header + jpg + b"\r\n")
                dt = time.time() - t0
                if dt < interval:
                    await asyncio.sleep(interval - dt)
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            log.info("Offline-MJPEG-Client getrennt")
        return resp

    async def camera_record_start(request: web.Request) -> web.Response:
        """Startet lokale MP4-Aufnahme (Hybrid 30 fps via MediaMTX oder 100 % offline via ffmpeg)."""
        try:
            body = await request.json()
        except Exception:
            body = {}
        want_offline = bool(body.get("offline", False)) or not rtmp_enabled
        try:
            fps = max(0.5, min(5.0, float(body.get("fps", 2.0))))
        except (TypeError, ValueError):
            fps = 2.0

        if state["recording"]:
            return web.json_response(
                {"ok": True, "recording": True, "mode": state["rec_mode"], "file": state["offline_rec_file"]}
            )

        if not want_offline:
            mtx = await _mtx_status_async()
            if not mtx.get("ready"):
                try:
                    await _start_hybrid_stream(uuid.uuid4().hex, default_channel)
                    mtx = await _mtx_status_async()
                except Exception as exc:
                    log.warning(
                        "Hybrid-Start fuer Aufnahme fehlgeschlagen (%s) -> Fallback auf 100%% Offline-Aufnahme",
                        exc,
                    )
            if mtx.get("ready"):
                try:
                    res = await _mtx_set_record_async(True)
                    state["recording"] = True
                    state["rec_mode"] = "hybrid"
                    return web.json_response({"ok": True, "recording": True, "mode": "hybrid", "mediamtx": res})
                except Exception as exc:
                    log.warning("MediaMTX-Record fehlgeschlagen (%s) -> Fallback auf 100%% Offline-Aufnahme", exc)

        try:
            fname = await _start_offline_recording(fps=fps)
            return web.json_response({"ok": True, "recording": True, "mode": "offline", "file": fname, "fps": fps})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def camera_record_stop(_request: web.Request) -> web.Response:
        try:
            res = await _stop_any_recording()
            return web.json_response(res)
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def camera_recordings(_request: web.Request) -> web.Response:
        videos = []
        if recordings_dir.is_dir():
            for f in sorted(recordings_dir.glob("*.mp4"), key=lambda x: x.stat().st_mtime, reverse=True)[:30]:
                st = f.stat()
                videos.append(
                    {"name": f.name, "size": st.st_size, "mtime": int(st.st_mtime), "url": f"api/camera/recordings/{f.name}"}
                )
        photos = []
        if photos_dir.is_dir():
            for f in sorted(photos_dir.glob("*.jpg"), key=lambda x: x.stat().st_mtime, reverse=True)[:30]:
                st = f.stat()
                photos.append(
                    {"name": f.name, "size": st.st_size, "mtime": int(st.st_mtime), "url": f"api/camera/photos/{f.name}"}
                )
        return web.json_response(
            {"ok": True, "recording": state["recording"], "rec_mode": state["rec_mode"], "videos": videos, "photos": photos}
        )

    async def camera_recording_file(request: web.Request) -> web.StreamResponse:
        target = safe_path(recordings_dir, request.match_info["name"])
        if target is None or not target.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(target)

    async def camera_photo_file(request: web.Request) -> web.StreamResponse:
        target = safe_path(photos_dir, request.match_info["name"])
        if target is None or not target.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(target)

    async def camera_status(_request: web.Request) -> web.Response:
        task = state.get("keepalive_task")
        return web.json_response(
            {
                "ok": True,
                "configured": bool(verify_oldcode),
                "rtmp_enabled": rtmp_enabled,
                "mediamtx": await _mtx_status_async(),
                "shim": shim.stats(),
                "keepalive": bool(task and not task.done()),
                "recording": state["recording"],
                "rec_mode": state["rec_mode"],
                "rtsp": rtsp_url if rtmp_enabled else None,
                "hls": hls_url if rtmp_enabled else None,
                "mjpeg": f"http://{lan_ip}:{web_port}/api/camera/mjpeg?fps=2",
                "snapshot": f"http://{lan_ip}:{web_port}/api/camera/snapshot.jpg",
            }
        )

    async def camera_mtx_auth(request: web.Request) -> web.Response:
        """MediaMTX HTTP-Auth-Hook: antwortet sofort 200 OK und weckt Roboter-Kamera asynchron."""
        try:
            body = await request.json()
        except Exception:
            body = {}
        action = str(body.get("action") or "")
        path = str(body.get("path") or "")
        if action in ("read", "playback") and path == stream_path:
            state["last_reader_ts"] = time.time()
            off_task = state.get("offline_rtmp_task")
            stream_active = bool(shim.stats().get("connected")) or bool(off_task and not off_task.done())
            if not stream_active and not state["start_lock"].locked():
                asyncio.create_task(_ensure_stream_on_demand())
        return web.Response(status=200, text="ok")

    async def camera_view(_request: web.Request) -> web.Response:
        return web.Response(text=i18n.render(_VIEWER_HTML, language).replace("{TITLE}", device_name), content_type="text/html")

    app.add_routes(
        [
            web.post("/api/camera/start", camera_start),
            web.post("/api/camera/stop", camera_stop),
            web.get("/api/camera/status", camera_status),
            web.post("/api/camera/mtx-auth", camera_mtx_auth),
            web.get("/api/camera/snapshot.jpg", camera_snapshot),
            web.get("/api/camera/mjpeg", camera_mjpeg),
            web.post("/api/camera/record/start", camera_record_start),
            web.post("/api/camera/record/stop", camera_record_stop),
            web.get("/api/camera/recordings", camera_recordings),
            web.get("/api/camera/recordings/{name}", camera_recording_file),
            web.get("/api/camera/photos/{name}", camera_photo_file),
            web.get("/camera", camera_view),
            web.get("/camera/", camera_view),
        ]
    )
    log.info(
        "Kamera-Endpunkte registriert: /camera, /api/camera/* (RTMP-Shim %s)",
        f"aktiv auf :{shim_port}" if rtmp_enabled else "aus (nur 100 % Offline-Foto/MJPEG)",
    )
    return CameraController(shim=shim, rtmp_enabled=rtmp_enabled)


_VIEWER_HTML = """<!doctype html><html lang="{{lang}}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{TITLE} – {{camera}}</title>
<style>body{font-family:system-ui,sans-serif;margin:0;background:#111;color:#eee}
header{padding:12px 16px;background:#1b1b1b;font-weight:600;display:flex;justify-content:space-between;align-items:center}
header a{font-size:13px;font-weight:400}
main{padding:16px;max-width:864px;margin:auto}
.stage{position:relative;width:100%;aspect-ratio:16/9;background:#000;border-radius:8px;overflow:hidden}
video,img.feed{width:100%;height:100%;object-fit:contain;display:block}
.hidden{display:none!important}
.bar{margin:12px 0;display:flex;gap:8px;flex-wrap:wrap}
button{font-size:14px;padding:9px 14px;border:0;border-radius:6px;background:#2d6;color:#042;font-weight:600;cursor:pointer}
button.stop{background:#e55;color:#fff}
button.sec{background:#333;color:#eee}
button.rec{background:#d97706;color:#fff}
.meta{font-size:13px;color:#aaa;line-height:1.6}
.list{margin-top:14px;font-size:13px}
.list a{color:#6cf;display:block;padding:3px 0}
a{color:#6cf}</style></head><body>
<header><span>{TITLE} — {{camera}}</span><a id="backLink" href="./">← {{back}}</a></header><main>
<div class="stage">
  <video id="v" controls autoplay muted playsinline></video>
  <img id="img" class="feed hidden" alt="">
</div>
<div class="bar">
  <button id="liveBtn" onclick="startLive()">{{live_start}}</button>
  <button class="stop" onclick="stopAll()">Stop</button>
  <button class="sec" onclick="startOffline()">{{offline_stream}}</button>
  <button class="sec" onclick="takePhoto()">{{photo}}</button>
  <button id="recBtn" class="rec" onclick="toggleRec()">{{record}}</button>
</div>
<div class="meta">
  <div id="state">{{ready}}</div>
  <div id="rtspRow">RTSP: <a id="rtsp"></a></div>
  <div>Offline-MJPEG: <a id="mjpeg"></a></div>
  <div>{{offline_photo}}: <a id="snap"></a></div>
</div>
<div class="list" id="files"></div>
<script async src="https://cdn.jsdelivr.net/npm/hls.js@1"></script>
<script>
const T=__I18N__;
const BASE=location.pathname.endsWith('/camera/')?'../':'';
document.getElementById('backLink').href=BASE||'./';
const v=document.getElementById('v'),img=document.getElementById('img'),st=document.getElementById('state'),recBtn=document.getElementById('recBtn'),files=document.getElementById('files');
let hls=null,isRec=false,mode='offline',lastBlobUrl=null;
function showVideo(){img.src='';img.classList.add('hidden');v.classList.remove('hidden')}
function showImg(url){if(hls){hls.destroy();hls=null}v.removeAttribute('src');v.load();v.classList.add('hidden');img.classList.remove('hidden');img.src=url}
function playHls(url){
  if(!url)return;
  showVideo();
  if(hls){hls.destroy();hls=null}
  if(typeof Hls!=='undefined'&&Hls.isSupported()){
    hls=new Hls({liveSyncDurationCount:2,liveMaxLatencyDurationCount:4,maxBufferLength:6,lowLatencyMode:false});
    hls.on(Hls.Events.ERROR,(ev,data)=>{
      if(data&&data.fatal){
        st.textContent=T.player_error+(data.details||data.type);
        if(data.type===Hls.ErrorTypes.NETWORK_ERROR)hls.startLoad();
        else if(data.type===Hls.ErrorTypes.MEDIA_ERROR)hls.recoverMediaError();
      }
    });
    hls.loadSource(url);hls.attachMedia(v);
    hls.on(Hls.Events.MANIFEST_PARSED,()=>{v.play().catch(()=>{});});
  }else if(v.canPlayType('application/vnd.apple.mpegurl')){
    v.src=url;v.play().catch(()=>{});
  }
}
async function startLive(){
  mode='live';
  st.textContent=T.starting_live;
  const r=await fetch(BASE+'api/camera/start',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
  const j=await r.json();
  if(j.ok&&j.mediamtx&&j.mediamtx.ready){st.textContent='Live';playHls(j.hls)}
  else if(j.ok){st.textContent=T.waiting_stream;setTimeout(()=>playHls(j.hls),1500)}
  else{st.textContent=T.error_prefix+(j.error||T.unknown)}
}
function startOffline(){
  mode='offline';
  st.textContent=T.offline_stream+' (2 fps)...';
  showImg(BASE+'api/camera/mjpeg?fps=2&t='+Date.now());
}
async function takePhoto(){
  st.textContent=T.taking_photo;
  try{
    const r=await fetch(BASE+'api/camera/snapshot.jpg?save=1&t='+Date.now());
    if(!r.ok)throw new Error('HTTP '+r.status);
    const blob=await r.blob();
    if(lastBlobUrl)URL.revokeObjectURL(lastBlobUrl);
    lastBlobUrl=URL.createObjectURL(blob);
    showImg(lastBlobUrl);
    st.textContent=T.photo_saved;
    loadFiles();
  }catch(e){st.textContent=T.photo_error+e.message}
}
async function toggleRec(){
  const ep=isRec?'api/camera/record/stop':'api/camera/record/start';
  const payload=isRec?{}:{offline:mode==='offline'};
  st.textContent=isRec?T.stopping_rec:T.starting_rec;
  const r=await fetch(BASE+ep,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  const j=await r.json();
  isRec=!!j.recording;
  recBtn.textContent=isRec?T.record_stop:T.record;
  st.textContent=isRec?(T.rec_running+(j.mode||'')+')'):T.rec_saved;
  if(!isRec)setTimeout(loadFiles,500);
}
async function stopAll(){
  if(hls){hls.destroy();hls=null}
  v.removeAttribute('src');v.load();img.src='';
  st.textContent=T.stopping;
  await fetch(BASE+'api/camera/stop',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
  isRec=false;recBtn.textContent=T.record;
  st.textContent=T.stopped;
  loadFiles();
}
async function loadFiles(){
  const r=await fetch(BASE+'api/camera/recordings');const j=await r.json();
  isRec=!!j.recording;recBtn.textContent=isRec?T.record_stop:T.record;
  let h='';
  if(j.videos&&j.videos.length){h+='<div>'+T.recordings+'</div>'+j.videos.slice(0,8).map(x=>`<a href="${BASE}${x.url}" target="_blank">${x.name} (${Math.round(x.size/1024)} KB)</a>`).join('')}
  if(j.photos&&j.photos.length){h+='<div style="margin-top:8px">'+T.photos+'</div>'+j.photos.slice(0,8).map(x=>`<a href="${BASE}${x.url}" target="_blank">${x.name} (${Math.round(x.size/1024)} KB)</a>`).join('')}
  files.innerHTML=h;
}
async function refresh(){
  const r=await fetch(BASE+'api/camera/status');const j=await r.json();
  document.getElementById('liveBtn').classList.toggle('hidden',!j.rtmp_enabled);
  document.getElementById('rtspRow').classList.toggle('hidden',!j.rtsp);
  if(j.rtsp){document.getElementById('rtsp').textContent=j.rtsp;document.getElementById('rtsp').href=j.rtsp;}
  document.getElementById('mjpeg').textContent=j.mjpeg;document.getElementById('mjpeg').href=j.mjpeg;
  document.getElementById('snap').textContent=j.snapshot;document.getElementById('snap').href=j.snapshot;
  if(!j.configured){st.textContent=T.pin_hint;}
  else{st.textContent=j.mediamtx&&j.mediamtx.ready?('Live ('+Math.round((j.mediamtx.bytesReceived||0)/1024)+' KB)'):T.ready;}
  if(j.rtmp_enabled&&j.mediamtx&&j.mediamtx.ready&&!hls&&!v.src){mode='live';playHls(j.hls)}
  loadFiles();
}
refresh();
</script></main></body></html>"""
