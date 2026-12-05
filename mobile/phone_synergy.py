# -*- coding: UTF-8 -*-
"""Phone-synergy utilities: ADB resolution, device prep, SNTP clock sync,
user alerts, and per-device instance locking.

Designed for real Android devices (especially Xiaomi/Redmi MIUI & HyperOS on
Windows) so the PC automation script and physical phone work together reliably.
Every hardware/network helper is best-effort and never crashes the core bot.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import platform
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Tuple

try:  # POSIX file lock
    import fcntl
except ImportError:  # pragma: no cover — Windows
    fcntl = None

try:  # Windows file lock
    import msvcrt
except ImportError:
    msvcrt = None

try:
    from mobile.logger import get_logger
    from mobile.proc_utils import run_captured
except ImportError:  # pragma: no cover
    from logger import get_logger  # type: ignore[no-redef]
    from proc_utils import run_captured  # type: ignore[no-redef]

logger = get_logger(__name__)

# Standard NTP epoch (1900-01-01) minus Unix epoch (1970-01-01) in seconds.
_NTP_EPOCH_DELTA = 2208988800
_DEFAULT_NTP_SERVERS: Tuple[str, ...] = (
    "ntp.aliyun.com",
    "ntp.tencent.com",
    "cn.pool.ntp.org",
)

_ANIMATION_SETTING_KEYS: Tuple[str, ...] = (
    "window_animation_scale",
    "transition_animation_scale",
    "animator_duration_scale",
)


# ---------------------------------------------------------------------------
# 1. Cross-platform ADB executable discovery
# ---------------------------------------------------------------------------


def resolve_adb_executable() -> Optional[str]:
    """Locate ``adb`` from PATH or common Windows/macOS/Linux SDK directories."""
    found = shutil.which("adb")
    if found:
        return found

    exe_name = "adb.exe" if os.name == "nt" else "adb"
    candidates = []
    for env_var in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        root = os.environ.get(env_var, "").strip()
        if root:
            candidates.append(Path(root) / "platform-tools" / exe_name)

    home = Path.home()
    candidates.extend(
        [
            home / "android-tools" / "platform-tools" / exe_name,
            home / "AppData" / "Local" / "Android" / "Sdk" / "platform-tools" / exe_name,
            home / "Android" / "Sdk" / "platform-tools" / exe_name,
            home / "Library" / "Android" / "sdk" / "platform-tools" / exe_name,
            Path("C:/platform-tools") / exe_name,
            Path("D:/platform-tools") / exe_name,
        ]
    )

    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def _run_adb(
    args: Sequence[str],
    *,
    serial: Optional[str] = None,
    timeout_s: float = 3.0,
) -> Optional[str]:
    """Run an adb command and return stripped stdout, or None on failure."""
    adb = resolve_adb_executable()
    if not adb:
        return None
    cmd = [adb]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(args)
    try:
        result = run_captured(cmd, timeout=timeout_s, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return (result.stdout or "").strip()


# ---------------------------------------------------------------------------
# 2. Phone profile detection + pre-run preparation (stay awake, disable anims)
# ---------------------------------------------------------------------------


def detect_phone_profile(serial: Optional[str] = None) -> Dict[str, str]:
    """Read lightweight device metadata for diagnostics and ROM compatibility."""
    profile: Dict[str, str] = {}
    props = {
        "brand": "ro.product.brand",
        "model": "ro.product.model",
        "android": "ro.build.version.release",
        "miui_version": "ro.miui.ui.version.name",
        "hyperos_version": "ro.mi.os.version.name",
        "adbinput": "persist.security.adbinput",
    }
    for key, prop in props.items():
        val = _run_adb(["shell", "getprop", prop], serial=serial, timeout_s=2.0)
        if val:
            profile[key] = val

    wm_size = _run_adb(["shell", "wm", "size"], serial=serial, timeout_s=2.0)
    if wm_size:
        for line in wm_size.splitlines():
            line = line.strip()
            if line.lower().startswith("physical size:"):
                profile["physical_size"] = line.split(":", 1)[1].strip()
            elif line.lower().startswith("override size:"):
                profile["override_size"] = line.split(":", 1)[1].strip()
    return profile


def is_miui_or_hyperos(serial: Optional[str] = None) -> bool:
    """Return True if the connected phone runs Xiaomi MIUI / HyperOS."""
    miui = _run_adb(
        ["shell", "getprop", "ro.miui.ui.version.name"],
        serial=serial,
        timeout_s=2.0,
    )
    if miui:
        return True
    hyperos = _run_adb(
        ["shell", "getprop", "ro.mi.os.version.name"],
        serial=serial,
        timeout_s=2.0,
    )
    return bool(hyperos)


def prepare_phone_for_grabbing(
    serial: Optional[str] = None,
    *,
    keep_awake: bool = True,
    disable_animations: bool = True,
) -> Dict[str, Any]:
    """Wake the phone, keep screen awake while plugged in, and disable animations.

    Returns a snapshot dict of original values so :func:`restore_phone_settings`
    can restore them cleanly when the bot exits.
    """
    snapshot: Dict[str, Any] = {
        "serial": serial,
        "stay_on_while_plugged_in": None,
        "animations": {},
    }
    if not resolve_adb_executable():
        return snapshot

    if keep_awake:
        orig_stay = _run_adb(
            ["shell", "settings", "get", "global", "stay_on_while_plugged_in"],
            serial=serial,
        )
        snapshot["stay_on_while_plugged_in"] = orig_stay
        # 7 = AC (1) | USB (2) | Wireless (4)
        _run_adb(
            ["shell", "settings", "put", "global", "stay_on_while_plugged_in", "7"],
            serial=serial,
        )
        _run_adb(["shell", "input", "keyevent", "KEYCODE_WAKEUP"], serial=serial)
        logger.info("手机预热：已唤醒屏幕并开启充电常亮（防开售前息屏）")

    if disable_animations:
        for key in _ANIMATION_SETTING_KEYS:
            orig_val = _run_adb(
                ["shell", "settings", "get", "global", key],
                serial=serial,
            )
            snapshot["animations"][key] = orig_val
            _run_adb(
                ["shell", "settings", "put", "global", key, "0"],
                serial=serial,
            )
        logger.info("手机预热：已临时关闭系统过渡动画（退出时自动恢复）")

    profile = detect_phone_profile(serial=serial)
    if profile.get("override_size") and profile.get("physical_size"):
        logger.info(
            "手机分辨率信息：物理 %s，当前生效 %s（坐标将按生效分辨率计算）",
            profile["physical_size"],
            profile["override_size"],
        )
    return snapshot


def restore_phone_settings(snapshot: Optional[Dict[str, Any]]) -> None:
    """Restore phone stay-on and animation settings captured before the run."""
    if not snapshot or not resolve_adb_executable():
        return
    serial = snapshot.get("serial")

    orig_stay = snapshot.get("stay_on_while_plugged_in")
    if orig_stay is not None and orig_stay != "null":
        _run_adb(
            [
                "shell",
                "settings",
                "put",
                "global",
                "stay_on_while_plugged_in",
                str(orig_stay),
            ],
            serial=serial,
        )

    for key, orig_val in (snapshot.get("animations") or {}).items():
        if orig_val is not None and orig_val != "null":
            _run_adb(
                ["shell", "settings", "put", "global", key, str(orig_val)],
                serial=serial,
            )


# ---------------------------------------------------------------------------
# 3. Pure-stdlib SNTP millisecond clock offset calibration
# ---------------------------------------------------------------------------


def _query_sntp_offset_ms(server: str, timeout_s: float = 1.5) -> Optional[float]:
    """Query a single NTP server (UDP/123) and return ``server_ms - local_ms``.

    Uses the standard NTP 4-timestamp formula:
        offset = ((T2 - T1) + (T3 - T4)) / 2
    where T1/T4 are local send/receive timestamps and T2/T3 are server
    receive/transmit timestamps.
    """
    # LI=0, VN=3, Mode=3 (client) => 0x1b, followed by 47 zero bytes.
    packet = b"\x1b" + b"\x00" * 47
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout_s)
    try:
        t1 = time.time()
        sock.sendto(packet, (server, 123))
        data, _ = sock.recvfrom(1024)
        t4 = time.time()
    except OSError:
        return None
    finally:
        with contextlib.suppress(OSError):
            sock.close()

    if len(data) < 48:
        return None

    # Unpack receive timestamp (bytes 32..39) and transmit timestamp (bytes 40..47)
    recv_sec, recv_frac, tx_sec, tx_frac = struct.unpack("!4I", data[32:48])
    if recv_sec == 0 or tx_sec == 0:
        return None

    t2 = (recv_sec - _NTP_EPOCH_DELTA) + (recv_frac / 2**32)
    t3 = (tx_sec - _NTP_EPOCH_DELTA) + (tx_frac / 2**32)
    offset_s = ((t2 - t1) + (t3 - t4)) / 2.0
    return offset_s * 1000.0


def measure_clock_offset_ms(
    servers: Sequence[str] = _DEFAULT_NTP_SERVERS,
    *,
    timeout_s: float = 1.5,
    samples_per_server: int = 2,
) -> float:
    """Measure local clock offset against standard NTP servers (in ms).

    Positive value means standard time is AHEAD of local time (local PC is slow).
    Negative value means local PC is FAST.
    Returns ``0.0`` if all queries fail (offline / blocked UDP 123).
    """
    measurements = []
    for server in servers:
        for _ in range(max(1, samples_per_server)):
            offset = _query_sntp_offset_ms(server, timeout_s=timeout_s)
            if offset is not None:
                measurements.append(offset)
        if len(measurements) >= 2:
            break

    if not measurements:
        logger.warning("NTP 时钟校准不可用（网络受限或 UDP 123 被拦），回落本机时钟")
        return 0.0

    measurements.sort()
    median_ms = measurements[len(measurements) // 2]
    direction = "慢" if median_ms >= 0 else "快"
    logger.info(
        "时钟校准完成：本机比标准时间%s %.0fms（采样 %d 次）",
        direction,
        abs(median_ms),
        len(measurements),
    )
    return median_ms


# ---------------------------------------------------------------------------
# 4. Audio / Phone / Webhook alerts for human-in-the-loop handoff
# ---------------------------------------------------------------------------


def _default_audio_path() -> Optional[Path]:
    repo_root = Path(__file__).resolve().parents[1]
    candidate = repo_root / "desktop" / "src" / "assets" / "success-audio.mp3"
    return candidate if candidate.is_file() else None


def _play_local_alert_sound(event: str) -> None:
    """Best-effort audible alert on Windows/macOS/Linux."""
    try:
        if os.name == "nt":
            import winsound

            audio_path = _default_audio_path()
            if audio_path and event in ("order_submitted", "order_pending_payment"):
                # Non-blocking PowerShell MediaPlayer playback for mp3
                ps_cmd = (
                    "Add-Type -AssemblyName presentationCore; "
                    "$p = New-Object System.Windows.Media.MediaPlayer; "
                    f"$p.Open([Uri]'{str(audio_path)}'); $p.Play(); Start-Sleep -Seconds 3"
                )
                subprocess.Popen(
                    ["powershell", "-NoProfile", "-Command", ps_cmd],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            # Always also emit short audible beeps so user hears it immediately
            if event == "captcha":
                for freq in (1200, 900, 1200):
                    winsound.Beep(freq, 180)
            else:
                for freq in (880, 1175, 1568):
                    winsound.Beep(freq, 160)
        elif platform.system() == "Darwin":
            sound = "/System/Library/Sounds/Glass.aiff"
            if os.path.exists(sound):
                subprocess.Popen(
                    ["afplay", sound],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
        else:
            sys.stdout.write("\a")
            sys.stdout.flush()
    except Exception:
        pass


def _post_webhook(webhook_url: str, event: str, message: str) -> None:
    """Send a best-effort notification to Bark / Feishu / DingTalk / generic webhook."""
    try:
        url = webhook_url.strip()
        if not url:
            return
        payload = json.dumps(
            {
                "msg_type": "text",
                "content": {"text": f"[HaTickets:{event}] {message}"},
                "title": f"HaTickets - {event}",
                "body": message,
                "text": f"[HaTickets:{event}] {message}",
            },
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3.0):
            pass
    except Exception as exc:
        logger.debug("Webhook 通知发送失败（忽略）: %s", exc)


def notify_user_event(
    event: str,
    message: str,
    *,
    play_sound: bool = True,
    webhook_url: Optional[str] = None,
    serial: Optional[str] = None,
) -> None:
    """Alert the user asynchronously (audio + phone wake + optional webhook)."""
    effective_webhook = (
        webhook_url
        or os.environ.get("HATICKETS_WEBHOOK_URL", "").strip()
        or None
    )

    def _worker() -> None:
        if play_sound:
            _play_local_alert_sound(event)
        if serial:
            # Ensure phone screen stays bright when user needs to act
            _run_adb(
                ["shell", "input", "keyevent", "KEYCODE_WAKEUP"],
                serial=serial,
                timeout_s=1.5,
            )
        if effective_webhook:
            _post_webhook(effective_webhook, event, message)

    threading.Thread(target=_worker, daemon=True, name="hatickets-alert").start()


# ---------------------------------------------------------------------------
# 5. Per-device instance mutual exclusion lock (U-15, exit code 13)
# ---------------------------------------------------------------------------


class InstanceLockError(RuntimeError):
    """Raised when another HaTickets instance already controls the same serial."""


class DeviceInstanceLock:
    """Non-blocking per-device file lock preventing two bots fighting one phone."""

    def __init__(self, serial: str, lock_dir: Optional[Path] = None) -> None:
        safe_serial = "".join(
            c if c.isalnum() or c in ("-", "_", ".") else "_" for c in serial
        )
        base_dir = lock_dir or (
            Path(__file__).resolve().parents[0] / "tmp"
        )
        self._lock_path = base_dir / f"device_{safe_serial}.lock"
        self._fh = None
        self._acquired = False

    def acquire(self) -> bool:
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self._lock_path, "a+b")
        try:
            if msvcrt is not None:
                fh.seek(0)
                if fh.tell() == 0:
                    fh.write(b" ")
                    fh.flush()
                    fh.seek(0)
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    fh.close()
                    return False
            elif fcntl is not None:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    fh.close()
                    return False
            self._fh = fh
            self._acquired = True
            return True
        except Exception:
            fh.close()
            raise

    def release(self) -> None:
        if not self._acquired or self._fh is None:
            return
        try:
            if msvcrt is not None:
                self._fh.seek(0)
                with contextlib.suppress(OSError):
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            elif fcntl is not None:
                with contextlib.suppress(OSError):
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        finally:
            with contextlib.suppress(OSError):
                self._fh.close()
            self._fh = None
            self._acquired = False

    def __enter__(self) -> "DeviceInstanceLock":
        if not self.acquire():
            raise InstanceLockError(
                f"设备已被另一个 HaTickets 进程占用（锁文件：{self._lock_path}）"
            )
        return self

    def __exit__(self, *_exc) -> None:
        self.release()
