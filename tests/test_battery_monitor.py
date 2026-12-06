"""Unit and integration tests for Logitech Battery Monitor."""

import os
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

import get_battery  # noqa: E402
import logitech_battery as lb  # noqa: E402

_REAL_START_QUERY = lb.LogitechBatteryTrayApp.start_query


def test_estimate_discharge_rate_diurnal_stability():
    """Verify multi-day diurnal cycles do not oscillate wildly across day/night boundaries."""
    cycle_start = 88
    # Simulate 24h day/night cadence: 8h active (~0.75%/hr = 6%), 16h idle (~0.06%/hr = 1%)
    history = []
    t = 0.0
    pct = 42
    for day in range(2):
        for _ in range(6):
            history.append({"time": t, "active_seconds": t, "percent": pct})
            pct -= 1
            t += 1.33 * 3600.0
        history.append({"time": t, "active_seconds": t, "percent": pct})
        pct -= 1
        t += 16.0 * 3600.0
    history.append({"time": t, "active_seconds": t, "percent": pct})

    total_active = t + 140.0 * 3600.0  # align macro cycle with ~0.35%/hr
    shifted_hist = [
        {"time": p["time"], "active_seconds": p["active_seconds"] + 140.0 * 3600.0, "percent": p["percent"]}
        for p in history
    ]
    rate, can_learn = lb.estimate_discharge_rate(shifted_hist, pct, total_active, cycle_start, 0.35)
    assert can_learn is True
    assert 0.24 <= rate <= 0.45


def test_estimate_discharge_rate_rgb_on_exceeds_old_cap():
    """Verify high-drain modes like G502 X PLUS with RGB (>1.5%/hr) are learned instead of rejected."""
    history = []
    t = 0.0
    pct = 90
    # 40h steady light use (0.4%/hr)
    for _ in range(17):
        history.append({"time": t, "active_seconds": t, "percent": pct})
        pct -= 1
        t += 2.5 * 3600.0
    # Switch to RGB on: 2.5%/hr for 4 hours (10% drop)
    for _ in range(10):
        pct -= 1
        t += 0.4 * 3600.0
        history.append({"time": t, "active_seconds": t, "percent": pct})

    rate, can_learn = lb.estimate_discharge_rate(history[-48:], pct, t, 90, 0.40)
    assert can_learn is True
    assert rate > 2.0
    assert rate <= 2.7


def test_estimate_discharge_rate_rgb_off_recovers():
    """Verify estimator converges downward after switching from heavy RGB load to light use."""
    history = []
    t = 0.0
    pct = 95
    for _ in range(25):
        history.append({"time": t, "active_seconds": t, "percent": pct})
        pct -= 1
        t += 0.4 * 3600.0
    for _ in range(10):
        pct -= 1
        t += 2.5 * 3600.0
        history.append({"time": t, "active_seconds": t, "percent": pct})

    rate, _ = lb.estimate_discharge_rate(history[-48:], pct, t, 95, 2.0)
    assert rate < 0.70


def test_estimate_discharge_rate_stall_reduces_rate():
    """Verify sitting idle at current percentage for hours smoothly reduces estimated rate."""
    history = []
    t = 0.0
    pct = 50
    for _ in range(6):
        history.append({"time": t, "active_seconds": t, "percent": pct})
        pct -= 1
        t += 1.0 * 3600.0  # 1.0%/hr

    rate_fresh, _ = lb.estimate_discharge_rate(history, pct, t, 50, 0.5)
    rate_stalled, _ = lb.estimate_discharge_rate(history, pct, t + 10.0 * 3600.0, 50, 0.5)
    assert rate_stalled < rate_fresh


