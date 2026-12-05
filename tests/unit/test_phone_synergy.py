# -*- coding: UTF-8 -*-
"""Unit tests for phone_synergy, MIUI ADB auto-fallback, clock sync,
captcha handoff pause, and fallback price indices.
"""

from __future__ import annotations

import struct
import subprocess
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from mobile.config import Config
from mobile.damai_app import DamaiBot
from mobile.miui_adb_input import (
    PersistentAdbShell,
    miui_adb_input_mode,
    wrap_device_with_adb_fallback,
)
from mobile.phone_synergy import (
    DeviceInstanceLock,
    InstanceLockError,
    _NTP_EPOCH_DELTA,
    _post_webhook,
    _query_sntp_offset_ms,
    detect_phone_profile,
    is_miui_or_hyperos,
    measure_clock_offset_ms,
    notify_user_event,
    prepare_phone_for_grabbing,
    resolve_adb_executable,
    restore_phone_settings,
)
from mobile.price_selector import SoldOutError


def _make_config(**overrides):
    base = dict(
        keyword="测试演出",
        users=["张三"],
        city="北京",
        date="04.06",
        price="680元",
        price_index=0,
        if_commit_order=True,
        probe_only=False,
        serial="402ae91b",
    )
    base.update(overrides)
    return Config(**base)


class TestPersistentAdbShellAndFallback:
    def test_persistent_adb_shell_uses_devnull_for_stdout_and_stderr(self):
        with patch("mobile.miui_adb_input.subprocess.Popen") as mock_popen:
            mock_proc = MagicMock()
            mock_proc.poll.return_value = None
            mock_popen.return_value = mock_proc

            shell = PersistentAdbShell("402ae91b")
            shell.exec("input tap 100 200")

            _, kwargs = mock_popen.call_args
            assert kwargs["stdout"] == subprocess.DEVNULL
            assert kwargs["stderr"] == subprocess.DEVNULL
            mock_proc.stdin.write.assert_called_once_with(b"input tap 100 200\n")

    def test_wrap_device_auto_falls_back_on_security_exception(self):
        fake_d = MagicMock()
        fake_d.click.side_effect = RuntimeError(
            "java.lang.SecurityException: Injecting to another application requires INJECT_EVENTS permission"
        )
        fake_pshell = MagicMock()

        with patch("mobile.miui_adb_input.get_persistent_shell", return_value=fake_pshell):
            wrap_device_with_adb_fallback(fake_d, serial="402ae91b")
            fake_d.click(540, 1200)
            # Second click should go straight to PersistentAdbShell without raising
            fake_d.click(540, 1210)

        assert fake_pshell.exec.call_count == 2
        fake_pshell.exec.assert_any_call("input tap 540 1200")
        fake_pshell.exec.assert_any_call("input tap 540 1210")


class TestPhonePrepAndRestore:
    def test_prepare_and_restore_phone_settings(self):
        calls = []

        def fake_run_adb(args, *, serial=None, timeout_s=3.0):
            calls.append((serial, list(args)))
            if args[:3] == ["shell", "settings", "get"]:
                return "0" if args[-1] == "stay_on_while_plugged_in" else "1.0"
            if args[:3] == ["shell", "wm", "size"]:
                return "Physical size: 1440x3200\nOverride size: 1080x2400"
            return ""

        with patch("mobile.phone_synergy.resolve_adb_executable", return_value="adb"):
            with patch("mobile.phone_synergy._run_adb", side_effect=fake_run_adb):
                snap = prepare_phone_for_grabbing(
                    "402ae91b", keep_awake=True, disable_animations=True
                )
                assert snap["stay_on_while_plugged_in"] == "0"
                assert snap["animations"]["window_animation_scale"] == "1.0"

                restore_phone_settings(snap)

        assert (
            "402ae91b",
            ["shell", "settings", "put", "global", "stay_on_while_plugged_in", "7"],
        ) in calls
        assert (
            "402ae91b",
            ["shell", "settings", "put", "global", "stay_on_while_plugged_in", "0"],
        ) in calls
        assert (
            "402ae91b",
            ["shell", "settings", "put", "global", "window_animation_scale", "0"],
        ) in calls
        assert (
            "402ae91b",
            ["shell", "settings", "put", "global", "window_animation_scale", "1.0"],
        ) in calls


class TestSntpClockSync:
    def test_query_sntp_parses_offset_ms(self):
        # Local t1=1000.0, t4=1000.04 (RTT 40ms); server t2=1000.52, t3=1000.52
        # => offset = ((0.52) + (0.48)) / 2 = +0.50s (+500ms, local PC slow by 500ms)
        server_unix = 1000.52
        sec = int(server_unix) + _NTP_EPOCH_DELTA
        frac = int((server_unix - int(server_unix)) * (2**32))
        fake_packet = b"\x00" * 32 + struct.pack("!4I", sec, frac, sec, frac)

        fake_sock = MagicMock()
        fake_sock.recvfrom.return_value = (fake_packet, ("1.2.3.4", 123))

        with patch("mobile.phone_synergy.socket.socket", return_value=fake_sock):
            with patch("mobile.phone_synergy.time.time", side_effect=[1000.0, 1000.04]):
                offset = _query_sntp_offset_ms("ntp.aliyun.com")

        assert offset is not None
        assert 495.0 <= offset <= 505.0

    def test_measure_clock_offset_returns_zero_when_offline(self):
        with patch("mobile.phone_synergy._query_sntp_offset_ms", return_value=None):
            assert measure_clock_offset_ms(("ntp.example.invalid",)) == 0.0


