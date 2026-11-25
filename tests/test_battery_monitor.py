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
    monkeypatch.setattr(lb.LogitechBatteryTrayApp, "start_query", lambda self: None)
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


def test_format_duration_variants():
    """Verify runtime and rounded estimate formatting."""
    # Direct test via standalone method call
    fmt = lb.LogitechBatteryTrayApp.format_duration
    assert fmt(None, 45) == "45s"
    assert fmt(None, 600) == "10m"
    assert fmt(None, 3660) == "1h 1m"
    assert fmt(None, 90060) == "1d 1h 1m"
    assert fmt(None, 284400, round_for_estimate=True) == "3d 7h"