def test_estimate_charge_seconds_left():
    """Verify charging ETA calculation and edge guards."""
    t0 = 1000.0
    assert lb.estimate_charge_seconds_left([(t0, 40)], 40, status_code=1, now=t0) is None
    assert lb.estimate_charge_seconds_left([(t0, 40), (t0 + 30, 42)], 42, status_code=1, now=t0 + 30) is None
    assert lb.estimate_charge_seconds_left([(t0, 98), (t0 + 120, 100)], 100, status_code=3, now=t0 + 120) is None

    # 20% -> 40% in 20 minutes = 60%/hr
    samples = [(t0, 20), (t0 + 600.0, 30), (t0 + 1200.0, 40)]
    eta = lb.estimate_charge_seconds_left(samples, 40, status_code=1, now=t0 + 1200.0)
    assert eta is not None
    # Remaining 45% (to 85) + 15*1.35 (85->100 CV taper) = 65.25 equiv% at 60%/hr (~65m)
    assert 3500 <= eta <= 4200


def test_get_battery_hidpp_error_early_exit(monkeypatch):
    """Verify HID++ 2.0 offline error frames return immediately without waiting for timeout."""
    # Error response for feature root query (0x10, dev=0x01, 0xFF, feat=0x00, fn_sw=0x01, err=0x08 ResourceError)
    err_packet = bytes([0x10, 0x01, 0xFF, 0x00, 0x01, 0x08, 0x00])
    reads = [err_packet]

    monkeypatch.setattr(get_battery.os, "open", lambda path, flags: 99)
    monkeypatch.setattr(get_battery.os, "close", lambda fd: None)
    monkeypatch.setattr(get_battery.os, "write", lambda fd, cmd: len(cmd))
    monkeypatch.setattr(get_battery.select, "select", lambda r, w, x, t: (r, [], []))

    def fake_read(fd, n):
        if reads:
            return reads.pop(0)
        raise BlockingIOError

    monkeypatch.setattr(get_battery.os, "read", fake_read)
    # Initial flush empties first packet, so instead test _send_and_wait_hidpp directly
    reads = [err_packet]
    data, is_offline = get_battery._send_and_wait_hidpp(99, b"\x10\x01\x00\x01\x10\x04\x00", 0x01, 0x00, 0x01, timeout_sec=0.5)
    assert data is None
    assert is_offline is True


def test_get_battery_rejects_invalid_status_code(monkeypatch):
    """Verify status_code >= 0x05 (invalid/thermal error) is not treated as valid 0% battery."""
    packets = [
        bytes([0x10, 0x01, 0x00, 0x01, 0x05, 0x00, 0x00]),  # feature index 5 for 0x1004
        bytes([0x10, 0x01, 0x05, 0x12, 0x00, 0x00, 0x05]),  # 0%, status=0x05 invalid
    ]
    monkeypatch.setattr(get_battery, "_flush_fd", lambda fd: None)
    monkeypatch.setattr(get_battery.os, "open", lambda path, flags: 99)
    monkeypatch.setattr(get_battery.os, "close", lambda fd: None)
    monkeypatch.setattr(get_battery.os, "write", lambda fd, cmd: len(cmd))
    monkeypatch.setattr(get_battery.select, "select", lambda r, w, x, t: (r, [], []))
    monkeypatch.setattr(get_battery.os, "read", lambda fd, n: packets.pop(0))

    assert get_battery.query_battery("/dev/hidraw99", 0x01) is None


def _make_isolated_app(tmp_path, monkeypatch):
    """Instantiate LogitechBatteryTrayApp with isolated QSettings and disabled hardware polling."""
    cfg_dir = tmp_path / "xdg_config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg_dir))
    lb.QtCore.QSettings.setPath(
        lb.QtCore.QSettings.Format.NativeFormat,
        lb.QtCore.QSettings.Scope.UserScope,
        str(cfg_dir),
    )
    monkeypatch.setattr(lb.LogitechBatteryTrayApp, "start_query", lambda self, *args, **kwargs: None)
    monkeypatch.setattr(lb.LogitechBatteryTrayApp, "toggle_autostart", lambda self, checked: None)
    existing = lb.QtWidgets.QApplication.instance()
    if existing is not None:
        return existing
    app = lb.LogitechBatteryTrayApp(["test"])
    app.poll_timer.stop()
    return app