class TestDeviceInstanceLock:
    def test_lock_blocks_concurrent_acquire_and_allows_after_release(self, tmp_path):
        lock1 = DeviceInstanceLock("402ae91b", lock_dir=tmp_path)
        lock2 = DeviceInstanceLock("402ae91b", lock_dir=tmp_path)

        assert lock1.acquire() is True
        assert lock2.acquire() is False
        lock1.release()
        assert lock2.acquire() is True
        lock2.release()


class TestSaleWaiterClockCalibration:
    def test_wait_for_sale_start_applies_clock_offset_and_advance(self):
        tz_sh = timezone(timedelta(hours=8))
        # Target sell time is 12:00:00.500, local time is 12:00:00.000.
        # If local PC is slow by 400ms and trigger_advance_ms=150ms, shifted sell time
        # is 11:59:59.950 <= now => should immediately skip waiting!
        sell_dt = datetime(2026, 4, 6, 12, 0, 0, 500000, tzinfo=tz_sh)
        now_dt = datetime(2026, 4, 6, 12, 0, 0, 0, tzinfo=tz_sh)

        cfg = _make_config(
            sell_start_time=sell_dt.isoformat(),
            clock_sync_enabled=True,
            trigger_advance_ms=150,
        )
        bot = DamaiBot(config=cfg, setup_driver=False)

        with patch("mobile.phone_synergy.measure_clock_offset_ms", return_value=400.0):
            with patch("mobile.damai_app.datetime") as mock_dt:
                mock_dt.fromisoformat.side_effect = datetime.fromisoformat
                mock_dt.now.return_value = now_dt
                with patch("mobile.damai_app.time.sleep") as mock_sleep:
                    bot.wait_for_sale_start()
                    mock_sleep.assert_not_called()


class TestCaptchaPauseAndFallbackPrice:
    def test_captcha_pause_waits_for_manual_completion_and_succeeds(self):
        cfg = _make_config(captcha_pause_seconds=30, alert_on_event=False)
        bot = DamaiBot(config=cfg, setup_driver=False)
        bot.verify_order_result = MagicMock(return_value="success")

        ok = bot._finalize_submit_result("captcha")

        assert ok is True
        assert bot._last_run_outcome == "order_submitted"
        bot.verify_order_result.assert_called_once_with(timeout=30)

    def test_config_validates_new_phone_synergy_fields(self):
        cfg = _make_config(
            fallback_price_indices=[1, 2],
            clock_sync_enabled=True,
            trigger_advance_ms=80,
            captcha_pause_seconds=45,
            confirm_pre_delay_ms=80,
            keep_screen_awake=True,
            disable_animations=True,
            alert_on_event=True,
            webhook_url="https://example.com/hook",
        )
        d = cfg.to_dict()
        assert d["fallback_price_indices"] == [1, 2]
        assert d["clock_sync_enabled"] is True
        assert d["trigger_advance_ms"] == 80
        assert d["captcha_pause_seconds"] == 45
        assert d["confirm_pre_delay_ms"] == 80

        with pytest.raises(ValueError, match="fallback_price_indices"):
            _make_config(fallback_price_indices=[-1])

    def test_fallback_price_indices_used_when_primary_sold_out(self):
        cfg = _make_config(
            price_index=0,
            fallback_price_indices=[2, 1],
            if_commit_order=False,
            rush_mode=False,
            confirm_pre_delay_ms=0,
        )
        bot = DamaiBot(config=cfg, setup_driver=False)
        bot.dismiss_startup_popups = MagicMock()
        bot.check_session_valid = MagicMock(return_value=True)
        bot.probe_current_page = MagicMock(
            return_value={
                "state": "sku_page",
                "price_container": True,
                "reservation_mode": False,
            }
        )
        bot.wait_for_sale_start = MagicMock()
        bot.select_performance_date = MagicMock()
        bot.is_reservation_sku_mode = MagicMock(return_value=False)

        tried = []

        def fake_select_price(cached_coords=None):
            tried.append(bot.config.price_index)
            if bot.config.price_index == 0:
                raise SoldOutError("0 sold out")
            return True

        bot._select_price_option = fake_select_price
        bot._has_element = MagicMock(return_value=False)
        bot.ultra_fast_click = MagicMock(return_value=True)
        bot._wait_for_submit_ready = MagicMock(return_value=True)
        bot._ensure_attendees_selected_on_confirm_page = MagicMock(return_value=True)

        ok = bot.run_ticket_grabbing()
        assert ok is True
        assert tried == [0, 2]
        assert bot.config.price_index == 0  # restored after run