def test_app_cycle_charging_rebound_and_svg(tmp_path, monkeypatch):
    """Verify cycle initialization, charging On Charger tracking, rebound protection, and SVG text rendering."""
    app = _make_isolated_app(tmp_path, monkeypatch)
    # Reset app state cleanly in case QApplication singleton was reused
    app.settings.clear()
    app.battery_history = []
    app.last_charged_time = 0.0
    app.cycle_active_seconds = 0.0
    app.cycle_start_percent = 100
    app.charge_start_time = 0.0
    app.charge_start_percent = None
    app.charge_samples = []
    app.charged_threshold = 95
    app.last_poll_time = time.time() - 60.0

    # 1. First-run initialization at 50% must set cycle_start_percent = 50 (not 100)
    app.query_success = True
    app.apply_battery_data(50, False, status_code=0)
    assert app.cycle_start_percent == 50
    assert app.cycle_active_seconds == 0.0
    assert len(app.battery_history) == 1

    # 2. Plugging in starts charge_start_time independently of last_charged_time
    app.last_charged_time = 1000.0
    app.apply_battery_data(50, True, status_code=1)
    assert app.charge_start_time > 1000.0
    assert app.charge_start_percent == 50
    assert "On Charger:" in app.time_on_battery_action.text()

    # Reaching >= charged_threshold must NOT reset On Charger timer to 0s
    app.charge_start_time = time.time() - 1800.0
    app.apply_battery_data(96, True, status_code=2)
    assert "30m" in app.time_on_battery_action.text()
    assert app.state_action.text() == "Charging (Almost Full)"

    # 3. Unplugging after charge resets Runtime and discharge cycle
    app.apply_battery_data(96, False, status_code=0)
    assert app.charge_start_time == 0.0
    assert app.charge_start_percent is None
    assert app.cycle_start_percent == 96
    assert "Runtime:" in app.time_on_battery_action.text()

    # 4. Drop to 94%, then +1% voltage rebound to 95% (charged_threshold) must NOT wipe cycle
    prev_charged_time = app.last_charged_time
    app.last_poll_time = time.time() - 60.0
    app.apply_battery_data(94, False, status_code=0)
    app.last_poll_time = time.time() - 60.0
    app.apply_battery_data(95, False, status_code=0)
    assert app.last_charged_time == prev_charged_time
    assert app.cycle_start_percent == 96

    # 5. Offline gap compensation across persisted last_poll_time
    app.last_poll_time = time.time() - 7200.0
    before_active = app.cycle_active_seconds
    app.apply_battery_data(92, False, status_code=0)
    assert app.cycle_active_seconds > before_active + 1000.0

    # 6. SVG icon rendering with show_text=True must not raise NameError
    icon_h = app.load_svg_icon("battery-half-green.svg", True, True, color_override="#2ECC71")
    icon_v = app.load_svg_icon("battery-half-green.svg", True, False, color_override="#2ECC71")
    assert not icon_h.isNull()
    assert not icon_v.isNull()

    # 7. SettingsDialog cancel/reject restores initial values
    orig_warn = app.warning_threshold
    dlg = lb.SettingsDialog(app_instance=app)
    dlg.warning_spin.setValue(min(80, orig_warn + 5))
    assert app.warning_threshold != orig_warn
    dlg.reject()
    assert app.warning_threshold == orig_warn


def test_tray_left_click_opens_menu(tmp_path, monkeypatch):
    """Verify left-clicking QSystemTrayIcon opens the popup menu."""
    app = _make_isolated_app(tmp_path, monkeypatch)
    popped = []
    monkeypatch.setattr(app.menu, "popup", lambda pos: popped.append(pos))
    app.on_tray_activated(lb.QtWidgets.QSystemTrayIcon.ActivationReason.Trigger)
    assert len(popped) == 1