class TestBoundedTapJitter:
    def test_jitter_radius_defaults_without_size(self):
        from mobile.ui_primitives import _jitter_radius_for

        assert _jitter_radius_for(None) == 8.0
        assert _jitter_radius_for((0, 0)) == 8.0
        assert _jitter_radius_for(("bad", 1)) == 8.0

    def test_jitter_radius_shrinks_for_small_controls(self):
        from mobile.ui_primitives import _jitter_radius_for

        # 大控件仍是 8px 上限；24px 小图标收紧到 6px
        assert _jitter_radius_for((400, 120)) == 8.0
        assert _jitter_radius_for((24, 40)) == 6.0

    def test_small_element_taps_always_land_inside_bounds(self):
        cfg = _make_config()
        bot = DamaiBot(config=cfg, setup_driver=False)
        bot.d = MagicMock()
        bot.driver = bot.d
        # 20x20 的小勾选框：左上 (100, 200)，中心 (110, 210)
        el = MagicMock()
        el.rect = {"x": 100, "y": 200, "width": 20, "height": 20}

        for _ in range(300):
            bot._click_element_center(el)

        for (cx, cy), _kw in bot.d.click.call_args_list:
            assert 100 <= cx <= 120 and 200 <= cy <= 220
            # 半径 = min(8, 20*25%) = 5px
            assert (cx - 110) ** 2 + (cy - 210) ** 2 <= 6 ** 2


class TestExtraPhoneSynergyCoverage:
    def test_miui_adb_input_mode_variants(self, monkeypatch):
        monkeypatch.delenv("HATICKETS_MIUI_ADB_INPUT", raising=False)
        assert miui_adb_input_mode() == "auto"
        monkeypatch.setenv("HATICKETS_MIUI_ADB_INPUT", "1")
        assert miui_adb_input_mode() == "1"
        monkeypatch.setenv("HATICKETS_MIUI_ADB_INPUT", "0")
        assert miui_adb_input_mode() == "0"

    def test_wrap_device_fallback_for_long_click_swipe_press(self):
        fake_d = MagicMock()
        err = RuntimeError("SecurityException: INJECT_EVENTS denied")
        fake_d.long_click.side_effect = err
        fake_d.swipe.side_effect = err
        fake_d.press.side_effect = err
        fake_pshell = MagicMock()

        with patch("mobile.miui_adb_input.get_persistent_shell", return_value=fake_pshell):
            wrap_device_with_adb_fallback(fake_d, serial="dev1")
            fake_d.long_click(10, 20, 0.2)
            fake_d.swipe(1, 2, 3, 4, 0.1)
            fake_d.press("back")

        assert fake_pshell.exec.call_count == 3

    def test_resolve_adb_and_detect_profile_and_miui(self, tmp_path, monkeypatch):
        fake_sdk = tmp_path / "platform-tools"
        fake_sdk.mkdir()
        exe = fake_sdk / ("adb.exe" if subprocess.os.name == "nt" else "adb")
        exe.write_text("", encoding="utf-8")
        monkeypatch.setenv("ANDROID_HOME", str(tmp_path))
        with patch("mobile.phone_synergy.shutil.which", return_value=None):
            assert resolve_adb_executable() == str(exe)

        def fake_run(args, *, serial=None, timeout_s=3.0):
            if "wm" in args:
                return "Physical size: 1440x3200\nOverride size: 1080x2400"
            if "ro.mi.os.version.name" in args:
                return "OS1.0"
            if "ro.product.brand" in args:
                return "Redmi"
            return ""

        with patch("mobile.phone_synergy._run_adb", side_effect=fake_run):
            prof = detect_phone_profile("402ae91b")
            assert prof["brand"] == "Redmi"
            assert prof["override_size"] == "1080x2400"
            assert is_miui_or_hyperos("402ae91b") is True

    def test_device_lock_context_manager_raises_on_conflict(self, tmp_path):
        with DeviceInstanceLock("devX", lock_dir=tmp_path):
            with pytest.raises(InstanceLockError):
                with DeviceInstanceLock("devX", lock_dir=tmp_path):
                    pass

    def test_post_webhook_and_notify_user_event(self):
        fake_resp = MagicMock()
        fake_resp.__enter__.return_value = fake_resp
        with patch("mobile.phone_synergy.urllib.request.urlopen", return_value=fake_resp) as mock_open:
            _post_webhook("https://example.com/hook", "captcha", "test msg")
        assert mock_open.called

        with patch("mobile.phone_synergy._play_local_alert_sound") as mock_sound:
            with patch("mobile.phone_synergy._post_webhook") as mock_hook:
                with patch("mobile.phone_synergy._run_adb") as mock_adb:
                    notify_user_event(
                        "order_submitted",
                        "ok",
                        play_sound=True,
                        webhook_url="https://example.com/hook",
                        serial="402ae91b",
                    )
                    import time as _t

                    _t.sleep(0.05)
                    assert mock_sound.called
                    assert mock_hook.called
                    assert mock_adb.called