def test_native_sni_item_is_menu_and_layout(tmp_path, monkeypatch):
    """Verify NativeStatusNotifierTray exposes ItemIsMenu=True and serializes QMenu layout."""
    if not lb._HAS_GIO_DBUS:
        return
    app = _make_isolated_app(tmp_path, monkeypatch)
    sni = lb.NativeStatusNotifierTray(app)
    sni.setIcon(app.get_battery_status_icon(80, False))
    sni.setToolTip("Logitech G502 X PLUS\nCharge: 80%")
    sni.setContextMenu(app.menu)

    assert sni._handle_sni_prop(None, "", "", "", "Category").unpack() == "ApplicationStatus"
    assert sni._handle_sni_prop(None, "", "", "", "ItemIsMenu").unpack() is True
    assert sni._handle_sni_prop(None, "", "", "", "Menu").unpack() == "/MenuBar"
    assert len(sni._handle_sni_prop(None, "", "", "", "IconPixmap").unpack()) == 1
    assert sni._handle_sni_prop(None, "", "", "", "ToolTip").unpack()[2] == "Logitech G502 X PLUS"

    with sni._lock:
        rev = sni._menu_revision
        nodes = dict(sni._menu_nodes)
    layout_tuple = sni._build_layout_tuple(nodes, 0, -1, set())
    packed = lb.GLib.Variant("(u(ia{sv}av))", (rev, layout_tuple))
    unpacked = packed.unpack()
    assert unpacked[0] == rev
    assert unpacked[1][0] == 0
    assert len(unpacked[1][2]) > 0

    # Verify item IDs stay permanent when an action toggles hidden/visible
    ids_before = list(sni._menu_nodes[0][1])
    app.state_action.setVisible(True)
    sni.sync_menu()
    ids_after = list(sni._menu_nodes[0][1])
    app.state_action.setVisible(False)
    assert ids_before == ids_after


def test_charging_recalibration_drop_recovers_eta(tmp_path, monkeypatch):
    """Verify downward fuel-gauge recalibration mid-charge resets samples so ETA resumes."""
    app = _make_isolated_app(tmp_path, monkeypatch)
    app.settings.clear()
    app.battery_history = []
    app.charge_start_time = 0.0
    app.charge_start_percent = None
    app.charge_samples = []
    app.charged_threshold = 92
    app.query_success = True

    app.apply_battery_data(78, True, status_code=1)
    app.apply_battery_data(85, True, status_code=1)
    # Fuel gauge recalibrates downward from 85% -> 59%
    app.apply_battery_data(59, True, status_code=1)
    assert app.charge_start_percent == 59
    assert len(app.charge_samples) == 1
    assert app.charge_samples[0][1] == 59

    # Subsequent charging climb from 59% -> 65% yields valid ETA again
    t0 = app.charge_samples[0][0]
    app.charge_samples = [(t0 - 300.0, 59)]
    app.apply_battery_data(65, True, status_code=1)
    eta = lb.estimate_charge_seconds_left(app.charge_samples, 65, status_code=1)
    assert eta is not None and eta > 60.0


def test_draw_battery_icon_all_styles(tmp_path, monkeypatch):
    """Verify all 6 programmatic icon styles render cleanly in both orientations and low %."""
    app = _make_isolated_app(tmp_path, monkeypatch)
    app.has_valid_data = True
    app.query_success = True
    orig_style = app.programmatic_style
    try:
        for style in range(6):
            app.programmatic_style = style
            for horiz in (False, True):
                for pct in (0, 5, 50, 100):
                    icon = app.draw_battery_icon(pct, False, horiz, False, "#E0E0E0")
                    assert not icon.isNull()
                chg_icon = app.draw_battery_icon(50, True, horiz, True, "#2ECC71")
                assert not chg_icon.isNull()
    finally:
        app.programmatic_style = orig_style


def test_format_duration_variants():
    """Verify runtime and rounded estimate formatting."""
    # Direct test via standalone method call
    fmt = lb.LogitechBatteryTrayApp.format_duration
    assert fmt(None, 45) == "45s"
    assert fmt(None, 600) == "10m"
    assert fmt(None, 3660) == "1h 1m"
    assert fmt(None, 90060) == "1d 1h 1m"
    assert fmt(None, 284400, round_for_estimate=True) == "3d 7h"


def test_estimate_recent_window_rate_and_menu_row(tmp_path, monkeypatch):
    """Verify 2-hour recent drain rate math and tray popup dual drain-rate row."""
    assert lb.estimate_recent_window_rate([], 100, 3600.0) is None
    assert lb.estimate_recent_window_rate([{"active_seconds": 0.0, "percent": 100}], 99, 600.0) is None

    # Linear interpolation across 2h window: (0h,100%), (1h,99%), (4h,97%) -> at t=2h, pct=98.333% -> 0.667%/hr
    hist = [
        {"active_seconds": 0.0, "percent": 100},
        {"active_seconds": 3600.0, "percent": 99},
        {"active_seconds": 14400.0, "percent": 97},
    ]
    rate_2h = lb.estimate_recent_window_rate(hist, 97, 14400.0, window_hours=2.0)
    assert rate_2h is not None
    assert abs(rate_2h - (2.0 / 3.0)) < 1e-6

    # Flat interval over the last 2h yields 0.0%/hr
    flat_hist = [
        {"active_seconds": 0.0, "percent": 100},
        {"active_seconds": 3600.0, "percent": 99},
    ]
    assert lb.estimate_recent_window_rate(flat_hist, 99, 14400.0, window_hours=2.0) == 0.0

    # UI menu row updates when discharging and hides when charging
    app = _make_isolated_app(tmp_path, monkeypatch)
    app.query_success = True
    app.has_valid_data = True
    app.battery_history = hist
    app.cycle_active_seconds = 14400.0
    app.cycle_start_percent = 100
    app.battery_percentage = 97
    app.is_charging = False
    app.refresh_status_display()
    assert app.drain_rate_action.isVisible()
    assert "%/hr (" in app.drain_rate_action.text()
    assert "0.67%/hr)" in app.drain_rate_action.text()

    app.is_charging = True
    app.status_code = 1
    app.refresh_status_display()
    assert not app.drain_rate_action.isVisible()


def test_show_text_retained_while_sleeping(tmp_path, monkeypatch):
    """Verify programmatic and SVG icons render percentage text when has_valid_data=True during sleep."""
    app = _make_isolated_app(tmp_path, monkeypatch)
    app.has_valid_data = True
    app.query_success = False
    app.is_charging = False
    prog_icon = app.draw_battery_icon(75, False, False, True, "#E0E0E0")
    svg_icon = app.load_svg_icon("battery-half-green.svg", True, False, color_override="#E0E0E0", percentage=75)
    assert not prog_icon.isNull()
    assert not svg_icon.isNull()


def test_start_query_repeated_after_worker_deleted(tmp_path, monkeypatch):
    """Verify repeated start_query calls do not fail after QueryWorker.deleteLater()."""
    app = _make_isolated_app(tmp_path, monkeypatch)

    class _FakeWorker(lb.QtCore.QObject):
        result_ready = lb.QtCoreSignal(dict)
        finished = lb.QtCoreSignal()

        def __init__(self, script_path, args=(), timeout_sec=4):
            super().__init__()
            self.script_path = script_path
            self.args = list(args)
            self.timeout_sec = timeout_sec

        def isRunning(self):
            return False

        def start(self):
            self.result_ready.emit({"success": True, "percentage": 85, "status": "discharging", "status_code": 0})
            self.finished.emit()

    monkeypatch.setattr(lb.LogitechBatteryTrayApp, "start_query", _REAL_START_QUERY)
    monkeypatch.setattr(lb, "QueryWorker", _FakeWorker)
    app.worker = None
    app.start_query()
    lb.QtWidgets.QApplication.processEvents()
    assert app.worker is None
    app.start_query()
    lb.QtWidgets.QApplication.processEvents()
    assert app.battery_percentage == 85


def test_update_interval_and_polling_rate_menus(tmp_path, monkeypatch):
    """Verify Update Interval rename, Polling Rate submenu actions, and HID++ report rate helpers."""
    app = _make_isolated_app(tmp_path, monkeypatch)
    assert app.interval_menu.title() == "Update Interval"
    assert app.report_rate_menu.title() == "Polling Rate"
    rate_labels = [act.text() for act in app.report_rate_menu.actions()]
    assert rate_labels == ["1000 Hz", "500 Hz", "250 Hz", "125 Hz"]

    # Decode HID++ 0x8060 supported bitmask (0x8B => 1ms, 2ms, 4ms, 8ms)
    assert get_battery._decode_supported_rates(0x8B) == [1000, 500, 250, 125]
    assert get_battery._decode_supported_rates(0x03) == [1000, 500]

    # Syncing report rate via handle_report_rate_result updates checked and enabled actions
    class _FakeRateWorker(lb.QtCore.QObject):
        result_ready = lb.QtCoreSignal(dict)
        finished = lb.QtCoreSignal()

        def __init__(self, script_path, args=(), timeout_sec=8):
            super().__init__()
            self.args = list(args)

        def isRunning(self):
            return False

        def start(self):
            self.result_ready.emit({
                "success": True,
                "report_rate_hz": 500,
                "supported_report_rates": [1000, 500, 250],
            })
            self.finished.emit()

    monkeypatch.setattr(lb, "QueryWorker", _FakeRateWorker)
    app.hw_worker = None
    app.set_report_rate(500)
    lb.QtWidgets.QApplication.processEvents()
    assert app.current_report_rate_hz == 500
    checked = [a.text() for a in app.report_rate_menu.actions() if a.isChecked()]
    enabled = [a.text() for a in app.report_rate_menu.actions() if a.isEnabled()]
    assert checked == ["500 Hz"]
    assert enabled == ["1000 Hz", "500 Hz", "250 Hz"]

    # Test onboard flash CRC-preserving mutation in get_battery._set_report_rate_fd
    sector = bytearray(range(253))
    sector[0] = 4  # 250 Hz
    crc = get_battery._crc16_ccitt(bytes(sector))
    full_sector = bytes(sector) + bytes([crc >> 8, crc & 0xFF])
    written_sectors = []

    monkeypatch.setattr(get_battery, "_flush_fd", lambda fd: None)
    monkeypatch.setattr(
        get_battery,
        "_query_feature_index_status",
        lambda fd, idx, fid, sw_id=0x01: (13, False) if fid == get_battery._FEATURE_REPORT_RATE else (11, False),
    )
    def fake_long(fd, idx, feat, fn, params=b"", sw_id=0x05, timeout_sec=0.3):
        if feat == 13 and fn == 0x00:
            return bytes([0x11, idx, feat, 0, 0x8B]) + b"\x00" * 15, False
        if feat == 13 and fn == 0x01:
            return bytes([0x11, idx, feat, 0, 2]) + b"\x00" * 15, False
        return None, False

    monkeypatch.setattr(get_battery, "_hidpp20_long_request", fake_long)
    monkeypatch.setattr(get_battery, "_get_onboard_context", lambda fd, idx: (11, 1, 255))
    monkeypatch.setattr(get_battery, "_read_onboard_sector", lambda fd, idx, pi, sec, length: full_sector)
    monkeypatch.setattr(
        get_battery,
        "_write_onboard_sector",
        lambda fd, idx, pi, sec, sealed, pad_byte=0x00: written_sectors.append(sealed) or True,
    )
    reloaded = []
    monkeypatch.setattr(get_battery, "_reload_onboard_profile", lambda fd, idx, pi, slot: reloaded.append(slot) or True)

    res = get_battery._set_report_rate_fd(10, 0x01, 500)
    assert res["success"] is True
    assert res["report_rate_hz"] == 500
    assert reloaded == [1]
    assert len(written_sectors) == 1
    new_sec = written_sectors[0]
    assert new_sec[0] == 2  # 500 Hz (2ms)
    assert new_sec[1:-2] == full_sector[1:-2]
    crc2 = get_battery._crc16_ccitt(new_sec[:-2])
    assert new_sec[-2:] == bytes([crc2 >> 8, crc2 & 0xFF])


def test_onboard_profiles_menu_and_preferences_ui(tmp_path, monkeypatch):
    """Verify dynamic Onboard Profile tray submenu, Preferences profile count/rate rows, and HID++ helpers."""
    app = _make_isolated_app(tmp_path, monkeypatch)
    profiles = [
        {"slot": 1, "name": "Profile 1", "enabled": True, "report_rate_hz": 250},
        {"slot": 2, "name": "GAMES", "enabled": True, "report_rate_hz": 1000},
        {"slot": 3, "name": "Profile 3", "enabled": False, "report_rate_hz": 1000},
        {"slot": 4, "name": "Profile 4", "enabled": False, "report_rate_hz": 1000},
        {"slot": 5, "name": "Profile 5", "enabled": False, "report_rate_hz": 1000},
    ]
    app.handle_profile_result({
        "success": True,
        "active_profile": 2,
        "profile_count": 5,
        "report_rate_hz": 1000,
        "supported_report_rates": [1000, 500, 250, 125],
        "profiles": profiles,
    })
    assert app.profile_menu.menuAction().isVisible()
    visible_profiles = [(a.text(), a.isChecked()) for a in app.profile_actions if a.isVisible()]
    assert visible_profiles == [("Profile 1 (250 Hz)", False), ("GAMES (1000 Hz)", True)]
    checked_rate = [a.text() for a in app.report_rate_menu.actions() if a.isChecked()]
    assert checked_rate == ["1000 Hz"]

    # Dynamic Preferences dialog builds 3 tabs, shows all 5 mouse slots, toggles on count change, and refreshes live
    dlg = lb.SettingsDialog(app_instance=app)
    assert dlg.tabs.count() == 3
    assert [dlg.tabs.tabText(i) for i in range(3)] == ["General && Alerts", "Appearance", "Mouse Profiles"]
    dlg.track_opacity_slider.setValue(42)
    assert dlg.lbl_track_opacity.text() == "42 %"
    assert not dlg.profiles_group.isHidden()
    assert dlg.profile_count_spin.maximum() == 5
    assert dlg.profile_count_spin.value() == 2
    assert len(dlg.profile_rate_combos) == 5
    assert dlg.active_profile_combo.count() == 2
    assert dlg.profile_rate_combos[2].currentData() == 1000
    assert not dlg.profile_rate_combos[3].isEnabled()

    # Tab 3 Refresh button reloads profiles from empty state
    app.profiles = []
    app.profile_count = 0
    dlg2 = lb.SettingsDialog(app_instance=app)
    assert dlg2.profiles_group.isHidden()
    assert not dlg2.profiles_empty_widget.isHidden()

    class _FakeProfWorker(lb.QtCore.QObject):
        result_ready = lb.QtCoreSignal(dict)
        finished = lb.QtCoreSignal()

        def __init__(self, script_path, args=(), timeout_sec=6):
            super().__init__()
            self.args = list(args)

        def isRunning(self):
            return False

        def start(self):
            self.result_ready.emit({
                "success": True,
                "active_profile": 1,
                "profile_count": 5,
                "report_rate_hz": 250,
                "supported_report_rates": [1000, 500, 250, 125],
                "profiles": profiles,
            })
            self.finished.emit()

    monkeypatch.setattr(lb, "QueryWorker", _FakeProfWorker)
    dlg2.refresh_mouse_profiles()
    lb.QtWidgets.QApplication.processEvents()
    assert not dlg2.profiles_group.isHidden()
    assert dlg2.profile_count_spin.value() == 2

    dlg.profile_count_spin.setValue(3)
    assert dlg.profile_rate_combos[3].isEnabled()
    assert dlg.active_profile_combo.count() == 3

    applied_specs = []
    monkeypatch.setattr(app, "apply_hardware_profiles", lambda spec: applied_specs.append(spec))
    idx_500 = dlg.profile_rate_combos[3].findData(500)
    dlg.profile_rate_combos[3].setCurrentIndex(idx_500)
    dlg.save_settings()
    assert len(applied_specs) == 1
    assert applied_specs[0]["active_profile"] == 2
    assert applied_specs[0]["profiles"][2] == {"slot": 3, "enabled": True, "report_rate_hz": 500}
    assert applied_specs[0]["profiles"][3] == {"slot": 4, "enabled": False, "report_rate_hz": 1000}

    # Test get_battery._apply_profiles_fd Sector 0 and sector rate writes
    sec0 = bytearray(b"\xff" * 253)
    sec0[0:4] = bytes([0, 1, 1, 0])
    sec0[4:8] = bytes([0, 2, 1, 0])
    sec0[8:12] = bytes([0, 3, 0, 0])
    sec0_sealed = get_battery._seal_sector(bytes(sec0), 0xFF, 255)
    base_prof = bytearray(253)
    base_prof[0] = 4  # 250 Hz
    prof_sealed = get_battery._seal_sector(bytes(base_prof), 0x00, 255)

    writes = {}
    monkeypatch.setattr(get_battery, "_flush_fd", lambda fd: None)
    monkeypatch.setattr(get_battery, "_get_onboard_context", lambda fd, idx: (11, 1, 255))
    monkeypatch.setattr(get_battery, "_get_onboard_descr", lambda fd, idx, pi: (255, 3))
    monkeypatch.setattr(
        get_battery,
        "_read_onboard_sector",
        lambda fd, idx, pi, sec, length: sec0_sealed[:length] if sec == 0 else prof_sealed[:length],
    )
    monkeypatch.setattr(
        get_battery,
        "_write_onboard_sector",
        lambda fd, idx, pi, sec, sealed, pad_byte=0x00: writes.__setitem__(sec, sealed) or True,
    )
    monkeypatch.setattr(
        get_battery,
        "_query_feature_index_status",
        lambda fd, idx, fid, sw_id=0x01: (13, False),
    )
    switched = []
    def fake_long2(fd, idx, feat, fn, params=b"", sw_id=0x05, timeout_sec=0.3):
        if feat == 13 and fn == 0x00:
            return bytes([0x11, idx, feat, 0, 0x8B]) + b"\x00" * 15, False
        if feat == 13 and fn == 0x01:
            return bytes([0x11, idx, feat, 0, 1]) + b"\x00" * 15, False
        if feat == 11 and fn == 0x03:
            switched.append(((params[0] << 8) | params[1]))
            return bytes([0x11, idx, feat, 0]) + b"\x00" * 16, False
        return None, False

    monkeypatch.setattr(get_battery, "_hidpp20_long_request", fake_long2)
    monkeypatch.setattr(
        get_battery,
        "_list_onboard_profiles_fd",
        lambda fd, idx: {"active_profile": 2, "profile_count": 3, "profiles": profiles[:3]},
    )

    out = get_battery._apply_profiles_fd(
        10,
        0x01,
        {
            "active_profile": 2,
            "profiles": [
                {"slot": 1, "enabled": True, "report_rate_hz": 250},
                {"slot": 2, "enabled": True, "report_rate_hz": 1000},
                {"slot": 3, "enabled": True, "report_rate_hz": 500},
            ],
        },
    )
    assert out["success"] is True
    assert out["active_profile"] == 2
    assert 0 in writes and writes[0][10] == 1  # Slot 3 enabled in Sector 0
    assert writes[2][0] == 1  # Slot 2 set to 1ms (1000 Hz)
    assert writes[3][0] == 2  # Slot 3 set to 2ms (500 Hz)
    assert switched == [2]
