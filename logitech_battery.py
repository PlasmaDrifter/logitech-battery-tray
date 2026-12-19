#!/usr/bin/env python3
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
from typing import Any

setproctitle: Any = None
try:
    import setproctitle as _setproctitle
    setproctitle = _setproctitle
except ImportError:
    pass

try:
    import gi
    gi.require_version("Gio", "2.0")
    gi.require_version("GLib", "2.0")
    from gi.repository import Gio, GLib
    _HAS_GIO_DBUS = True
except Exception:
    Gio = None
    GLib = None
    _HAS_GIO_DBUS = False


__version__ = "1.1.11"

MIN_DRAIN_RATE = 0.10
MAX_DRAIN_RATE = 4.0
DEFAULT_DRAIN_RATE = 0.50
MAX_HISTORY_ENTRIES = 48

CHARGING_STATUS_LABELS = {
    1: "Charging",
    2: "Charging (Almost Full)",
    3: "Fully Charged",
    4: "Charging (Slow)",
}


def _clamp(value, lo, hi):
    """Clamp numeric value into inclusive [lo, hi] bounds."""
    return max(lo, min(hi, value))


def _wls_slope(points, ref_h, tau_h):
    """Compute exponentially time-weighted linear regression drain rate (%/hr) over (hours, pct)."""
    if len(points) < 2:
        return None, 0.0, 0.0
    span_h = points[-1][0] - points[0][0]
    dp_total = points[0][1] - points[-1][1]
    if span_h < 1.5 or dp_total < 3.0:
        return None, span_h, dp_total
    weights = [math.exp(-max(0.0, ref_h - pt[0]) / tau_h) for pt in points]
    w_sum = sum(weights)
    if w_sum <= 0.0:
        return None, span_h, dp_total
    x_bar = sum(w * pt[0] for w, pt in zip(weights, points)) / w_sum
    y_bar = sum(w * pt[1] for w, pt in zip(weights, points)) / w_sum
    denom = sum(w * (pt[0] - x_bar) ** 2 for w, pt in zip(weights, points))
    if denom <= 1e-6:
        return None, span_h, dp_total
    numer = sum(w * (pt[0] - x_bar) * (pt[1] - y_bar) for w, pt in zip(weights, points))
    slope = -numer / denom
    if not (MIN_DRAIN_RATE <= slope <= MAX_DRAIN_RATE):
        return None, span_h, dp_total
    return slope, span_h, dp_total


def estimate_discharge_rate(history, current_percentage, cycle_active_seconds, cycle_start_percent, learned_drain_rate=DEFAULT_DRAIN_RATE):
    """Estimate current battery drain rate (%/hr) from cycle history and active time.

    Returns (effective_rate, can_learn), where can_learn indicates whether a multi-hour
    baseline observation was available to update the long-term learned drain rate.
    """
    cur_h = max(0.0, float(cycle_active_seconds)) / 3600.0
    learned = _clamp(float(learned_drain_rate), MIN_DRAIN_RATE, MAX_DRAIN_RATE)

    macro_rate = None
    cycle_drop = cycle_start_percent - current_percentage
    if cycle_drop >= 5 and cur_h >= 2.0:
        r_drop = cycle_drop / cur_h
        if history:
            r_drop = min(r_drop, (cycle_drop + 0.5) / cur_h)
        if MIN_DRAIN_RATE <= r_drop <= MAX_DRAIN_RATE:
            macro_rate = r_drop

    pts = [
        (float(p.get("active_seconds", 0.0)) / 3600.0, float(p.get("percent", current_percentage)))
        for p in (history or [])
    ]
    if pts:
        stall_h = cur_h - pts[-1][0]
        if stall_h > 0.5:
            pts_with_now = pts + [(cur_h, float(current_percentage) - 0.25)]
        else:
            pts_with_now = pts
    else:
        pts_with_now = []

    # 48h time constant smooths diurnal active/sleep cycles across days
    r_long, span_long, _ = _wls_slope(pts_with_now, cur_h, tau_h=48.0)

    # Recent subset (~2h..12h, >=4% drop) captures sustained high-power loads (e.g. RGB on)
    r_fast, span_fast, dp_fast = None, 0.0, 0.0
    if len(pts_with_now) >= 4:
        sub_fast = []
        for pt in reversed(pts_with_now):
            sub_fast.append(pt)
            if (
                (pts_with_now[-1][0] - pt[0]) >= 2.0
                and (pt[1] - pts_with_now[-1][1]) >= 4.0
                and ((pts_with_now[-1][0] - pt[0]) >= 6.0 or len(sub_fast) >= 8)
            ):
                break
        sub_fast.reverse()
        if (sub_fast[-1][0] - sub_fast[0][0]) <= 12.0:
            r_fast, span_fast, dp_fast = _wls_slope(sub_fast, cur_h, tau_h=4.0)

    # Recent 26h subset captures sustained downshifts (e.g. RGB turned off)
    r_low, span_low, dp_low = None, 0.0, 0.0
    if len(pts_with_now) >= 4:
        sub_low = [pt for pt in pts_with_now if (cur_h - pt[0]) <= 26.0]
        if len(sub_low) >= 3:
            r_low, span_low, dp_low = _wls_slope(sub_low, cur_h, tau_h=12.0)

    if r_long is not None and macro_rate is not None:
        cov = _clamp(span_long / max(48.0, cur_h * 0.5), 0.15, 0.65)
        base_rate = cov * r_long + (1.0 - cov) * macro_rate
    elif r_long is not None:
        base_rate = r_long
    elif macro_rate is not None:
        base_rate = macro_rate
    else:
        base_rate = None

    if base_rate is not None:
        eff = base_rate
        if r_fast is not None and r_fast > 1.20:
            ratio_hi = r_fast / base_rate
            div_hi = _clamp((ratio_hi - 1.35) / 1.15, 0.0, 1.0)
            hi_lvl = _clamp((r_fast - 1.20) / 0.60, 0.0, 1.0)
            ev_hi = _clamp((dp_fast - 3.0) / 4.0, 0.0, 1.0) * _clamp(span_fast / 2.5, 0.0, 1.0)
            w_fast = 0.85 * hi_lvl * div_hi * ev_hi
            eff = w_fast * r_fast + (1.0 - w_fast) * eff
        elif r_fast is not None:
            eff = 0.08 * r_fast + 0.92 * eff

        if (
            r_low is not None
            and r_low < eff
            and eff > 0.70
            and span_low >= 12.0
            and (r_fast is None or r_fast <= r_low * 1.35)
        ):
            ratio_lo = eff / r_low
            div_lo = _clamp((ratio_lo - 1.30) / 0.90, 0.0, 1.0)
            ev_lo = _clamp((span_low - 12.0) / 12.0, 0.0, 1.0) * _clamp((dp_low - 3.0) / 5.0, 0.0, 1.0)
            w_low = 0.85 * div_lo * ev_lo
            eff = w_low * r_low + (1.0 - w_low) * eff
    elif r_fast is not None:
        eff = r_fast
    elif r_low is not None:
        eff = r_low
    else:
        eff = learned

    can_learn = (macro_rate is not None) or (r_long is not None)
    return _clamp(eff, MIN_DRAIN_RATE, MAX_DRAIN_RATE), can_learn


def estimate_charge_seconds_left(charge_samples, current_percentage, status_code=1, now=None):
    """Estimate remaining seconds to full charge (100%) from current charging session samples."""
    if status_code == 3 or current_percentage >= 100 or len(charge_samples) < 2:
        return None
    ref_now = time.time() if now is None else now
    t_last, p_last = charge_samples[-1]
    # Look back up to 30 minutes within the active charging session for >=2% gain over >=60s
    anchor = None
    for t_cand, p_cand in charge_samples[:-1]:
        if (t_last - t_cand) <= 1800.0 and (p_last - p_cand) >= 2 and (t_last - t_cand) >= 60.0:
            anchor = (t_cand, p_cand)
            break
    if anchor is None:
        t0, p0 = charge_samples[0]
        if (p_last - p0) >= 2 and (t_last - t0) >= 60.0:
            anchor = (t0, p0)
    if anchor is None:
        return None

    dt_h = (t_last - anchor[0]) / 3600.0
    dp = p_last - anchor[1]
    rate_pct_hr = _clamp(dp / dt_h, 5.0, 250.0)
    if current_percentage < 85:
        equiv_rem = (85 - current_percentage) + (100 - 85) * 1.35
    else:
        rem = max(0, 100 - current_percentage)
        taper = 1.0 + 0.35 * (rem / 15.0)
        equiv_rem = rem * taper
    est_sec = (equiv_rem / rate_pct_hr) * 3600.0
    elapsed_since_tick = max(0.0, ref_now - t_last)
    max_deduct = min(elapsed_since_tick, (1.0 / rate_pct_hr) * 3600.0 * 0.9)
    return max(60.0, est_sec - max_deduct)

# 1. Dynamic Qt Bindings Discovery & Compatibility layer
try:
    from PySide6 import QtWidgets, QtGui, QtCore, QtSvg
    QtVariant = "PySide6"
    QtCoreSignal = QtCore.Signal
    QActionClass = QtGui.QAction
except ImportError:
    try:
        from PyQt6 import QtWidgets, QtGui, QtCore, QtSvg
        QtVariant = "Qt6"
        QtCoreSignal = QtCore.pyqtSignal
        QActionClass = QtGui.QAction
    except ImportError:
        try:
            from PyQt5 import QtWidgets, QtGui, QtCore, QtSvg
            QtVariant = "PyQt5"
            QtCoreSignal = QtCore.pyqtSignal
            QActionClass = QtWidgets.QAction
        except ImportError:
            print("Error: PySide6, PyQt6, or PyQt5 is required to run this application.")
            sys.exit(1)

# Alignments and painter enum cross-compatibility definitions
if QtVariant == "PyQt5":
    QtAlignHCenter = QtCore.Qt.AlignHCenter
    QtAlignLeft = QtCore.Qt.AlignLeft
    QtAlignRight = QtCore.Qt.AlignRight
    QtAlignVCenter = QtCore.Qt.AlignVCenter
else:
    QtAlignHCenter = QtCore.Qt.AlignmentFlag.AlignHCenter
    QtAlignLeft = QtCore.Qt.AlignmentFlag.AlignLeft
    QtAlignRight = QtCore.Qt.AlignmentFlag.AlignRight
    QtAlignVCenter = QtCore.Qt.AlignmentFlag.AlignVCenter

HLineShape = getattr(QtWidgets.QFrame.Shape, 'HLine', getattr(QtWidgets.QFrame, 'HLine', 4))
SunkenShadow = getattr(QtWidgets.QFrame.Shadow, 'Sunken', getattr(QtWidgets.QFrame, 'Sunken', 0x0030))
SliderTicksBelow = getattr(QtWidgets.QSlider.TickPosition, 'TicksBelow', getattr(QtWidgets.QSlider, 'TicksBelow', 2))
HorizontalOrient = getattr(QtCore.Qt.Orientation, 'Horizontal', getattr(QtCore.Qt, 'Horizontal', 1))

NoPen = getattr(QtCore.Qt.PenStyle, 'NoPen', getattr(QtCore.Qt, 'NoPen', 0))
SolidLine = getattr(QtCore.Qt.PenStyle, 'SolidLine', getattr(QtCore.Qt, 'SolidLine', 1))
NoBrush = getattr(QtCore.Qt.BrushStyle, 'NoBrush', getattr(QtCore.Qt, 'NoBrush', 0))
RoundCap = getattr(QtCore.Qt.PenCapStyle, 'RoundCap', getattr(QtCore.Qt, 'RoundCap', 0x20))
RoundJoin = getattr(QtCore.Qt.PenJoinStyle, 'RoundJoin', getattr(QtCore.Qt, 'RoundJoin', 0x40))
AntialiasingHint = getattr(QtGui.QPainter.RenderHint, 'Antialiasing', getattr(QtGui.QPainter, 'Antialiasing', 1))
TextAntialiasingHint = getattr(QtGui.QPainter.RenderHint, 'TextAntialiasing', getattr(QtGui.QPainter, 'TextAntialiasing', 2))
FontWeightBold = getattr(QtGui.QFont.Weight, 'Bold', getattr(QtGui.QFont, 'Bold', 75))
OpenModeWriteOnly = getattr(QtCore.QIODevice.OpenModeFlag, 'WriteOnly', getattr(QtCore.QIODevice, 'WriteOnly', 2))
ImageFormatRGBA8888 = getattr(QtGui.QImage.Format, 'Format_RGBA8888', getattr(QtGui.QImage, 'Format_RGBA8888', 17))


_SNI_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="u" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="OverlayIconName" type="s" access="read"/>
    <property name="OverlayIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="AttentionIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionMovieName" type="s" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <method name="Activate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="SecondaryActivate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="ContextMenu"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
    <method name="Scroll"><arg type="i" direction="in"/><arg type="s" direction="in"/></method>
    <method name="ProvideXdgActivationToken"><arg type="s" direction="in"/></method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewAttentionIcon"/>
    <signal name="NewOverlayIcon"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus"><arg type="s"/></signal>
  </interface>
</node>
"""

_DBUSMENU_XML = """
<node>
  <interface name="com.canonical.dbusmenu">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="as" direction="in"/>
      <arg type="u" direction="out"/><arg type="(ia{sv}av)" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg type="ai" direction="in"/><arg type="as" direction="in"/>
      <arg type="a(ia{sv})" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg type="i" direction="in"/><arg type="s" direction="in"/>
      <arg type="v" direction="out"/>
    </method>
    <method name="Event">
      <arg type="i" direction="in"/><arg type="s" direction="in"/>
      <arg type="v" direction="in"/><arg type="u" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg type="a(isvu)" direction="in"/>
      <arg type="ai" direction="out"/>
    </method>
    <method name="AboutToShow">
      <arg type="i" direction="in"/><arg type="b" direction="out"/>
    </method>
    <method name="AboutToShowGroup">
      <arg type="ai" direction="in"/>
      <arg type="ai" direction="out"/><arg type="ai" direction="out"/>
    </method>
    <signal name="LayoutUpdated"><arg type="u"/><arg type="i"/></signal>
    <signal name="ItemsPropertiesUpdated">
      <arg type="a(ia{sv})"/><arg type="a(ias)"/>
    </signal>
    <signal name="ItemActivationRequested"><arg type="i"/><arg type="u"/></signal>
  </interface>
</node>
"""


def _can_use_native_sni():
    """Return True if Gio D-Bus and StatusNotifierWatcher are available for native Wayland SNI."""
    if not _HAS_GIO_DBUS or not sys.platform.startswith("linux"):
        return False
    if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        return False
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        res = bus.call_sync(
            "org.kde.StatusNotifierWatcher",
            "/StatusNotifierWatcher",
            "org.freedesktop.DBus.Properties",
            "Get",
            GLib.Variant("(ss)", ("org.kde.StatusNotifierWatcher", "IsStatusNotifierHostRegistered")),
            GLib.VariantType("(v)"),
            Gio.DBusCallFlags.NONE,
            1000,
            None,
        )
        return bool(res.unpack()[0])
    except Exception:
        return False


def _qicon_to_argb_tuple(icon):
    """Convert a QIcon into a StatusNotifierItem (width, height, argb32_bytes) tuple."""
    if icon is None or icon.isNull():
        return None
    pix = icon.pixmap(32, 32)
    if pix.isNull():
        return None
    img = pix.toImage().convertToFormat(ImageFormatRGBA8888)
    ptr = img.constBits()
    if hasattr(ptr, "asstring"):
        raw = ptr.asstring(img.sizeInBytes())
    else:
        raw = bytes(ptr)
    argb = bytearray(len(raw))
    argb[0::4] = raw[3::4]
    argb[1::4] = raw[0::4]
    argb[2::4] = raw[1::4]
    argb[3::4] = raw[2::4]
    return (img.width(), img.height(), bytes(argb))


def _qicon_to_png_bytes(icon):
    """Convert a QIcon into PNG bytes for com.canonical.dbusmenu icon-data."""
    if icon is None or icon.isNull():
        return b""
    pix = icon.pixmap(22, 22)
    if pix.isNull():
        return b""
    buf = QtCore.QBuffer()
    buf.open(OpenModeWriteOnly)
    pix.save(buf, "PNG")
    return bytes(buf.data())


class NativeStatusNotifierTray(QtCore.QObject):
    """Native D-Bus StatusNotifierItem + DBusMenu tray with ItemIsMenu=True for left-click popups."""

    activated = QtCoreSignal(object)
    _menu_triggered = QtCoreSignal(int)
    _about_to_show = QtCoreSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._lock = threading.Lock()
        self._menu = None
        self._icon_argb = None
        self._tooltip = ("Logitech Battery Monitor", "")
        self._menu_revision = 1
        self._menu_nodes = {0: ({"children-display": "submenu"}, [])}
        self._action_map = {}
        self._action_ids = {}
        self._action_connected = set()
        self._png_cache = {}
        self._next_action_id = 1
        self._last_layout_structure = None
        self._last_node_props = {}

        self._bus = None
        self._ctx = None
        self._loop = None
        self._thread = None
        self._registered = False
        self._sni_reg_id = 0
        self._menu_reg_id = 0

        self._menu_triggered.connect(self._on_menu_item_triggered)
        self._about_to_show.connect(self._on_about_to_show)

    def is_registered(self):
        return bool(self._registered)

    def _icon_to_png_cached(self, icon):
        if icon is None or icon.isNull():
            return b""
        cache_key = icon.cacheKey()
        cached = self._png_cache.get(cache_key)
        if cached is not None:
            return cached
        png_bytes = _qicon_to_png_bytes(icon)
        if len(self._png_cache) >= 128:
            self._png_cache.clear()
        self._png_cache[cache_key] = png_bytes
        return png_bytes

    def setIcon(self, icon):
        argb = _qicon_to_argb_tuple(icon)
        with self._lock:
            self._icon_argb = argb
        self._emit_sni_signal("NewIcon")

    def setToolTip(self, text):
        lines = (text or "").splitlines()
        title = lines[0] if lines else "Logitech Battery Monitor"
        body = "\n".join(lines[1:]) if len(lines) > 1 else ""
        with self._lock:
            self._tooltip = (title, body)
        self._emit_sni_signal("NewToolTip")

    def setContextMenu(self, menu):
        self._menu = menu
        self.sync_menu()

    def _get_action_id(self, act):
        """Return a stable DBusMenu ID for QAction act, cleaning up on destruction."""
        key = id(act)
        item_id = self._action_ids.get(key)
        if item_id is None:
            item_id = self._next_action_id
            self._next_action_id += 1
            self._action_ids[key] = item_id
            if key not in self._action_connected:
                self._action_connected.add(key)

                def _cleanup_action(_obj=None, k=key, iid=item_id):
                    with self._lock:
                        self._action_ids.pop(k, None)
                        self._action_connected.discard(k)
                        self._action_map.pop(iid, None)

                try:
                    act.destroyed.connect(_cleanup_action)
                except Exception:
                    pass
        return item_id

    def sync_menu(self):
        """Snapshot QMenu structure on Qt main thread and notify DBusMenu of changes."""
        if self._menu is None:
            return
        nodes = {}
        action_map = {}

        def build_children(qmenu):
            child_ids = []
            for act in qmenu.actions():
                item_id = self._get_action_id(act)
                action_map[item_id] = act
                props = {"visible": bool(act.isVisible())}
                if act.isSeparator():
                    props["type"] = "separator"
                    if act.text():
                        props["label"] = act.text()
                else:
                    props["label"] = act.text()
                    props["enabled"] = bool(act.isEnabled())
                    if act.isCheckable():
                        grp = act.actionGroup()
                        is_radio = bool(grp is not None and grp.isExclusive())
                        props["toggle-type"] = "radio" if is_radio else "checkmark"
                        props["toggle-state"] = 1 if act.isChecked() else 0
                    png_bytes = self._icon_to_png_cached(act.icon())
                    if png_bytes:
                        props["icon-data"] = png_bytes
                    sub = act.menu()
                    if sub is not None:
                        props["children-display"] = "submenu"
                        sub_children = build_children(sub)
                        nodes[item_id] = (props, sub_children)
                        child_ids.append(item_id)
                        continue
                nodes[item_id] = (props, [])
                child_ids.append(item_id)
            return child_ids

        root_children = build_children(self._menu)
        nodes[0] = ({"children-display": "submenu"}, root_children)
        structure = tuple((k, tuple(v[1])) for k, v in sorted(nodes.items()))
        node_props = {k: v[0] for k, v in nodes.items()}

        with self._lock:
            structure_changed = (
                self._last_layout_structure is not None
                and structure != self._last_layout_structure
            )
            updated_items = []
            removed_items = []
            if self._last_layout_structure is not None and not structure_changed:
                for iid, props in node_props.items():
                    old_props = self._last_node_props.get(iid, {})
                    if props != old_props:
                        changed_p = {k: v for k, v in props.items() if old_props.get(k) != v}
                        removed_p = [k for k in old_props if k not in props]
                        if changed_p:
                            updated_items.append((iid, changed_p))
                        if removed_p:
                            removed_items.append((iid, removed_p))

            self._menu_nodes = nodes
            self._action_map = action_map
            self._last_layout_structure = structure
            self._last_node_props = node_props
            if structure_changed:
                self._menu_revision += 1
                rev = self._menu_revision
            else:
                rev = None

        if self._ctx is not None and self._bus is not None and self._loop is not None:
            if rev is not None:
                self._post_to_dbus_thread(self._emit_menu_updated, rev)
            elif updated_items or removed_items:
                self._post_to_dbus_thread(self._emit_items_properties_updated, updated_items, removed_items)

    def _post_to_dbus_thread(self, fn, *args):
        """Schedule a one-shot callback on the SNI D-Bus thread's GLib.MainContext."""
        ctx = self._ctx
        if ctx is not None:
            ctx.invoke_full(GLib.PRIORITY_DEFAULT, fn, *args)

    def show(self):
        if self._thread is not None:
            return
        ready = threading.Event()
        self._thread = threading.Thread(target=self._run_dbus_loop, args=(ready,), daemon=True)
        self._thread.start()
        ready.wait(timeout=2.0)

    def showMessage(self, title, message, icon=None, msecs=5000):
        if self._bus is None or self._loop is None:
            return
        urgency = 1
        if icon is not None:
            MsgIcon = QtWidgets.QSystemTrayIcon.MessageIcon
            if icon == MsgIcon.Critical:
                urgency = 2

        def _send_notification():
            bus = self._bus
            if bus is None:
                return False
            try:
                bus.call(
                    "org.freedesktop.Notifications",
                    "/org/freedesktop/Notifications",
                    "org.freedesktop.Notifications",
                    "Notify",
                    GLib.Variant(
                        "(susssasa{sv}i)",
                        (
                            "Logitech Battery",
                            0,
                            "input-mouse",
                            str(title),
                            str(message),
                            [],
                            {"urgency": GLib.Variant("y", urgency)},
                            int(msecs),
                        ),
                    ),
                    None,
                    Gio.DBusCallFlags.NONE,
                    -1,
                    None,
                    None,
                )
            except Exception:
                pass
            return False

        self._post_to_dbus_thread(_send_notification)

    def cleanup(self):
        if self._loop is not None and self._loop.is_running():
            def _quit_loop():
                if self._loop is not None:
                    self._loop.quit()
                return False

            self._post_to_dbus_thread(_quit_loop)
        if self._thread is not None and self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=1.0)

    def _on_menu_item_triggered(self, item_id):
        with self._lock:
            act = self._action_map.get(item_id)
        if act is not None and act.isEnabled():
            act.trigger()
            self.sync_menu()

    def _on_about_to_show(self):
        self.sync_menu()
        if self._menu is not None:
            self._menu.aboutToShow.emit()

    def _emit_sni_signal(self, signal_name):
        if self._bus is None or self._loop is None:
            return

        def _emit():
            bus = self._bus
            if bus is None:
                return False
            try:
                bus.emit_signal(None, "/StatusNotifierItem", "org.kde.StatusNotifierItem", signal_name, None)
            except Exception:
                pass
            return False

        self._post_to_dbus_thread(_emit)

    def _emit_menu_updated(self, revision):
        bus = self._bus
        if bus is None:
            return False
        try:
            bus.emit_signal(
                None,
                "/MenuBar",
                "com.canonical.dbusmenu",
                "LayoutUpdated",
                GLib.Variant("(ui)", (revision, 0)),
            )
        except Exception:
            pass
        return False

    def _emit_items_properties_updated(self, updated_items, removed_items):
        bus = self._bus
        if bus is None:
            return False
        try:
            enc_updated = [(iid, self._encode_props(props, set())) for iid, props in updated_items]
            bus.emit_signal(
                None,
                "/MenuBar",
                "com.canonical.dbusmenu",
                "ItemsPropertiesUpdated",
                GLib.Variant("(a(ia{sv})a(ias))", (enc_updated, removed_items)),
            )
        except Exception:
            pass
        return False

    def _run_dbus_loop(self, ready):
        ctx = GLib.MainContext.new()
        ctx.push_thread_default()
        self._ctx = ctx
        self._loop = GLib.MainLoop.new(ctx, False)
        self._registered = False
        try:
            self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            sni_iface = Gio.DBusNodeInfo.new_for_xml(_SNI_XML).interfaces[0]
            menu_iface = Gio.DBusNodeInfo.new_for_xml(_DBUSMENU_XML).interfaces[0]
            register_fn = getattr(self._bus, "register_object_with_closures2", self._bus.register_object)
            self._sni_reg_id = register_fn(
                "/StatusNotifierItem", sni_iface, self._handle_sni_call, self._handle_sni_prop, None
            )
            self._menu_reg_id = register_fn(
                "/MenuBar", menu_iface, self._handle_menu_call, self._handle_menu_prop, None
            )
            self._bus.call_sync(
                "org.kde.StatusNotifierWatcher",
                "/StatusNotifierWatcher",
                "org.kde.StatusNotifierWatcher",
                "RegisterStatusNotifierItem",
                GLib.Variant("(s)", (self._bus.get_unique_name(),)),
                None,
                Gio.DBusCallFlags.NONE,
                -1,
                None,
            )
            self._registered = True
        except Exception:
            self._registered = False
        finally:
            ready.set()
        if self._registered:
            self._loop.run()
        if self._bus is not None:
            if self._sni_reg_id:
                self._bus.unregister_object(self._sni_reg_id)
                self._sni_reg_id = 0
            if self._menu_reg_id:
                self._bus.unregister_object(self._menu_reg_id)
                self._menu_reg_id = 0
        self._bus = None
        self._loop = None
        self._ctx = None
        self._registered = False
        ctx.pop_thread_default()

    def _handle_sni_prop(self, _conn, _sender, _path, _iface, prop):
        if prop == "Category":
            return GLib.Variant("s", "ApplicationStatus")
        if prop == "Id":
            return GLib.Variant("s", "zzz_logitech_battery")
        if prop == "Title":
            return GLib.Variant("s", "Logitech Battery")
        if prop == "Status":
            return GLib.Variant("s", "Active")
        if prop == "WindowId":
            return GLib.Variant("u", 0)
        if prop == "ItemIsMenu":
            return GLib.Variant("b", True)
        if prop == "Menu":
            return GLib.Variant("o", "/MenuBar")
        if prop in ("IconName", "OverlayIconName", "AttentionIconName", "AttentionMovieName"):
            return GLib.Variant("s", "")
        if prop in ("OverlayIconPixmap", "AttentionIconPixmap"):
            return GLib.Variant("a(iiay)", [])
        if prop == "IconPixmap":
            with self._lock:
                pix = [self._icon_argb] if self._icon_argb is not None else []
            return GLib.Variant("a(iiay)", pix)
        if prop == "ToolTip":
            with self._lock:
                title, body = self._tooltip
            return GLib.Variant("(sa(iiay)ss)", ("", [], title, body))
        return None

    def _handle_sni_call(self, _conn, _sender, _path, _iface, method, _params, inv):
        if method == "SecondaryActivate":
            self.activated.emit(QtWidgets.QSystemTrayIcon.ActivationReason.MiddleClick)
        inv.return_value(None)

    def _handle_menu_prop(self, _conn, _sender, _path, _iface, prop):
        if prop == "Version":
            return GLib.Variant("u", 3)
        if prop == "TextDirection":
            return GLib.Variant("s", "ltr")
        if prop == "Status":
            return GLib.Variant("s", "normal")
        if prop == "IconThemePath":
            return GLib.Variant("as", [])
        return None

    @staticmethod
    def _encode_props(props, prop_filter):
        out = {}
        for k, v in props.items():
            if prop_filter and k not in prop_filter:
                continue
            if k in ("enabled", "visible"):
                out[k] = GLib.Variant("b", bool(v))
            elif k == "toggle-state":
                out[k] = GLib.Variant("i", int(v))
            elif k == "icon-data":
                out[k] = GLib.Variant("ay", v)
            else:
                out[k] = GLib.Variant("s", str(v))
        return out

    def _build_layout_tuple(self, nodes, node_id, depth, prop_filter):
        props, child_ids = nodes.get(node_id, ({}, []))
        encoded = self._encode_props(props, prop_filter)
        children = []
        if depth != 0:
            next_depth = depth - 1 if depth > 0 else -1
            for cid in child_ids:
                children.append(self._build_layout_variant(nodes, cid, next_depth, prop_filter))
        return (node_id, encoded, children)

    def _build_layout_variant(self, nodes, node_id, depth, prop_filter):
        return GLib.Variant("(ia{sv}av)", self._build_layout_tuple(nodes, node_id, depth, prop_filter))

    def _handle_menu_call(self, _conn, _sender, _path, _iface, method, params, inv):
        if method == "GetLayout":
            parent_id, depth, prop_filter = params.unpack()
            with self._lock:
                rev = self._menu_revision
                nodes = dict(self._menu_nodes)
            layout_tuple = self._build_layout_tuple(nodes, parent_id, depth, set(prop_filter))
            inv.return_value(GLib.Variant("(u(ia{sv}av))", (rev, layout_tuple)))
            return
        if method == "GetGroupProperties":
            ids, prop_filter = params.unpack()
            flt = set(prop_filter)
            with self._lock:
                nodes = dict(self._menu_nodes)
            res = []
            for iid in ids:
                if iid in nodes:
                    res.append((iid, self._encode_props(nodes[iid][0], flt)))
            inv.return_value(GLib.Variant("(a(ia{sv}))", (res,)))
            return
        if method == "GetProperty":
            iid, prop_name = params.unpack()
            with self._lock:
                nodes = dict(self._menu_nodes)
            props = nodes.get(iid, ({}, []))[0]
            encoded = self._encode_props(props, {prop_name})
            val = encoded.get(prop_name, GLib.Variant("s", ""))
            inv.return_value(GLib.Variant("(v)", (val,)))
            return
        if method == "AboutToShow":
            (iid,) = params.unpack()
            if iid == 0:
                self._about_to_show.emit()
            inv.return_value(GLib.Variant("(b)", (False,)))
            return
        if method == "AboutToShowGroup":
            (ids,) = params.unpack()
            if 0 in ids:
                self._about_to_show.emit()
            inv.return_value(GLib.Variant("(aiai)", ([], [])))
            return
        if method == "Event":
            iid, event_id, _data, _ts = params.unpack()
            if event_id == "clicked":
                self._menu_triggered.emit(iid)
            inv.return_value(None)
            return
        if method == "EventGroup":
            (events,) = params.unpack()
            for iid, event_id, _data, _ts in events:
                if event_id == "clicked":
                    self._menu_triggered.emit(iid)
            inv.return_value(GLib.Variant("(ai)", ([],)))
            return
        inv.return_value(None)


# 2. Worker Thread for Hardware Read (prevents main GUI thread blocking/freezing)
class QueryWorker(QtCore.QThread):
    result_ready = QtCoreSignal(dict)
    
    def __init__(self, script_path, args=(), timeout_sec=4):
        super().__init__()
        self.script_path = script_path
        self.args = list(args)
        self.timeout_sec = timeout_sec
        
    def run(self):
        try:
            res = subprocess.run(
                ["python3", self.script_path, *self.args],
                capture_output=True,
                text=True,
                timeout=self.timeout_sec
            )
            if res.returncode == 0:
                data = json.loads(res.stdout)
                self.result_ready.emit(data)
            else:
                self.result_ready.emit({"success": False, "error": f"Script failed: {res.stderr}"})
        except subprocess.TimeoutExpired:
            self.result_ready.emit({"success": False, "error": "Query timeout (mouse is likely asleep)"})
        except Exception as e:
            self.result_ready.emit({"success": False, "error": str(e)})


# 3. Preferences Dialog
class SettingsDialog(QtWidgets.QDialog):
    def __init__(self, parent=None, app_instance=None):
        super().__init__(parent)
        self.app = app_instance
        self.setWindowTitle("Preferences — Logitech Battery")
        self.setWindowIcon(QtGui.QIcon.fromTheme("input-mouse"))
        self.setMinimumWidth(460)
        self._refresh_worker = None
        self._refresh_retry_count = 0
        self._refresh_closed = False

        self._initial_snapshot = {
            "charged_threshold": getattr(self.app, "charged_threshold", 95),
            "warning_threshold": self.app.warning_threshold,
            "critical_threshold": self.app.critical_threshold,
            "notify_charged": getattr(self.app, "notify_charged", True),
            "notify_warning": getattr(self.app, "notify_warning", True),
            "notify_critical": getattr(self.app, "notify_critical", True),
            "icon_style": self.app.icon_style,
            "colored_theme": self.app.colored_theme,
            "programmatic_style": self.app.programmatic_style,
            "icon_scale": self.app.icon_scale,
            "horizontal_layout": self.app.horizontal_layout,
            "show_text": self.app.show_text,
            "poll_interval": self.app.poll_interval,
            "autostart_enabled": self.app.autostart_enabled,
            "color_normal": self.app.color_normal,
            "color_warning": self.app.color_warning,
            "color_critical": self.app.color_critical,
            "color_charging": self.app.color_charging,
            "color_empty": getattr(self.app, "color_empty", "#FFFFFF"),
            "track_opacity": getattr(self.app, "track_opacity", 25),
        }
        
        layout = QtWidgets.QVBoxLayout(self)
        self.tabs = QtWidgets.QTabWidget()

        # --- Tab 1: General & Alerts ---
        tab_general = QtWidgets.QWidget()
        gen_layout = QtWidgets.QVBoxLayout(tab_general)
        gen_layout.setSpacing(10)

        thresh_box = QtWidgets.QGroupBox("Battery Thresholds && Notifications")
        thresh_form = QtWidgets.QFormLayout(thresh_box)
        thresh_form.setSpacing(8)

        self.charged_spin = QtWidgets.QSpinBox()
        self.charged_spin.setRange(80, 100)
        self.charged_spin.setValue(getattr(self.app, "charged_threshold", 95))
        self.charged_spin.setSuffix(" %")
        self.charged_spin.setFixedWidth(74)
        self.charged_spin.valueChanged.connect(self.on_thresholds_changed)

        self.warning_spin = QtWidgets.QSpinBox()
        self.warning_spin.setRange(2, 99)
        self.warning_spin.setValue(self.app.warning_threshold)
        self.warning_spin.setSuffix(" %")
        self.warning_spin.setFixedWidth(74)

        self.critical_spin = QtWidgets.QSpinBox()
        self.critical_spin.setRange(1, 98)
        self.critical_spin.setValue(self.app.critical_threshold)
        self.critical_spin.setSuffix(" %")
        self.critical_spin.setFixedWidth(74)

        self.warning_spin.valueChanged.connect(self.on_thresholds_changed)
        self.critical_spin.valueChanged.connect(self.on_thresholds_changed)

        self.notify_charged_check = QtWidgets.QCheckBox("Notify")
        self.notify_charged_check.setToolTip("Show notification when battery reaches full charge threshold")
        self.notify_charged_check.setChecked(getattr(self.app, "notify_charged", True))

        self.notify_warn_check = QtWidgets.QCheckBox("Notify")
        self.notify_warn_check.setToolTip("Show notification when battery drops to warning threshold")
        self.notify_warn_check.setChecked(getattr(self.app, "notify_warning", True))

        self.notify_crit_check = QtWidgets.QCheckBox("Notify")
        self.notify_crit_check.setToolTip("Show notification when battery drops to critical threshold")
        self.notify_crit_check.setChecked(getattr(self.app, "notify_critical", True))

        charged_layout = QtWidgets.QHBoxLayout()
        charged_layout.addWidget(self.charged_spin)
        charged_layout.addWidget(self.notify_charged_check)

        self.tip_btn = QtWidgets.QToolButton()
        self.tip_btn.setIcon(QtGui.QIcon.fromTheme("help-about", QtGui.QIcon.fromTheme("dialog-information")))
        self.tip_btn.setToolTip("Click to view Full Charge Threshold Tip")
        self.tip_btn.setStyleSheet("QToolButton { border: 1px solid #555; border-radius: 4px; padding: 2px; } QToolButton:hover { background: #3d3d3d; }")
        self.tip_btn.clicked.connect(self.show_tip_popup)
        charged_layout.addWidget(self.tip_btn)
        charged_layout.addStretch()

        warn_layout = QtWidgets.QHBoxLayout()
        warn_layout.addWidget(self.warning_spin)
        warn_layout.addWidget(self.notify_warn_check)
        warn_layout.addStretch()

        crit_layout = QtWidgets.QHBoxLayout()
        crit_layout.addWidget(self.critical_spin)
        crit_layout.addWidget(self.notify_crit_check)
        crit_layout.addStretch()

        thresh_form.addRow("Full Charge:", charged_layout)
        thresh_form.addRow("Warning (Orange):", warn_layout)
        thresh_form.addRow("Critical (Red):", crit_layout)
        gen_layout.addWidget(thresh_box)

        beh_box = QtWidgets.QGroupBox("Monitoring && Startup")
        beh_form = QtWidgets.QFormLayout(beh_box)
        beh_form.setSpacing(8)

        self.interval_combo = QtWidgets.QComboBox()
        self.interval_combo.addItems(["5 Seconds", "10 Seconds", "30 Seconds", "60 Seconds"])
        interval_map = {5: 0, 10: 1, 30: 2, 60: 3}
        self.interval_combo.setCurrentIndex(interval_map.get(self.app.poll_interval, 1))

        self.autostart_check = QtWidgets.QCheckBox("Start monitor automatically on login")
        self.autostart_check.setChecked(self.app.autostart_enabled)

        beh_form.addRow("Update Interval:", self.interval_combo)
        beh_form.addRow("", self.autostart_check)
        gen_layout.addWidget(beh_box)
        gen_layout.addStretch()

        # --- Tab 2: Appearance ---
        tab_appearance = QtWidgets.QWidget()
        app_layout = QtWidgets.QVBoxLayout(tab_appearance)
        app_layout.setSpacing(10)

        icon_box = QtWidgets.QGroupBox("Tray Icon")
        icon_form = QtWidgets.QFormLayout(icon_box)
        icon_form.setSpacing(8)

        self.layout_combo = QtWidgets.QComboBox()
        self.layout_combo.addItems(["Vertical Layout", "Horizontal Layout"])
        self.layout_combo.setCurrentIndex(1 if self.app.horizontal_layout else 0)

        self.source_combo = QtWidgets.QComboBox()
        self.source_combo.addItems(["Programmatic Drawing", "Colored SVG Icons"])
        self.source_combo.setCurrentIndex(self.app.icon_style)

        self.theme_combo = QtWidgets.QComboBox()
        self.theme_combo.addItems([
            "Dynamic Colors (Green -> Blue -> Orange -> Red)",
            "Amber", "Blue", "Cyan", "Green", "Indigo",
            "Lime", "Orange", "Pink", "Purple", "Red", "Teal", "Yellow"
        ])
        self.theme_combo.setCurrentIndex(self.app.colored_theme)

        self.prog_style_combo = QtWidgets.QComboBox()
        self.prog_style_combo.addItems([
            "Solid Continuous",
            "Segmented (3 Blocks)",
            "Minimalist Outline",
            "Rounded Capsule",
            "Rainbow Gradient",
            "Circular Ring Gauge"
        ])
        self.prog_style_combo.setCurrentIndex(self.app.programmatic_style)
        self.source_combo.currentIndexChanged.connect(self.update_theme_combo_state)

        self.icon_scale_spin = QtWidgets.QSpinBox()
        self.icon_scale_spin.setRange(70, 140)
        self.icon_scale_spin.setValue(self.app.icon_scale)
        self.icon_scale_spin.setSuffix(" %")
        self.icon_scale_spin.setSingleStep(5)
        self.icon_scale_spin.setFixedWidth(78)

        self.text_check = QtWidgets.QCheckBox("Show Percentage Text")
        self.text_check.setChecked(self.app.show_text)

        scale_row = QtWidgets.QHBoxLayout()
        scale_row.addWidget(self.icon_scale_spin)
        scale_row.addWidget(self.text_check)
        scale_row.addStretch()

        self.layout_combo.currentIndexChanged.connect(self.preview_settings)
        self.source_combo.currentIndexChanged.connect(self.preview_settings)
        self.theme_combo.currentIndexChanged.connect(self.preview_settings)
        self.prog_style_combo.currentIndexChanged.connect(self.preview_settings)
        self.text_check.toggled.connect(self.preview_settings)
        self.icon_scale_spin.valueChanged.connect(self.preview_icon_only)

        icon_form.addRow("Icon Source:", self.source_combo)
        icon_form.addRow("Orientation:", self.layout_combo)
        icon_form.addRow("Programmatic Style:", self.prog_style_combo)
        icon_form.addRow("SVG Color Theme:", self.theme_combo)
        icon_form.addRow("Visual Scale:", scale_row)
        app_layout.addWidget(icon_box)

        color_box = QtWidgets.QGroupBox("State Colors")
        color_grid = QtWidgets.QGridLayout(color_box)
        color_grid.setHorizontalSpacing(10)
        color_grid.setVerticalSpacing(8)
        color_grid.setColumnMinimumWidth(2, 74)
        color_grid.setColumnStretch(4, 1)

        self.color_normal_val = self.app.color_normal
        self.color_warning_val = self.app.color_warning
        self.color_critical_val = self.app.color_critical
        self.color_charging_val = self.app.color_charging
        self.color_empty_val = getattr(self.app, "color_empty", "#FFFFFF")

        self.btn_color_normal = QtWidgets.QPushButton(self.color_normal_val)
        self.btn_color_warning = QtWidgets.QPushButton(self.color_warning_val)
        self.btn_color_critical = QtWidgets.QPushButton(self.color_critical_val)
        self.btn_color_charging = QtWidgets.QPushButton(self.color_charging_val)
        self.btn_color_empty = QtWidgets.QPushButton(self.color_empty_val)

        for btn, val in (
            (self.btn_color_normal, self.color_normal_val),
            (self.btn_color_warning, self.color_warning_val),
            (self.btn_color_critical, self.color_critical_val),
            (self.btn_color_charging, self.color_charging_val),
            (self.btn_color_empty, self.color_empty_val),
        ):
            self.update_btn_style(btn, val)
            btn.setFixedWidth(92)

        self.btn_color_normal.clicked.connect(lambda: self.pick_color("color_normal_val", self.btn_color_normal))
        self.btn_color_warning.clicked.connect(lambda: self.pick_color("color_warning_val", self.btn_color_warning))
        self.btn_color_critical.clicked.connect(lambda: self.pick_color("color_critical_val", self.btn_color_critical))
        self.btn_color_charging.clicked.connect(lambda: self.pick_color("color_charging_val", self.btn_color_charging))
        self.btn_color_empty.clicked.connect(lambda: self.pick_color("color_empty_val", self.btn_color_empty))

        lbl_align_l = QtAlignLeft | QtAlignVCenter
        lbl_align_r = QtAlignRight | QtAlignVCenter
        btn_align_l = QtAlignLeft | QtAlignVCenter
        color_grid.addWidget(QtWidgets.QLabel("Normal:", alignment=lbl_align_l), 0, 0)
        color_grid.addWidget(self.btn_color_normal, 0, 1, btn_align_l)
        color_grid.addWidget(QtWidgets.QLabel("Charging:", alignment=lbl_align_r), 0, 2)
        color_grid.addWidget(self.btn_color_charging, 0, 3, btn_align_l)

        color_grid.addWidget(QtWidgets.QLabel("Warning:", alignment=lbl_align_l), 1, 0)
        color_grid.addWidget(self.btn_color_warning, 1, 1, btn_align_l)
        color_grid.addWidget(QtWidgets.QLabel("Critical:", alignment=lbl_align_r), 1, 2)
        color_grid.addWidget(self.btn_color_critical, 1, 3, btn_align_l)

        sep = QtWidgets.QFrame()
        sep.setFrameShape(HLineShape)
        sep.setFrameShadow(SunkenShadow)
        color_grid.addWidget(sep, 2, 0, 1, 5)

        self.btn_color_empty.setToolTip("Applies only to the Circular Ring Gauge icon style")
        lbl_empty_note = QtWidgets.QLabel("(Circular Ring Gauge only)")
        lbl_empty_note.setStyleSheet("color: #8f96a0; font-size: 8.5pt;")

        self.track_opacity_slider = QtWidgets.QSlider(HorizontalOrient)
        self.track_opacity_slider.setRange(0, 100)
        self.track_opacity_slider.setValue(getattr(self.app, "track_opacity", 25))
        self.track_opacity_slider.setTickPosition(SliderTicksBelow)
        self.track_opacity_slider.setTickInterval(10)
        self.track_opacity_slider.setToolTip("Applies only to the Circular Ring Gauge icon style")
        self.lbl_track_opacity = QtWidgets.QLabel(f"{self.track_opacity_slider.value()} %")
        self.lbl_track_opacity.setFixedWidth(36)
        self.track_opacity_slider.valueChanged.connect(self.preview_icon_only)
        self.track_opacity_slider.valueChanged.connect(lambda val: self.lbl_track_opacity.setText(f"{val} %"))

        opacity_row = QtWidgets.QHBoxLayout()
        opacity_row.addWidget(self.track_opacity_slider, 1)
        opacity_row.addWidget(self.lbl_track_opacity)

        color_grid.addWidget(QtWidgets.QLabel("Empty Track:", alignment=lbl_align_l), 3, 0)
        color_grid.addWidget(self.btn_color_empty, 3, 1, btn_align_l)
        color_grid.addWidget(lbl_empty_note, 3, 2, 1, 3)
        color_grid.addWidget(QtWidgets.QLabel("Track Opacity:", alignment=lbl_align_l), 4, 0)
        color_grid.addLayout(opacity_row, 4, 1, 1, 3)

        app_layout.addWidget(color_box)
        app_layout.addStretch()

        # --- Tab 3: Mouse Profiles ---
        tab_profiles = QtWidgets.QWidget()
        prof_tab_layout = QtWidgets.QVBoxLayout(tab_profiles)
        prof_tab_layout.setSpacing(10)

        self.profiles_group = QtWidgets.QGroupBox("Onboard Profiles — Mouse Polling Rate")
        hw_v = QtWidgets.QVBoxLayout(self.profiles_group)
        hw_v.setSpacing(8)

        self.profile_count_spin = QtWidgets.QSpinBox()
        self.profile_count_spin.setFixedWidth(64)
        self.profile_count_spin.valueChanged.connect(self._on_profile_count_changed)
        self.lbl_profile_max = QtWidgets.QLabel("of 5")
        self.active_profile_combo = QtWidgets.QComboBox()
        self.refresh_profiles_btn = QtWidgets.QPushButton("Refresh")
        self.refresh_profiles_btn.setIcon(QtGui.QIcon.fromTheme("view-refresh"))
        self.refresh_profiles_btn.clicked.connect(self.refresh_mouse_profiles)

        top_row = QtWidgets.QHBoxLayout()
        top_row.addWidget(QtWidgets.QLabel("Profiles Available:"))
        top_row.addWidget(self.profile_count_spin)
        top_row.addWidget(self.lbl_profile_max)
        top_row.addSpacing(10)
        top_row.addWidget(QtWidgets.QLabel("Active:"))
        top_row.addWidget(self.active_profile_combo, 1)
        top_row.addWidget(self.refresh_profiles_btn)
        hw_v.addLayout(top_row)

        prof_sub = QtWidgets.QLabel(
            "Assign each onboard profile's hardware polling rate (Hz):"
        )
        prof_sub.setStyleSheet("color: #9aa0a6; font-size: 8.5pt;")
        hw_v.addWidget(prof_sub)

        self.prof_form = QtWidgets.QFormLayout()
        self.prof_form.setSpacing(7)
        hw_v.addLayout(self.prof_form)

        self.profiles_status_lbl = QtWidgets.QLabel("")
        self.profiles_status_lbl.setWordWrap(True)
        self.profiles_status_lbl.setStyleSheet("color: #e74c3c; font-size: 8.5pt;")
        self.profiles_status_lbl.setVisible(False)
        hw_v.addWidget(self.profiles_status_lbl)

        prof_note = QtWidgets.QLabel(
            "Switching profiles from the tray's Onboard Profile menu applies immediately. "
            "Use a lower polling rate (e.g. 250 Hz on Profile 1) for desktop battery life, "
            "and 1000 Hz on a second profile (e.g. GAMES) for responsive play."
        )
        prof_note.setWordWrap(True)
        prof_note.setStyleSheet("color: #9aa0a6; font-size: 8.5pt;")
        hw_v.addWidget(prof_note)
        prof_tab_layout.addWidget(self.profiles_group)

        self.profiles_empty_widget = QtWidgets.QWidget()
        empty_v = QtWidgets.QVBoxLayout(self.profiles_empty_widget)
        self.profiles_empty_lbl = QtWidgets.QLabel(
            "No onboard mouse profiles detected yet.\nWake your mouse and click Refresh to load hardware profiles."
        )
        self.profiles_empty_lbl.setWordWrap(True)
        self.profiles_empty_lbl.setStyleSheet("color: #9aa0a6;")
        self.refresh_empty_btn = QtWidgets.QPushButton("Refresh from Mouse")
        self.refresh_empty_btn.setIcon(QtGui.QIcon.fromTheme("view-refresh"))
        self.refresh_empty_btn.clicked.connect(self.refresh_mouse_profiles)
        empty_btn_row = QtWidgets.QHBoxLayout()
        empty_btn_row.addWidget(self.refresh_empty_btn)
        empty_btn_row.addStretch()
        empty_v.addWidget(self.profiles_empty_lbl)
        empty_v.addLayout(empty_btn_row)
        prof_tab_layout.addWidget(self.profiles_empty_widget)
        prof_tab_layout.addStretch()

        self.profile_rate_combos = {}
        self.profile_row_labels = {}
        self._slot_names = {}
        self._enabled_slots_snapshot = {}
        self._profile_count_touched = False
        self._initial_profile_snapshot = None
        self._populate_profiles_tab()

        self.tabs.addTab(tab_general, QtGui.QIcon.fromTheme("preferences-system"), "General && Alerts")
        self.tabs.addTab(
            tab_appearance,
            QtGui.QIcon.fromTheme("preferences-desktop-theme", QtGui.QIcon.fromTheme("battery-full")),
            "Appearance",
        )
        self.tabs.addTab(tab_profiles, QtGui.QIcon.fromTheme("input-mouse"), "Mouse Profiles")
        layout.addWidget(self.tabs)
        
        if QtVariant == "PyQt5":
            OkButton = QtWidgets.QDialogButtonBox.Ok
            CancelButton = QtWidgets.QDialogButtonBox.Cancel
        else:
            OkButton = QtWidgets.QDialogButtonBox.StandardButton.Ok
            CancelButton = QtWidgets.QDialogButtonBox.StandardButton.Cancel
            
        buttons = QtWidgets.QDialogButtonBox(OkButton | CancelButton)
        buttons.accepted.connect(self.save_settings)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        
        self.validate_thresholds()
        self.update_theme_combo_state()

    def show_tip_popup(self):
        msg = QtWidgets.QMessageBox(self)
        msg.setWindowTitle("Full Charge Threshold Tip")
        if QtVariant == "PyQt5":
            msg.setIcon(QtWidgets.QMessageBox.Information)
        else:
            msg.setIcon(QtWidgets.QMessageBox.Icon.Information)
        html = """
<div style="min-width: 450px; font-size: 10pt; line-height: 1.45;">
  <h3 style="margin-top: 0; margin-bottom: 10px;">Full Charge Threshold</h3>

  <p style="margin-top: 0; margin-bottom: 12px;">
    <b>&bull; No need to wait for 100%</b><br>
    Logitech wireless mice often charge rapidly up to ~90–95%, then slow down into trickle charging to protect Li-ion battery health (or hover around 95–98%). Setting this threshold lets you unplug early without missing a full-cycle reset.
  </p>

  <p style="margin-top: 0; margin-bottom: 12px;">
    <b>&bull; Runtime timer resets</b><br>
    As soon as the battery reaches this threshold or higher, the <i>Runtime</i> tracker automatically resets and begins tracking elapsed time from that moment.
  </p>

  <p style="margin-top: 0; margin-bottom: 4px;">
    <b>&bull; Drain rate estimator resets</b><br>
    Discharge history and the remaining hours estimate (<i>~Xh left est.</i>) reset at this percentage so calculations start fresh for the new discharge cycle.
  </p>
</div>
"""
        msg.setText(html)
        msg.setInformativeText("")
        msg.exec()
        
    def update_theme_combo_state(self):
        is_svg = (self.source_combo.currentIndex() == 1)
        self.theme_combo.setEnabled(is_svg)
        self.prog_style_combo.setEnabled(not is_svg)

    def update_btn_style(self, btn, color_hex):
        btn.setText(color_hex.upper())
        qcol = QtGui.QColor(color_hex)
        lum = (0.299 * qcol.red() + 0.587 * qcol.green() + 0.114 * qcol.blue()) / 255.0
        text_col = "#000000" if lum > 0.5 else "#FFFFFF"
        rgba_str = f"rgba({qcol.red()}, {qcol.green()}, {qcol.blue()}, {qcol.alpha() / 255.0:.2f})"
        btn.setStyleSheet(f"QPushButton {{ background-color: {rgba_str}; color: {text_col}; border: 1px solid #555; border-radius: 4px; padding: 4px; font-weight: bold; }}")

    def pick_color(self, attr_name, btn_target):
        current_hex = getattr(self, attr_name)
        init_color = QtGui.QColor(current_hex)
        init_color.setAlpha(255) # force color picker starting state to be solid
        
        color = QtWidgets.QColorDialog.getColor(init_color, self, "Select Color")
        if color.isValid():
            new_hex = color.name().upper()
            setattr(self, attr_name, new_hex)
            self.update_btn_style(btn_target, new_hex)
            self.preview_settings()

    def validate_thresholds(self):
        charged_val = self.charged_spin.value()
        warn_val = self.warning_spin.value()
        crit_val = self.critical_spin.value()
        if warn_val >= charged_val:
            warn_val = charged_val - 1
            self.warning_spin.blockSignals(True)
            self.warning_spin.setValue(warn_val)
            self.warning_spin.blockSignals(False)
        if crit_val >= warn_val:
            self.critical_spin.blockSignals(True)
            self.critical_spin.setValue(warn_val - 1)
            self.critical_spin.blockSignals(False)

    def on_thresholds_changed(self):
        self.validate_thresholds()
        self.preview_settings()

    def preview_settings(self):
        self.apply_settings(persist=False)

    def preview_icon_only(self):
        """Update icon-only appearance options without rebuilding the full tray menu."""
        self.app.icon_scale = self.icon_scale_spin.value()
        self.app.color_empty = self.color_empty_val
        self.app.track_opacity = self.track_opacity_slider.value()
        self.app.update_icon()

    def apply_settings(self, persist=True):
        charged_val = self.charged_spin.value()
        warn_val = self.warning_spin.value()
        crit_val = self.critical_spin.value()
        horiz_layout = (self.layout_combo.currentIndex() == 1)
        icon_sty = self.source_combo.currentIndex()
        theme_idx = self.theme_combo.currentIndex()
        prog_sty = self.prog_style_combo.currentIndex()
        icon_scale_val = self.icon_scale_spin.value()
        
        interval_vals = [5, 10, 30, 60]
        interval_val = interval_vals[self.interval_combo.currentIndex()]
        
        show_txt = self.text_check.isChecked()
        autostart = self.autostart_check.isChecked()
        notify_charged = self.notify_charged_check.isChecked()
        notify_warn = self.notify_warn_check.isChecked()
        notify_crit = self.notify_crit_check.isChecked()
        
        self.app.charged_threshold = charged_val
        self.app.warning_threshold = warn_val
        self.app.critical_threshold = crit_val
        self.app.notify_charged = notify_charged
        self.app.notify_warning = notify_warn
        self.app.notify_critical = notify_crit
        self.app.icon_style = icon_sty
        self.app.colored_theme = theme_idx
        self.app.programmatic_style = prog_sty
        self.app.icon_scale = icon_scale_val
        self.app.horizontal_layout = horiz_layout
        self.app.show_text = show_txt
        self.app.poll_interval = interval_val
        self.app.autostart_enabled = autostart
        self.app.color_normal = self.color_normal_val
        self.app.color_warning = self.color_warning_val
        self.app.color_critical = self.color_critical_val
        self.app.color_charging = self.color_charging_val
        self.app.color_empty = self.color_empty_val
        self.app.track_opacity = self.track_opacity_slider.value()
        
        if persist:
            self.app.settings.setValue("charged_threshold", charged_val)
            self.app.settings.setValue("warning_threshold", warn_val)
            self.app.settings.setValue("critical_threshold", crit_val)
            self.app.settings.setValue("notify_charged", notify_charged)
            self.app.settings.setValue("notify_warning", notify_warn)
            self.app.settings.setValue("notify_critical", notify_crit)
            self.app.settings.setValue("icon_style", icon_sty)
            self.app.settings.setValue("colored_theme", theme_idx)
            self.app.settings.setValue("programmatic_style", prog_sty)
            self.app.settings.setValue("icon_scale", icon_scale_val)
            self.app.settings.setValue("horizontal_layout", horiz_layout)
            self.app.settings.setValue("show_text", show_txt)
            self.app.settings.setValue("poll_interval", interval_val)
            self.app.settings.setValue("autostart", autostart)
            self.app.settings.setValue("color_normal", self.color_normal_val)
            self.app.settings.setValue("color_warning", self.color_warning_val)
            self.app.settings.setValue("color_critical", self.color_critical_val)
            self.app.settings.setValue("color_charging", self.color_charging_val)
            self.app.settings.setValue("color_empty", self.color_empty_val)
            self.app.settings.setValue("track_opacity", self.app.track_opacity)
            self.app.settings.sync()
            self.app.toggle_autostart(autostart)

        self.app.poll_timer.setInterval(interval_val * 1000)
        self.app.sync_menu_states(sync_dbus=False)
        self.app.refresh_status_display()
        self.app.update_icon()

    def _stop_refresh_worker_updates(self):
        self._refresh_closed = True
        worker = self._refresh_worker
        if worker is not None:
            try:
                worker.result_ready.disconnect(self._on_profiles_refreshed)
            except (TypeError, RuntimeError):
                pass

    def closeEvent(self, event):
        self._stop_refresh_worker_updates()
        super().closeEvent(event)

    def reject(self):
        self._stop_refresh_worker_updates()
        for key, value in self._initial_snapshot.items():
            setattr(self.app, key, value)
        self.app.poll_timer.setInterval(self.app.poll_interval * 1000)
        self.app.sync_menu_states(sync_dbus=False)
        self.app.refresh_status_display()
        self.app.update_icon()
        super().reject()

    def _populate_profiles_tab(self):
        """Populate Tab 3 controls from self.app.profiles cleanly."""
        while self.prof_form.rowCount() > 0:
            self.prof_form.removeRow(0)
        self.profile_rate_combos.clear()
        self.profile_row_labels.clear()
        self._slot_names.clear()
        self._enabled_slots_snapshot = {}
        self._profile_count_touched = False
        self._initial_profile_snapshot = None
        self.profiles_status_lbl.setVisible(False)
        self.profiles_status_lbl.setText("")

        app_profiles = list(getattr(self.app, "profiles", []) or [])
        max_profiles = max(len(app_profiles), int(getattr(self.app, "profile_count", 0) or 0))
        if app_profiles and max_profiles > 0:
            dev_name = getattr(self.app, "device_name", "") or "Logitech Mouse"
            self.profiles_group.setTitle(f"Onboard Profiles — Polling Rate ({dev_name})")
            self.profiles_group.setVisible(True)
            self.profiles_empty_widget.setVisible(False)

            supported_rates = sorted(
                list(getattr(self.app, "supported_report_rates", [1000, 500, 250, 125])),
                reverse=True,
            ) or [1000, 500, 250, 125]
            enabled_map = {int(p["slot"]): bool(p.get("enabled", False)) for p in app_profiles}
            self._enabled_slots_snapshot = dict(enabled_map)
            enabled_slots = [slot for slot, flag in enabled_map.items() if flag]
            init_enabled_count = max(1, len(enabled_slots))
            init_active = getattr(self.app, "active_profile", 1) or 1

            self.profile_count_spin.blockSignals(True)
            self.profile_count_spin.setRange(1, max_profiles)
            self.profile_count_spin.setValue(min(init_enabled_count, max_profiles))
            self.profile_count_spin.blockSignals(False)
            self.lbl_profile_max.setText(f"of {max_profiles}")

            init_rates = {}
            for p in app_profiles:
                slot = int(p["slot"])
                pname = p.get("name") or f"Profile {slot}"
                self._slot_names[slot] = pname
                combo = QtWidgets.QComboBox()
                for hz in supported_rates:
                    combo.addItem(f"{hz} Hz", hz)
                raw_rate = p.get("report_rate_hz")
                rate_val = int(raw_rate) if raw_rate is not None else supported_rates[0]
                idx = combo.findData(rate_val)
                if idx >= 0:
                    combo.setCurrentIndex(idx)
                init_rates[slot] = int(combo.currentData()) if combo.currentData() is not None else supported_rates[0]
                lbl_text = (
                    f"Profile {slot} Polling Rate:"
                    if pname == f"Profile {slot}"
                    else f"Profile {slot} ({pname}) Polling Rate:"
                )
                lbl_widget = QtWidgets.QLabel(lbl_text)
                self.profile_rate_combos[slot] = combo
                self.profile_row_labels[slot] = lbl_widget
                self.prof_form.addRow(lbl_widget, combo)

            self._initial_profile_snapshot = {
                "enabled_count": init_enabled_count,
                "enabled": dict(enabled_map),
                "active_profile": init_active,
                "rates": init_rates,
            }
            self._apply_profile_enable_state(self.profile_count_spin.value(), preserve_snapshot=True)
            act_idx = self.active_profile_combo.findData(init_active)
            if act_idx >= 0:
                self.active_profile_combo.setCurrentIndex(act_idx)
        else:
            self.profiles_group.setVisible(False)
            self.profiles_empty_widget.setVisible(True)

    def refresh_mouse_profiles(self):
        """Fetch current onboard profiles from the mouse asynchronously for Tab 3."""
        if self._refresh_closed:
            return
        if self._refresh_worker is not None:
            try:
                if self._refresh_worker.isRunning():
                    return
            except RuntimeError:
                self._refresh_worker = None
        if hasattr(self.app, "_any_worker_running") and self.app._any_worker_running():
            if self._refresh_retry_count < 20:
                self._refresh_retry_count += 1
                self.refresh_profiles_btn.setEnabled(False)
                self.refresh_empty_btn.setEnabled(False)
                self.refresh_empty_btn.setText("Refreshing...")
                QtCore.QTimer.singleShot(150, self.refresh_mouse_profiles)
                return
            self._refresh_retry_count = 0
            self.refresh_profiles_btn.setEnabled(True)
            self.refresh_empty_btn.setEnabled(True)
            self.refresh_empty_btn.setText("Refresh from Mouse")
            msg = "Device is busy with another query. Please try Refresh again."
            self.profiles_empty_lbl.setText(msg)
            self.profiles_status_lbl.setText(msg)
            self.profiles_status_lbl.setVisible(True)
            return
        self._refresh_retry_count = 0
        self.profiles_status_lbl.setVisible(False)
        self.refresh_profiles_btn.setEnabled(False)
        self.refresh_empty_btn.setEnabled(False)
        self.refresh_empty_btn.setText("Refreshing...")
        worker = QueryWorker(self.app.query_script, args=("--get-profiles",), timeout_sec=6)
        self._refresh_worker = worker
        worker.result_ready.connect(self._on_profiles_refreshed)
        worker.finished.connect(self._clear_refresh_worker)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _clear_refresh_worker(self):
        self._refresh_worker = None
        if hasattr(self.app, "_dispatch_pending_task"):
            self.app._dispatch_pending_task()

    def _on_profiles_refreshed(self, result):
        """Handle completion of an asynchronous mouse profile reload in SettingsDialog."""
        if self._refresh_closed:
            return
        self.refresh_profiles_btn.setEnabled(True)
        self.refresh_empty_btn.setEnabled(True)
        self.refresh_empty_btn.setText("Refresh from Mouse")
        if result.get("success", False):
            self.app._update_profile_state(result)
            self.app.sync_menu_states()
            self._populate_profiles_tab()
        else:
            err_text = f"Could not read onboard profiles: {result.get('error', 'Device not connected')}\nWake your mouse and click Refresh."
            self.profiles_empty_lbl.setText(err_text)
            self.profiles_status_lbl.setText(err_text)
            self.profiles_status_lbl.setVisible(True)

    def _apply_profile_enable_state(self, count, preserve_snapshot=False):
        """Enable per-profile rows from either the snapshot (non-contiguous safe) or 1..count."""
        if not self.profile_rate_combos:
            return
        prev_active = self.active_profile_combo.currentData()
        self.active_profile_combo.blockSignals(True)
        self.active_profile_combo.clear()
        for slot in sorted(self.profile_rate_combos):
            if preserve_snapshot and self._enabled_slots_snapshot:
                active_slot = bool(self._enabled_slots_snapshot.get(slot, False))
            else:
                active_slot = (slot <= count)
            self.profile_rate_combos[slot].setEnabled(active_slot)
            self.profile_row_labels[slot].setEnabled(active_slot)
            if active_slot:
                pname = self._slot_names.get(slot, f"Profile {slot}")
                item_label = pname if pname == f"Profile {slot}" else f"{slot}: {pname}"
                self.active_profile_combo.addItem(item_label, slot)
        if prev_active is not None:
            idx = self.active_profile_combo.findData(prev_active)
            if idx >= 0:
                self.active_profile_combo.setCurrentIndex(idx)
        self.active_profile_combo.blockSignals(False)

    def _on_profile_count_changed(self, count):
        """Enable per-profile rows up to `count` cleanly and refresh Active Profile dropdown."""
        self._profile_count_touched = True
        self._apply_profile_enable_state(count, preserve_snapshot=False)

    def save_settings(self):
        self._stop_refresh_worker_updates()
        self.apply_settings(persist=True)
        if self._initial_profile_snapshot is not None and self.profile_rate_combos:
            new_count = self.profile_count_spin.value()
            new_active = int(self.active_profile_combo.currentData() or 1)
            new_rates = {
                slot: int(combo.currentData())
                for slot, combo in self.profile_rate_combos.items()
                if combo.currentData() is not None
            }
            if self._profile_count_touched:
                new_enabled = {slot: (slot <= new_count) for slot in sorted(self.profile_rate_combos)}
            else:
                new_enabled = {
                    slot: bool(self._enabled_slots_snapshot.get(slot, False))
                    for slot in sorted(self.profile_rate_combos)
                }
            if (
                new_enabled != self._initial_profile_snapshot["enabled"]
                or new_active != self._initial_profile_snapshot["active_profile"]
                or new_rates != self._initial_profile_snapshot["rates"]
            ):
                spec = {
                    "active_profile": new_active,
                    "profiles": [
                        {
                            "slot": slot,
                            "enabled": new_enabled[slot],
                            "report_rate_hz": new_rates.get(slot, self._initial_profile_snapshot["rates"].get(slot)),
                        }
                        for slot in sorted(self.profile_rate_combos)
                    ],
                }
                self.app.apply_hardware_profiles(spec)
        self.accept()


# 4. Main Tray Application Class
class LogitechBatteryTrayApp(QtWidgets.QApplication):
    def __init__(self, argv):
        if setproctitle is not None:
            try:
                setproctitle.setproctitle("Logitech Battery")
            except Exception:
                pass
        super().__init__(argv)
        self.setApplicationName("zzz_logitech_battery")
        self.setApplicationDisplayName("Logitech Battery")
        self.setDesktopFileName("logitech-battery-tray")
        self.setWindowIcon(QtGui.QIcon.fromTheme("logitech-battery-tray", QtGui.QIcon.fromTheme("input-mouse")))
        self.setQuitOnLastWindowClosed(False)
        
        # Paths setup
        self.script_dir = os.path.dirname(os.path.abspath(__file__))
        self.query_script = os.path.join(self.script_dir, "get_battery.py")
        
        # Load persistent configuration
        self.settings = QtCore.QSettings("logitech-battery-tray", "Settings")
        self.horizontal_layout = self.settings.value("horizontal_layout", False, type=bool)
        
        raw_style = self.settings.value("icon_style", 0, type=int)
        self.icon_style = 1 if raw_style in (1, 2) else 0

        self.theme_colors = [
            "dynamic", "amber", "blue", "cyan", "green", "indigo",
            "lime", "orange", "pink", "purple", "red", "teal", "yellow"
        ]
        self.colored_theme = _clamp(
            self.settings.value("colored_theme", 0, type=int),
            0,
            len(self.theme_colors) - 1,
        )
        self.show_text = self.settings.value("show_text", False, type=bool)
        raw_interval = self.settings.value("poll_interval", 10, type=int)
        self.poll_interval = raw_interval if raw_interval in (5, 10, 30, 60) else 10
        self.autostart_enabled = self.settings.value("autostart", False, type=bool)
        self.charged_threshold = _clamp(self.settings.value("charged_threshold", 95, type=int), 80, 100)
        self.warning_threshold = _clamp(
            self.settings.value("warning_threshold", 20, type=int),
            2,
            self.charged_threshold - 1,
        )
        self.critical_threshold = _clamp(
            self.settings.value("critical_threshold", 14, type=int),
            1,
            self.warning_threshold - 1,
        )
        self.notify_charged = self.settings.value("notify_charged", True, type=bool)
        self.notify_warning = self.settings.value("notify_warning", True, type=bool)
        self.notify_critical = self.settings.value("notify_critical", True, type=bool)
        self.icon_scale = _clamp(self.settings.value("icon_scale", 100, type=int), 70, 140)
        
        # Status colors configuration
        self.color_normal = self.settings.value("color_normal", "#E0E0E0", type=str)
        self.color_warning = self.settings.value("color_warning", "#F39C12", type=str)
        self.color_critical = self.settings.value("color_critical", "#FF6B6B", type=str)
        self.color_charging = self.settings.value("color_charging", "#2ECC71", type=str)
        self.color_empty = self.settings.value("color_empty", "#FFFFFF", type=str)
        
        # Clean any old #AARRGGBB hex codes to #RRGGBB
        if len(self.color_empty) == 9:
            self.color_empty = "#" + self.color_empty[3:]
            
        self.track_opacity = _clamp(self.settings.value("track_opacity", 25, type=int), 0, 100)
        
        # Load charged timestamp (float or None)
        self.last_charged_time = self.settings.value("last_charged_time", 0.0, type=float)
        
        # Load programmatic style (0=solid, 1=segmented, 2=minimalist, 3=capsule, 4=gradient, 5=ring)
        self.programmatic_style = _clamp(self.settings.value("programmatic_style", 0, type=int), 0, 5)

        # Set Breeze or Fusion native widget style
        if "Breeze" in QtWidgets.QStyleFactory.keys():
            base_style = QtWidgets.QStyleFactory.create("Breeze")
        else:
            base_style = QtWidgets.QStyleFactory.create("Fusion")
        if base_style is not None:
            self.setStyle(base_style)


        # State variables
        self.battery_percentage = 0
        self.is_charging = False
        self.status_code = 0
        self.query_success = False
        self.device_name = "Logitech Device"
        self.error_details = "Initializing..."
        
        # Debounce filter state
        self.last_percentage = 0
        self.last_charging = False
        self.has_valid_data = False
        self.is_debouncing = False
        self._debounce_attempts = 0
        self.debounce_target_percentage = 0
        self.debounce_target_charging = False
        self.debounce_target_status_code = 0
        
        # Thread worker setup & serialization state
        self.worker = None
        self.hw_worker = None
        self._pending_hw_task = None
        self._pending_query_rate = False
        self._rate_probed = False
        self._sni_retry_count = 0
        self._svg_text_cache = {}
        self._rendered_icon_cache = {}
        self._theme_icons = {}
        self.current_report_rate_hz = None
        self.supported_report_rates = [1000, 500, 250, 125]
        self.active_profile = None
        self.profile_count = 0
        self.profiles = []
        
        # History and smart estimator setup
        try:
            raw_history = json.loads(self.settings.value("battery_history", "[]"))
            if isinstance(raw_history, list):
                self.battery_history = [
                    p for p in raw_history
                    if isinstance(p, dict)
                    and isinstance(p.get("percent"), (int, float))
                    and isinstance(p.get("active_seconds"), (int, float))
                ]
            else:
                self.battery_history = []
        except Exception:
            self.battery_history = []

        now = time.time()
        saved_rate = self.settings.value("learned_drain_rate", DEFAULT_DRAIN_RATE, type=float)
        self.learned_drain_rate = _clamp(saved_rate, MIN_DRAIN_RATE, MAX_DRAIN_RATE)
        self.cycle_active_seconds = max(0.0, self.settings.value("cycle_active_seconds", 0.0, type=float))
        self.cycle_start_percent = _clamp(self.settings.value("cycle_start_percent", 100, type=int), 0, 100)

        saved_poll_time = self.settings.value("last_poll_time", 0.0, type=float)
        self.last_poll_time = saved_poll_time if 0.0 < saved_poll_time <= now else now
        self._last_poll_persisted_time = now

        saved_chg_time = self.settings.value("charge_start_time", 0.0, type=float)
        self.charge_start_time = saved_chg_time if 0.0 < saved_chg_time <= now else 0.0

        saved_chg_pct = self.settings.value("charge_start_percent", -1, type=int)
        self.charge_start_percent = saved_chg_pct if 0 <= saved_chg_pct <= 100 else None
        self.charge_samples = []

        # Notification alert latch states (prevent repeat notification spam)
        self._alerted_critical = False
        self._alerted_warning = False
        self._alerted_charged = False
        
        # Initialize UI Components
        self.init_tray()
        self.aboutToQuit.connect(self.save_runtime_state)
        
        # Polling Timer Setup
        self.poll_timer = QtCore.QTimer(self)
        self.poll_timer.timeout.connect(self.start_query)
        self.poll_timer.start(self.poll_interval * 1000)
        
        # Trigger initial query
        self.start_query()

    def make_battery_bar(self, percentage, is_charging=False, width=10):
        clamped = max(0, min(100, int(percentage)))
        if clamped > 0:
            filled = max(1, round((clamped / 100.0) * width))
        else:
            filled = 0
        empty = width - filled
        return "█" * filled + "░" * empty

    def get_battery_status_icon(self, percentage, is_charging):
        crit_thresh = getattr(self, "critical_threshold", 14)
        warn_thresh = getattr(self, "warning_threshold", 20)

        if not getattr(self, "has_valid_data", False) and percentage == 0:
            color_hex = "#7F8C8D"
        elif is_charging:
            color_hex = getattr(self, "color_charging", "#2ECC71")
        elif percentage <= crit_thresh:
            color_hex = getattr(self, "color_critical", "#FF6B6B")
        elif percentage <= warn_thresh:
            color_hex = getattr(self, "color_warning", "#F39C12")
        else:
            color_hex = getattr(self, "color_normal", "#E0E0E0")

        # Select corresponding SVG icon level (matching update_icon cutoffs)
        if is_charging:
            filename = "battery-charging-green.svg"
        elif percentage <= crit_thresh:
            filename = "battery-empty-green.svg"
        elif percentage <= warn_thresh:
            filename = "battery-low-green.svg"
        elif percentage >= 80:
            filename = "battery-full-green.svg"
        else:
            filename = "battery-half-green.svg"

        # Always render vertical (is_horizontal=False) with condition color
        try:
            return self.load_svg_icon(filename, False, False, color_override=color_hex)
        except Exception:
            svg_path = os.path.join(self.script_dir, "icons", filename)
            if os.path.exists(svg_path):
                return QtGui.QIcon(svg_path)
            return QtGui.QIcon.fromTheme("battery-charging" if is_charging else ("battery-good" if percentage >= 50 else "battery-low"))

    def get_checkbox_icon(self, checked):
        # Always draw clean vector checkbox to ensure reliable distinction across all icon themes
        pix = QtGui.QPixmap(24, 24)
        pix.fill(QtGui.QColor(0, 0, 0, 0))

        p = QtGui.QPainter(pix)
        p.setRenderHint(AntialiasingHint)
        rect = QtCore.QRectF(3, 3, 18, 18)
        if checked:
            p.setBrush(QtGui.QBrush(QtGui.QColor("#2ecc71")))
            p.setPen(NoPen)
            p.drawRoundedRect(rect, 4, 4)
            pen = QtGui.QPen(QtGui.QColor("#ffffff"), 2.2)
            pen.setCapStyle(RoundCap)
            pen.setJoinStyle(RoundJoin)
            p.setPen(pen)
            p.drawLine(QtCore.QPointF(7, 12), QtCore.QPointF(10.5, 15.5))
            p.drawLine(QtCore.QPointF(10.5, 15.5), QtCore.QPointF(17, 8.5))
        else:
            pen = QtGui.QPen(QtGui.QColor("#888888"), 1.8)
            p.setPen(pen)
            p.setBrush(NoBrush)
            p.drawRoundedRect(rect, 4, 4)
        p.end()
        return QtGui.QIcon(pix)

    def init_tray(self):
        # Cache theme icons once to avoid repeated lookups during periodic refreshes
        self._theme_icons = {
            "mouse": QtGui.QIcon.fromTheme("input-mouse"),
            "clock": QtGui.QIcon.fromTheme("preferences-system-time", QtGui.QIcon.fromTheme("clock")),
            "monitor": QtGui.QIcon.fromTheme("utilities-system-monitor", QtGui.QIcon.fromTheme("preferences-system-time")),
            "charging": QtGui.QIcon.fromTheme("battery-charging", QtGui.QIcon.fromTheme("weather-storm")),
            "recent": QtGui.QIcon.fromTheme("document-open-recent", QtGui.QIcon.fromTheme("preferences-system-time")),
            "refresh": QtGui.QIcon.fromTheme("view-refresh"),
            "profile": QtGui.QIcon.fromTheme("input-gaming", QtGui.QIcon.fromTheme("input-mouse")),
            "interval": QtGui.QIcon.fromTheme("appointment-recurring", QtGui.QIcon.fromTheme("preferences-system-time")),
            "rate": QtGui.QIcon.fromTheme("speedometer", QtGui.QIcon.fromTheme("input-mouse")),
            "prefs": QtGui.QIcon.fromTheme("preferences-system", QtGui.QIcon.fromTheme("configure")),
            "quit": QtGui.QIcon.fromTheme("application-exit"),
        }

        # Create System Tray Icon (prefer native SNI with ItemIsMenu=True on Linux/Wayland)
        if _can_use_native_sni():
            self.tray_icon = NativeStatusNotifierTray(self)
        else:
            self.tray_icon = QtWidgets.QSystemTrayIcon(self)
        self.update_icon()
        
        # Construct Context Menu
        self.menu = QtWidgets.QMenu()
        
        # 1. Device Status Section
        self.menu.addSection("DEVICE STATUS")
        
        self.header_action = QActionClass("Logitech Device", self.menu)
        self.header_action.setIcon(self._theme_icons["mouse"])
        self.menu.addAction(self.header_action)
        
        self.status_action = QActionClass("Querying state...", self.menu)
        self.status_action.setIcon(self.get_battery_status_icon(0, False))
        self.menu.addAction(self.status_action)
        
        self.time_left_action = QActionClass("Calculating time left...", self.menu)
        self.time_left_action.setIcon(self._theme_icons["clock"])
        self.menu.addAction(self.time_left_action)

        self.drain_rate_action = QActionClass("--%/hr", self.menu)
        self.drain_rate_action.setIcon(self._theme_icons["monitor"])
        self.drain_rate_action.setVisible(False)
        self.menu.addAction(self.drain_rate_action)
        
        self.state_action = QActionClass("Charging", self.menu)
        self.state_action.setIcon(self._theme_icons["charging"])
        self.state_action.setVisible(False)
        self.menu.addAction(self.state_action)
        
        self.time_on_battery_action = QActionClass("Runtime: Unknown", self.menu)
        self.time_on_battery_action.setIcon(self._theme_icons["recent"])
        self.menu.addAction(self.time_on_battery_action)
        
        self.menu.addSeparator()
        
        # 2. Refresh Action
        self.refresh_action = QActionClass("Refresh Now", self.menu)
        self.refresh_action.setIcon(self._theme_icons["refresh"])
        self.refresh_action.triggered.connect(lambda: self.start_query(include_rate=True))
        self.menu.addAction(self.refresh_action)
        
        self.menu.addSeparator()
        
        # 3. Controls Section
        self.menu.addSection("CONTROLS")

        self.profile_menu = self.menu.addMenu("Onboard Profile")
        self.profile_menu.setIcon(self._theme_icons["profile"])
        self.profile_group = QtGui.QActionGroup(self.profile_menu)
        self.profile_actions = []
        for slot in range(1, 6):
            act = QActionClass(f"Profile {slot}", self.profile_menu)
            act.setData(slot)
            act.setCheckable(True)
            act.setChecked(False)
            act.setVisible(False)
            act.triggered.connect(lambda checked=False, s=slot: self.set_active_profile(s))
            self.profile_group.addAction(act)
            self.profile_menu.addAction(act)
            self.profile_actions.append(act)
        self.profile_menu.menuAction().setVisible(False)
        
        self.interval_menu = self.menu.addMenu("Update Interval")
        self.interval_menu.setIcon(self._theme_icons["interval"])
        self.interval_group = QtGui.QActionGroup(self.interval_menu)
        
        intervals = [5, 10, 30, 60]
        for sec in intervals:
            act = QActionClass(f"{sec} Seconds", self.interval_menu)
            act.setData(sec)
            act.setCheckable(True)
            act.setChecked(self.poll_interval == sec)
            act.triggered.connect(lambda checked, s=sec: self.set_interval(s))
            self.interval_group.addAction(act)
            self.interval_menu.addAction(act)

        self.report_rate_menu = self.menu.addMenu("Polling Rate")
        self.report_rate_menu.setIcon(self._theme_icons["rate"])
        self.report_rate_group = QtGui.QActionGroup(self.report_rate_menu)
        for hz in (1000, 500, 250, 125):
            act = QActionClass(f"{hz} Hz", self.report_rate_menu)
            act.setData(hz)
            act.setCheckable(True)
            act.setChecked(False)
            act.triggered.connect(lambda checked, rate=hz: self.set_report_rate(rate))
            self.report_rate_group.addAction(act)
            self.report_rate_menu.addAction(act)
            
        # 4. Autostart checkbox
        self.action_autostart = QActionClass("Start on Boot", self.menu)
        self.action_autostart.setIcon(self.get_checkbox_icon(self.autostart_enabled))
        self.action_autostart.triggered.connect(lambda checked=False: self.toggle_autostart(not self.autostart_enabled))
        self.menu.addAction(self.action_autostart)
        
        # 5. Preferences settings panel launcher
        self.prefs_action = QActionClass("Preferences...", self.menu)
        self.prefs_action.setIcon(self._theme_icons["prefs"])
        self.prefs_action.triggered.connect(self.show_preferences)
        self.menu.addAction(self.prefs_action)
        
        self.menu.addSeparator()
        
        # 6. Quit Action
        self.quit_action = QActionClass("Quit Monitor", self.menu)
        self.quit_action.setIcon(self._theme_icons["quit"])
        self.quit_action.triggered.connect(self.quit)
        self.menu.addAction(self.quit_action)
        
        # Assign menu and show tray; fall back to QSystemTrayIcon if native SNI registration fails
        self.tray_icon.setContextMenu(self.menu)
        self.tray_icon.show()
        if isinstance(self.tray_icon, NativeStatusNotifierTray) and not self.tray_icon.is_registered():
            self.tray_icon.cleanup()
            self.tray_icon = QtWidgets.QSystemTrayIcon(self)
            self.update_icon()
            self.tray_icon.setContextMenu(self.menu)
            self.tray_icon.show()
        
        # Open menu on left-click fallback (QSystemTrayIcon) and refresh on middle-click / menu open
        self.tray_icon.activated.connect(self.on_tray_activated)
        self.menu.aboutToShow.connect(lambda: self.start_query(include_rate=True))

        # Retry native SNI once watcher appears if launched early during login
        if (
            isinstance(self.tray_icon, QtWidgets.QSystemTrayIcon)
            and _HAS_GIO_DBUS
            and sys.platform.startswith("linux")
            and os.environ.get("QT_QPA_PLATFORM") != "offscreen"
        ):
            QtCore.QTimer.singleShot(3000, self._maybe_upgrade_to_native_sni)

    def _maybe_upgrade_to_native_sni(self):
        if not isinstance(self.tray_icon, QtWidgets.QSystemTrayIcon):
            return
        if _can_use_native_sni():
            native = NativeStatusNotifierTray(self)
            native.setContextMenu(self.menu)
            native.activated.connect(self.on_tray_activated)
            native.show()
            if native.is_registered():
                old_tray = self.tray_icon
                self.tray_icon = native
                self.update_icon()
                self.refresh_status_display()
                old_tray.hide()
                old_tray.deleteLater()
                return
            native.cleanup()
        self._sni_retry_count += 1
        if self._sni_retry_count < 3:
            QtCore.QTimer.singleShot(5000 * self._sni_retry_count, self._maybe_upgrade_to_native_sni)

    def on_tray_activated(self, reason):
        if reason == QtWidgets.QSystemTrayIcon.ActivationReason.Trigger:
            if isinstance(self.tray_icon, QtWidgets.QSystemTrayIcon):
                if self.menu.isVisible():
                    self.menu.close()
                    return
                self.start_query(include_rate=True)
                self.menu.popup(QtGui.QCursor.pos())
        elif reason == QtWidgets.QSystemTrayIcon.ActivationReason.MiddleClick:
            self.start_query(include_rate=True)

    def show_preferences(self):
        if getattr(self, "dialog", None) is not None and self.dialog.isVisible():
            self.dialog.raise_()
            self.dialog.activateWindow()
            return
        self.dialog = SettingsDialog(app_instance=self)
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()

    @staticmethod
    def _is_worker_running(worker):
        if worker is None:
            return False
        try:
            return bool(worker.isRunning())
        except RuntimeError:
            return False

    def _any_worker_running(self):
        dlg_worker = getattr(getattr(self, "dialog", None), "_refresh_worker", None)
        return (
            self._is_worker_running(getattr(self, "worker", None))
            or self._is_worker_running(getattr(self, "hw_worker", None))
            or self._is_worker_running(dlg_worker)
        )

    def _dispatch_pending_task(self):
        if self._any_worker_running():
            return
        pending_hw = getattr(self, "_pending_hw_task", None)
        if pending_hw is not None:
            self._pending_hw_task = None
            args, menu_to_lock, handler_fn, timeout_sec = pending_hw
            self._run_hardware_task(args, menu_to_lock, handler_fn, timeout_sec=timeout_sec)
            return
        if getattr(self, "_pending_query_rate", False):
            self._pending_query_rate = False
            self.start_query(include_rate=True)

    def start_query(self, include_rate=False):
        # Serialize all get_battery.py subprocesses so concurrent calls never race on /dev/hidraw*
        if self._any_worker_running():
            if include_rate:
                self._pending_query_rate = True
            return

        # Disable Refresh button during query to indicate activity
        self.refresh_action.setEnabled(False)

        want_rate = bool(include_rate or not getattr(self, "_rate_probed", False))
        args = ("--with-rate",) if want_rate else ()
        worker = QueryWorker(self.query_script, args=args, timeout_sec=(6 if want_rate else 4))
        self.worker = worker
        worker.result_ready.connect(lambda res, probed=want_rate: self.handle_query_result(res, probed_rate=probed))
        worker.finished.connect(lambda w=worker: self._clear_worker(w))
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _clear_worker(self, worker):
        if self.worker is worker:
            self.worker = None
        self._dispatch_pending_task()

    def _update_profile_state(self, result):
        """Sync cached report rate and onboard profile metadata from a worker payload."""
        if result.get("report_rate_hz") in (1000, 500, 250, 125):
            self.current_report_rate_hz = result["report_rate_hz"]
        supported = result.get("supported_report_rates")
        if isinstance(supported, list) and supported:
            self.supported_report_rates = supported
        if result.get("active_profile") is not None:
            self.active_profile = result["active_profile"]
        if result.get("profile_count"):
            self.profile_count = int(result["profile_count"])
        if isinstance(result.get("profiles"), list) and result["profiles"]:
            self.profiles = result["profiles"]

    def _run_hardware_task(self, args, menu_to_lock, handler_fn, timeout_sec=8):
        """Run a non-blocking hardware configuration command on self.query_script."""
        if self._is_worker_running(getattr(self, "hw_worker", None)):
            self.sync_menu_states()
            return
        if self._any_worker_running():
            # Queue behind an active battery/profile read so user changes are never dropped
            if menu_to_lock is not None:
                menu_to_lock.setEnabled(False)
            self._pending_hw_task = (tuple(args), menu_to_lock, handler_fn, timeout_sec)
            return

        if menu_to_lock is not None:
            menu_to_lock.setEnabled(False)
        worker = QueryWorker(self.query_script, args=args, timeout_sec=timeout_sec)
        self.hw_worker = worker
        worker.result_ready.connect(handler_fn)
        worker.finished.connect(lambda w=worker: self._clear_hw_worker(w))
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _clear_hw_worker(self, worker):
        if getattr(self, "hw_worker", None) is worker:
            self.hw_worker = None
        self._dispatch_pending_task()

    def set_report_rate(self, hz):
        """Apply a new mouse polling rate (Hz) asynchronously via HID++."""
        self._run_hardware_task(
            ("--set-rate", str(hz)),
            getattr(self, "report_rate_menu", None),
            self.handle_report_rate_result,
            timeout_sec=8,
        )

    def handle_report_rate_result(self, result):
        """Update cached hardware polling rate and menu checkmarks after a rate change attempt."""
        if hasattr(self, "report_rate_menu"):
            self.report_rate_menu.setEnabled(True)
        if result.get("success", False):
            self._update_profile_state(result)
            # Also sync active slot's cached rate inside self.profiles
            if self.active_profile is not None and self.current_report_rate_hz is not None:
                for p in self.profiles:
                    if int(p.get("slot", 0)) == int(self.active_profile):
                        p["report_rate_hz"] = self.current_report_rate_hz
        else:
            print(f"Failed setting polling rate: {result.get('error', 'Unknown error')}", file=sys.stderr)
        self.sync_menu_states()

    def set_active_profile(self, slot):
        """Switch active onboard hardware profile asynchronously via HID++."""
        lock_menu = getattr(self, "profile_menu", None)
        self._run_hardware_task(("--set-profile", str(slot)), lock_menu, self.handle_profile_result, timeout_sec=8)

    def apply_hardware_profiles(self, spec):
        """Apply updated onboard profile enabled flags, rates, and active slot asynchronously."""
        lock_menu = getattr(self, "profile_menu", None)
        self._run_hardware_task(
            ("--apply-profiles", json.dumps(spec)),
            lock_menu,
            self.handle_profile_result,
            timeout_sec=12,
        )

    def handle_profile_result(self, result):
        """Update cached profiles, active slot, and menu state after profile switch/save."""
        if hasattr(self, "profile_menu"):
            self.profile_menu.setEnabled(True)
        if result.get("success", False):
            self._update_profile_state(result)
        else:
            print(f"Failed updating onboard profile: {result.get('error', 'Unknown error')}", file=sys.stderr)
        self.sync_menu_states()

    def handle_query_result(self, result, probed_rate=False):
        self.refresh_action.setEnabled(True)
        if result.get("success", False):
            new_percentage = result.get("percentage", 0)
            new_charging = (result.get("status") == "charging")
            new_status_code = result.get("status_code", 1 if new_charging else 0)

            # Debouncer filter: filter out transient low battery/charging handshakes before mutating state
            sudden_jump = self.has_valid_data and (abs(new_percentage - self.last_percentage) > 20)
            low_battery_charging_state_change = (
                self.has_valid_data and (new_charging != self.last_charging) and new_charging and (new_percentage < 25)
            )

            if sudden_jump or low_battery_charging_state_change:
                if not self.is_debouncing:
                    self.is_debouncing = True
                    self._debounce_attempts = 1
                    self.debounce_target_percentage = new_percentage
                    self.debounce_target_charging = new_charging
                    self.debounce_target_status_code = new_status_code
                    QtCore.QTimer.singleShot(2000, self.confirm_debounce)
                    return
                if new_percentage != self.debounce_target_percentage or new_charging != self.debounce_target_charging:
                    if self._debounce_attempts < 2:
                        self._debounce_attempts += 1
                        self.debounce_target_percentage = new_percentage
                        self.debounce_target_charging = new_charging
                        self.debounce_target_status_code = new_status_code
                        QtCore.QTimer.singleShot(2000, self.confirm_debounce)
                        return

            self.is_debouncing = False
            self._debounce_attempts = 0
            self.query_success = True
            self.error_details = ""
            self.device_name = result.get("device_name", "Logitech Device")
            if probed_rate or any(k in result for k in ("report_rate_hz", "profiles", "active_profile")):
                self._rate_probed = True
            self._update_profile_state(result)
            self._sync_control_checks()
            self.apply_battery_data(new_percentage, new_charging, status_code=new_status_code)
        else:
            self.is_debouncing = False
            self._debounce_attempts = 0
            self._rate_probed = False
            self.query_success = False
            self.error_details = result.get("error", "Unknown query error")
            
            # Keep previous battery values, but set charging state to False (since it is asleep)
            self.is_charging = False
            self.status_code = 0
            self.refresh_status_display()
            
        self.update_icon()

    def confirm_debounce(self):
        self.start_query()

    def apply_battery_data(self, percentage, is_charging, status_code=0):
        self.battery_percentage = percentage
        self.is_charging = is_charging
        self.status_code = status_code

        self.update_battery_history(percentage, is_charging, status_code=status_code)
        self.has_valid_data = True
        self.refresh_status_display()

        # Trigger desktop notifications if threshold crossed
        self.check_notifications(percentage, is_charging)

        # Save historical values
        self.last_percentage = percentage
        self.last_charging = is_charging

    def _get_theme_icon(self, key, primary, fallback=None):
        icons = getattr(self, "_theme_icons", None)
        if isinstance(icons, dict) and key in icons:
            return icons[key]
        if fallback:
            return QtGui.QIcon.fromTheme(primary, QtGui.QIcon.fromTheme(fallback))
        return QtGui.QIcon.fromTheme(primary)

    def refresh_status_display(self):
        """Update tray menu rows and tooltip to match current battery state and thresholds."""
        if not self.query_success:
            header_text = (self.device_name or "Logitech Device") if self.has_valid_data else "Logitech Device"
            self.header_action.setText(header_text)
            last_seen_pct = self.battery_percentage if self.has_valid_data else 0
            bar = self.make_battery_bar(last_seen_pct)
            self.status_action.setText(f"Not Connected (Last: {last_seen_pct}%) [{bar}]" if self.has_valid_data else "Not Connected")
            self.status_action.setIcon(self.get_battery_status_icon(last_seen_pct, False))
            if hasattr(self, 'time_left_action'):
                self.time_left_action.setVisible(False)
            if hasattr(self, 'drain_rate_action'):
                self.drain_rate_action.setVisible(False)
            if hasattr(self, 'state_action'):
                self.state_action.setVisible(False)
            if hasattr(self, 'time_on_battery_action'):
                if self.has_valid_data and self.last_charged_time > 0.0:
                    elapsed = max(0.0, time.time() - self.last_charged_time)
                    time_str = self.format_duration(elapsed)
                    self.time_on_battery_action.setText(f"Runtime: {time_str}")
                else:
                    self.time_on_battery_action.setText("Runtime: Unknown")
            self.tray_icon.setToolTip(f"Logitech Battery Monitor\n{self.error_details}")
            if hasattr(self.tray_icon, "sync_menu"):
                self.tray_icon.sync_menu()
            return

        if not self.has_valid_data:
            return

        percentage = self.battery_percentage
        is_charging = self.is_charging
        bar = self.make_battery_bar(percentage, is_charging=is_charging)
        self.header_action.setText(self.device_name or "Logitech Device")
        self.status_action.setText(f"{percentage}% [{bar}]")
        self.status_action.setIcon(self.get_battery_status_icon(percentage, is_charging))

        if is_charging:
            state_label = CHARGING_STATUS_LABELS.get(self.status_code, "Charging")
            if hasattr(self, 'state_action'):
                self.state_action.setText(state_label)
                self.state_action.setIcon(self._get_theme_icon("charging", "battery-charging", "weather-storm"))
                self.state_action.setVisible(True)

            charge_sec = estimate_charge_seconds_left(self.charge_samples, percentage, self.status_code)
            charge_est_suffix = ""
            if hasattr(self, 'time_left_action'):
                if charge_sec is not None:
                    charge_str = self.format_duration(charge_sec, round_for_estimate=True)
                    self.time_left_action.setText(f"~{charge_str} to full est.")
                    self.time_left_action.setVisible(True)
                    charge_est_suffix = f" (~{charge_str} to full est.)"
                else:
                    self.time_left_action.setVisible(False)
            if hasattr(self, 'drain_rate_action'):
                self.drain_rate_action.setVisible(False)

            if self.charge_start_time > 0.0:
                chg_elapsed = max(0.0, time.time() - self.charge_start_time)
                on_batt_text = f"On Charger: {self.format_duration(chg_elapsed)}"
            else:
                on_batt_text = "On Charger: 0s"

            if hasattr(self, 'time_on_battery_action'):
                self.time_on_battery_action.setText(on_batt_text)
                self.time_on_battery_action.setIcon(self._get_theme_icon("recent", "document-open-recent", "preferences-system-time"))

            self.tray_icon.setToolTip(
                f"{self.device_name}\nCharge: {percentage}% ({state_label}{charge_est_suffix})\n{on_batt_text}"
            )
            if hasattr(self.tray_icon, "sync_menu"):
                self.tray_icon.sync_menu()
            return

        if hasattr(self, 'state_action'):
            self.state_action.setVisible(False)

        rate_val, _ = estimate_discharge_rate(
            self.battery_history,
            percentage,
            self.cycle_active_seconds,
            self.cycle_start_percent,
            self.learned_drain_rate,
        )
        estimate = self.estimate_hours_left(percentage, rate=rate_val)
        clean_estimate = estimate.strip().strip("()")
        if hasattr(self, 'time_left_action'):
            self.time_left_action.setText(clean_estimate)
            self.time_left_action.setVisible(bool(clean_estimate))

        if hasattr(self, 'drain_rate_action'):
            self.drain_rate_action.setText(f"{rate_val:.2f}%/hr")
            self.drain_rate_action.setVisible(True)

        if self.last_charged_time > 0.0:
            elapsed = max(0.0, time.time() - self.last_charged_time)
            on_batt_text = f"Runtime: {self.format_duration(elapsed)}"
        else:
            on_batt_text = "Runtime: Unknown"

        if hasattr(self, 'time_on_battery_action'):
            self.time_on_battery_action.setText(on_batt_text)
            self.time_on_battery_action.setIcon(self._get_theme_icon("recent", "document-open-recent", "preferences-system-time"))

        self.tray_icon.setToolTip(
            f"{self.device_name}\nCharge: {percentage}%{estimate}\n{on_batt_text}\nDrain Rate: ~{rate_val:.2f}%/hr"
        )
        if hasattr(self.tray_icon, "sync_menu"):
            self.tray_icon.sync_menu()

    def check_notifications(self, percentage, is_charging):
        dev_name = self.device_name or "Logitech Device"
        MsgIcon = QtWidgets.QSystemTrayIcon.MessageIcon
        
        if is_charging:
            # Clear low-battery latch flags when mouse is charging
            self._alerted_critical = False
            self._alerted_warning = False
            
            # Check full charge threshold notification
            charged_thresh = getattr(self, "charged_threshold", 95)
            if getattr(self, "notify_charged", True) and percentage >= charged_thresh:
                if not self._alerted_charged:
                    self._alerted_charged = True
                    self.tray_icon.showMessage(
                        f"{dev_name} Charged",
                        f"Battery has reached {percentage}% (full charge threshold).",
                        MsgIcon.Information,
                        6000
                    )
            elif percentage < charged_thresh:
                self._alerted_charged = False
        else:
            # Discharging state
            self._alerted_charged = False
            
            crit_thresh = getattr(self, "critical_threshold", 14)
            warn_thresh = getattr(self, "warning_threshold", 20)
            
            # Critical alert
            if percentage <= crit_thresh:
                if getattr(self, "notify_critical", True) and not self._alerted_critical:
                    self._alerted_critical = True
                    self._alerted_warning = True # Suppress warning if critical hits first
                    self.tray_icon.showMessage(
                        f"{dev_name} Battery Critical",
                        f"Battery level is at {percentage}%. Please connect the charger.",
                        MsgIcon.Critical,
                        8000
                    )
            # Warning alert
            elif percentage <= warn_thresh:
                self._alerted_critical = False
                if getattr(self, "notify_warning", True) and not self._alerted_warning:
                    self._alerted_warning = True
                    self.tray_icon.showMessage(
                        f"{dev_name} Battery Low",
                        f"Battery level has reached {percentage}%.",
                        MsgIcon.Warning,
                        6000
                    )
            else:
                # Normal battery level: reset warning & critical latches
                self._alerted_critical = False
                self._alerted_warning = False

    def _persist_cycle_state(self):
        """Persist discharge cycle, history, and active charge timestamps."""
        self.settings.setValue("battery_history", json.dumps(self.battery_history))
        self.settings.setValue("cycle_active_seconds", self.cycle_active_seconds)
        self.settings.setValue("cycle_start_percent", self.cycle_start_percent)
        self.settings.setValue("last_poll_time", self.last_poll_time)
        self.settings.setValue("last_charged_time", self.last_charged_time)
        self.settings.setValue("charge_start_time", self.charge_start_time)
        self.settings.setValue(
            "charge_start_percent",
            self.charge_start_percent if self.charge_start_percent is not None else -1,
        )

    def save_runtime_state(self):
        """Flush runtime tracking state and stop active workers cleanly on exit."""
        self._persist_cycle_state()
        self.settings.setValue("learned_drain_rate", self.learned_drain_rate)
        self.settings.sync()
        dlg = getattr(self, "dialog", None)
        if dlg is not None and hasattr(dlg, "_stop_refresh_worker_updates"):
            dlg._stop_refresh_worker_updates()
        for worker in (
            getattr(self, "worker", None),
            getattr(self, "hw_worker", None),
            getattr(dlg, "_refresh_worker", None),
        ):
            if self._is_worker_running(worker):
                try:
                    worker.wait(1500)
                except RuntimeError:
                    pass
        if hasattr(self, "tray_icon") and hasattr(self.tray_icon, "cleanup"):
            self.tray_icon.cleanup()

    def _reset_discharge_cycle(self, now, percentage, reset_runtime=False):
        """Reset discharge cycle tracking to start fresh from percentage."""
        if reset_runtime:
            self.last_charged_time = now
        self.cycle_active_seconds = 0.0
        self.cycle_start_percent = percentage
        self.battery_history = [{"time": now, "active_seconds": 0.0, "percent": percentage}]
        self._persist_cycle_state()

    def update_battery_history(self, percentage, is_charging, status_code=0):
        now = time.time()
        poll_gap = now - getattr(self, "last_poll_time", now)
        self.last_poll_time = now
        max_normal_gap = max(self.poll_interval * 4, 300)
        charged_thresh = getattr(self, "charged_threshold", 95)

        if self.last_charged_time == 0.0 and percentage >= charged_thresh and not is_charging:
            self._reset_discharge_cycle(now, percentage, reset_runtime=True)
            return

        # Handle charging state without prematurely wiping history on brief plug-ins
        if is_charging:
            if self.charge_start_percent is None or self.charge_start_time <= 0.0:
                self.charge_start_percent = percentage
                self.charge_start_time = now
                self.charge_samples = [(now, percentage)]
                self.settings.setValue("charge_start_time", self.charge_start_time)
                self.settings.setValue("charge_start_percent", self.charge_start_percent)
            elif (
                (self.charge_samples and percentage <= self.charge_samples[-1][1] - 5)
                or (not self.charge_samples and percentage <= self.charge_start_percent - 5)
            ):
                # Hardware fuel-gauge recalibrated downward mid-charge; restart ETA samples cleanly
                self.charge_samples = [(now, percentage)]
                self.charge_start_percent = min(self.charge_start_percent, percentage)
                if not self.battery_history:
                    self.cycle_start_percent = percentage
                    self.settings.setValue("cycle_start_percent", self.cycle_start_percent)
                self.settings.setValue("charge_start_percent", self.charge_start_percent)
            elif not self.charge_samples or percentage > self.charge_samples[-1][1]:
                self.charge_samples.append((now, percentage))
                if len(self.charge_samples) > 120:
                    self.charge_samples.pop(0)

            # Reset discharge cycle once full threshold or +3% gain is reached
            if percentage >= charged_thresh or (percentage >= self.charge_start_percent + 3):
                self.battery_history = []
                self.cycle_active_seconds = 0.0
                self.cycle_start_percent = percentage
                if percentage >= charged_thresh:
                    self.last_charged_time = now
                self._persist_cycle_state()
            else:
                self.settings.setValue("last_poll_time", self.last_poll_time)
            return

        # Handle transition off charger
        if self.charge_start_percent is not None:
            substantial_charge = (percentage >= charged_thresh) or (percentage >= self.charge_start_percent + 3)
            self.charge_start_percent = None
            self.charge_start_time = 0.0
            self.charge_samples = []
            if substantial_charge:
                self._reset_discharge_cycle(now, percentage, reset_runtime=True)
                return
            self.settings.setValue("charge_start_time", 0.0)
            self.settings.setValue("charge_start_percent", -1)

        # Accumulate active discharge time (batch routine QSettings writes to once/min)
        last_persisted = getattr(self, "_last_poll_persisted_time", 0.0)
        if 0 < poll_gap <= max_normal_gap:
            self.cycle_active_seconds += poll_gap
            if (now - last_persisted) >= 60.0:
                self.settings.setValue("cycle_active_seconds", self.cycle_active_seconds)
                self.settings.setValue("last_poll_time", self.last_poll_time)
                self._last_poll_persisted_time = now
        elif poll_gap > max_normal_gap and self.battery_history:
            # Handle period where app was closed, system was suspended, or mouse was offline.
            # Credit equivalent active discharge time when battery dropped across the gap.
            last_recorded_pct = self.battery_history[-1].get("percent", percentage)
            gap_drop = last_recorded_pct - percentage
            if gap_drop > 0:
                learned_rate = _clamp(getattr(self, "learned_drain_rate", DEFAULT_DRAIN_RATE), MIN_DRAIN_RATE, MAX_DRAIN_RATE)
                equiv_active_sec = (gap_drop / learned_rate) * 3600.0
                credited_sec = min(float(poll_gap), equiv_active_sec)
                self.cycle_active_seconds += credited_sec
                self.settings.setValue("cycle_active_seconds", self.cycle_active_seconds)
            self.settings.setValue("last_poll_time", self.last_poll_time)
            self._last_poll_persisted_time = now
        elif (now - last_persisted) >= 60.0:
            self.settings.setValue("last_poll_time", self.last_poll_time)
            self._last_poll_persisted_time = now

        # If history is empty, initialize starting from actual observed percentage
        if not self.battery_history:
            self._reset_discharge_cycle(now, percentage, reset_runtime=(self.last_charged_time == 0.0 and percentage >= charged_thresh))
            return

        last_point = self.battery_history[-1]
        last_pct = last_point.get("percent", percentage)

        # Reset if battery rose substantially offline (to >= charged_thresh by +5%, or >= +15% jump)
        # Avoid resetting on small +1% to +4% open-circuit voltage rebound around charged_threshold
        if (percentage >= charged_thresh and percentage >= last_pct + 5) or (percentage >= last_pct + 15):
            self._reset_discharge_cycle(now, percentage, reset_runtime=True)
            return

        # Record downward transitions and gently update learned drain rate once per step
        if percentage < last_pct:
            entry = {
                "time": now,
                "active_seconds": self.cycle_active_seconds,
                "percent": percentage
            }
            self.battery_history.append(entry)
            if len(self.battery_history) > MAX_HISTORY_ENTRIES:
                self.battery_history.pop(0)
            self.settings.setValue("battery_history", json.dumps(self.battery_history))
            self.settings.setValue("cycle_active_seconds", self.cycle_active_seconds)
            self.settings.setValue("last_poll_time", self.last_poll_time)
            self._last_poll_persisted_time = now

            eff_rate, can_learn = estimate_discharge_rate(
                self.battery_history,
                percentage,
                self.cycle_active_seconds,
                self.cycle_start_percent,
                self.learned_drain_rate,
            )
            if can_learn:
                current_learned = _clamp(getattr(self, "learned_drain_rate", DEFAULT_DRAIN_RATE), MIN_DRAIN_RATE, MAX_DRAIN_RATE)
                self.learned_drain_rate = 0.95 * current_learned + 0.05 * eff_rate
                self.settings.setValue("learned_drain_rate", self.learned_drain_rate)

    def format_duration(self, seconds, round_for_estimate=False):
        """Format duration cleanly for runtime counters or multi-day estimates."""
        seconds = max(seconds, 0)
        if round_for_estimate and seconds >= 86400:
            total_hours = round(seconds / 3600.0)
            days = total_hours // 24
            hours = total_hours % 24
            return f"{days}d {hours}h"
        if round_for_estimate and seconds >= 60:
            seconds = round(seconds / 60.0) * 60.0

        days = int(seconds // 86400)
        hours = int((seconds % 86400) // 3600)
        minutes = int((seconds % 3600) // 60)

        if days == 0 and hours == 0 and minutes == 0:
            return f"{int(seconds)}s"
        parts = []
        if days > 0:
            parts.append(f"{days}d")
        if hours > 0 or days > 0:
            parts.append(f"{hours}h")
        if minutes > 0 or days == 0:
            parts.append(f"{minutes}m")
        return " ".join(parts)

    def estimate_hours_left(self, current_percentage, rate=None):
        if self.is_charging:
            return ""

        if rate is None:
            effective_rate, _ = estimate_discharge_rate(
                self.battery_history,
                current_percentage,
                getattr(self, "cycle_active_seconds", 0.0),
                getattr(self, "cycle_start_percent", current_percentage),
                getattr(self, "learned_drain_rate", DEFAULT_DRAIN_RATE),
            )
        else:
            effective_rate = rate
        hours = max(0, current_percentage) / effective_rate
        time_str = self.format_duration(hours * 3600.0, round_for_estimate=True)
        return f" (~{time_str} left est.)"

    def update_icon(self):
        if self.icon_style == 1:
            if not self.has_valid_data:
                svg_file = "battery-empty-red.svg"
            elif self.is_charging:
                color = "green" if self.colored_theme == 0 else self.theme_colors[self.colored_theme]
                svg_file = f"battery-charging-{color}.svg"
            else:
                if self.battery_percentage <= self.critical_threshold:
                    level = "empty"
                    color = "red" if self.colored_theme == 0 else self.theme_colors[self.colored_theme]
                elif self.battery_percentage <= self.warning_threshold:
                    level = "low"
                    color = "orange" if self.colored_theme == 0 else self.theme_colors[self.colored_theme]
                elif self.battery_percentage >= 80:
                    level = "full"
                    color = "green" if self.colored_theme == 0 else self.theme_colors[self.colored_theme]
                else:
                    level = "half"
                    color = "blue" if self.colored_theme == 0 else self.theme_colors[self.colored_theme]
                
                svg_file = f"battery-{level}-{color}.svg"
            
            icon = self.load_svg_icon(svg_file, self.show_text, self.horizontal_layout)
            self.tray_icon.setIcon(icon)
            return

        # Resolve Color code:
        if not self.has_valid_data:
            # Gray when offline and we have no historical data yet
            color_hex = "#7F8C8D"
        elif self.is_charging:
            # Custom charging color
            color_hex = self.color_charging
        elif self.battery_percentage <= self.critical_threshold:
            # Custom critical color
            color_hex = self.color_critical
        elif self.battery_percentage <= self.warning_threshold:
            # Custom warning color
            color_hex = self.color_warning
        else:
            # Custom normal color for standard discharging battery levels
            color_hex = self.color_normal
            
        icon = self.draw_battery_icon(
            percentage=self.battery_percentage,
            is_charging=self.is_charging,
            is_horizontal=self.horizontal_layout,
            show_text=self.show_text,
            battery_color_hex=color_hex
        )
        self.tray_icon.setIcon(icon)


        
    def _draw_battery_interior(self, painter, shell_rect, margin, percentage, is_horizontal, color):
        """Draw segmented or continuous interior fill for horizontal/vertical battery icons."""
        is_gradient = (self.programmatic_style == 4)
        inner_w = shell_rect.width() - (margin * 2)
        inner_h = shell_rect.height() - (margin * 2)

        if self.programmatic_style == 1:
            gap = 2.0
            thresholds = (1, 50, 80)
            if is_horizontal:
                seg_w = (inner_w - 2 * gap) / 3.0
                for i, thresh in enumerate(thresholds):
                    if percentage < thresh:
                        continue
                    x = shell_rect.x() + margin + (seg_w + gap) * i
                    seg_rect = QtCore.QRectF(x, shell_rect.y() + margin, seg_w, inner_h)
                    painter.drawRoundedRect(seg_rect, 1.0, 1.0)
            else:
                seg_h = (inner_h - 2 * gap) / 3.0
                for i, thresh in enumerate(thresholds):
                    if percentage < thresh:
                        continue
                    y = shell_rect.bottom() - margin - seg_h * (i + 1) - gap * i
                    seg_rect = QtCore.QRectF(shell_rect.x() + margin, y, inner_w, seg_h)
                    painter.drawRoundedRect(seg_rect, 1.0, 1.0)
            return

        ratio = max(0.0, min(1.0, percentage / 100.0))
        if ratio <= 0.0:
            return

        if is_horizontal:
            bar_w = inner_w * ratio
            fill_rect = QtCore.QRectF(shell_rect.x() + margin, shell_rect.y() + margin, bar_w, inner_h)
            fill_round = fill_rect.height() / 2.0 if self.programmatic_style == 3 else 1.5
            grad_pts = (fill_rect.left(), 0, fill_rect.right(), 0)
        else:
            bar_h = inner_h * ratio
            fill_rect = QtCore.QRectF(shell_rect.x() + margin, shell_rect.bottom() - margin - bar_h, inner_w, bar_h)
            fill_round = fill_rect.width() / 2.0 if self.programmatic_style == 3 else 1.5
            grad_pts = (0, fill_rect.bottom(), 0, fill_rect.top())

        if is_gradient:
            grad = QtGui.QLinearGradient(*grad_pts)
            grad.setColorAt(0.0, QtGui.QColor("#FF3B30"))
            grad.setColorAt(0.5, QtGui.QColor("#FF9500"))
            grad.setColorAt(1.0, QtGui.QColor("#34C759"))
            painter.setBrush(QtGui.QBrush(grad))
            painter.setPen(NoPen)
        else:
            painter.setBrush(QtGui.QBrush(color))

        painter.drawRoundedRect(fill_rect, fill_round, fill_round)

    def _cache_rendered_icon(self, key, icon):
        cache = getattr(self, "_rendered_icon_cache", None)
        if cache is None:
            cache = {}
            self._rendered_icon_cache = cache
        if len(cache) >= 128:
            cache.clear()
        cache[key] = icon
        return icon

    def draw_battery_icon(self, percentage, is_charging, is_horizontal, show_text, battery_color_hex):
        size = 32
        zoom_scale = getattr(self, "icon_scale", 100) / 100.0
        track_color_hex = getattr(self, "color_empty", "#FFFFFF")
        track_opacity_val = getattr(self, "track_opacity", 25)
        cache_key = (
            "prog",
            self.programmatic_style,
            int(percentage),
            bool(is_charging),
            bool(is_horizontal),
            bool(show_text),
            bool(self.has_valid_data),
            str(battery_color_hex),
            round(zoom_scale, 3),
            str(track_color_hex) if self.programmatic_style == 5 else "",
            int(track_opacity_val) if self.programmatic_style == 5 else 0,
        )
        cached = getattr(self, "_rendered_icon_cache", {}).get(cache_key)
        if cached is not None:
            return cached

        pixmap = QtGui.QPixmap(size, size)
        pixmap.fill(QtGui.QColor(0, 0, 0, 0)) # transparent background
        
        painter = QtGui.QPainter(pixmap)
        painter.setRenderHint(AntialiasingHint)
        
        # Clamp transform scale to canvas bounds so zoomed icons never clip flat at [0, 32]
        if self.programmatic_style == 5:
            stroke_w = min(7.0, 5.0 * max(1.0, zoom_scale))
            if zoom_scale < 1.0:
                painter.translate(size / 2.0, size / 2.0)
                painter.scale(zoom_scale, zoom_scale)
                painter.translate(-size / 2.0, -size / 2.0)
            inset = max(0.5, stroke_w / 2.0 + 0.5) if zoom_scale > 1.0 else 3.0
            rect = QtCore.QRectF(inset, inset, size - 2.0 * inset, size - 2.0 * inset)
            
            # Background track ring (customizable color & opacity, default to 25% white)
            track_color = QtGui.QColor(track_color_hex)
            track_color.setAlpha(int((track_opacity_val / 100.0) * 255))
            painter.setPen(QtGui.QPen(track_color, stroke_w))
            painter.setBrush(NoBrush)
            painter.drawArc(rect, 0, 360 * 16)
            
            # Progress arc overlay
            color = QtGui.QColor(battery_color_hex)
            pen = QtGui.QPen(color, stroke_w, SolidLine, RoundCap)
            painter.setPen(pen)
            
            starting_angle = 90 * 16 # Top center
            span_angle = round(-(percentage / 100.0) * 360 * 16)
            painter.drawArc(rect, starting_angle, span_angle)
            
            # Draw charging symbol in center if charging
            if is_charging:
                center_x = 16
                center_y = 16
                bg_color = QtGui.QColor("#000000")
                painter.setPen(QtGui.QPen(bg_color, 4.0))
                painter.drawLine(center_x - 4, center_y, center_x + 4, center_y)
                painter.drawLine(center_x, center_y - 4, center_x, center_y + 4)
                
                painter.setPen(QtGui.QPen(color, 2.0))
                painter.drawLine(center_x - 4, center_y, center_x + 4, center_y)
                painter.drawLine(center_x, center_y - 4, center_x, center_y + 4)
            
        else:
            fit_zoom = min(zoom_scale, 1.03) if zoom_scale > 1.0 else zoom_scale
            if fit_zoom != 1.0:
                painter.translate(size / 2.0, size / 2.0)
                painter.scale(fit_zoom, fit_zoom)
                painter.translate(-size / 2.0, -size / 2.0)
            color = QtGui.QColor(battery_color_hex)
            base_pen = 1.2 if self.programmatic_style == 2 else 2.5
            pen_width = min(3.0, base_pen * (zoom_scale / fit_zoom)) if zoom_scale > fit_zoom else base_pen
            painter.setPen(QtGui.QPen(color, pen_width))
            
            if is_horizontal:
                shell_rect = QtCore.QRectF(2, 7, 24, 18)
                term_rect = QtCore.QRectF(26, 12, 3, 8)
                shell_round = shell_rect.height() / 2.0 if self.programmatic_style == 3 else 3.0
            else:
                shell_rect = QtCore.QRectF(7, 5, 18, 25)
                term_rect = QtCore.QRectF(12, 2, 8, 3)
                shell_round = shell_rect.width() / 2.0 if self.programmatic_style == 3 else 3.0

            painter.drawRoundedRect(shell_rect, shell_round, shell_round)
            painter.setBrush(QtGui.QBrush(color))
            painter.drawRoundedRect(term_rect, 1, 1)

            if not show_text:
                margin = 2.0 if self.programmatic_style == 2 else 4.0
                self._draw_battery_interior(painter, shell_rect, margin, percentage, is_horizontal, color)
                
        # Draw charging indicator (+ symbol) on top of battery shape if charging
        # (Only draw if standard shapes are active, Circular has its own charging symbol)
        if is_charging and self.programmatic_style != 5:
            center_x = 14 if is_horizontal else 16
            center_y = 16 if is_horizontal else 17
            
            # Thick black background glow outline
            bg_color = QtGui.QColor("#000000")
            painter.setPen(QtGui.QPen(bg_color, 4))
            painter.drawLine(center_x - 5, center_y, center_x + 5, center_y)
            painter.drawLine(center_x, center_y - 5, center_x, center_y + 5)
            
            # Main color stroke
            color = QtGui.QColor(battery_color_hex)
            painter.setPen(QtGui.QPen(color, 2))
            painter.drawLine(center_x - 5, center_y, center_x + 5, center_y)
            painter.drawLine(center_x, center_y - 5, center_x, center_y + 5)
            
        elif show_text and self.has_valid_data:
            # Draw percentage numbers inside the battery shell
            font = QtGui.QFont("Inter", 8, FontWeightBold)
            painter.setFont(font)
            
            txt = str(percentage)
            rect = QtCore.QRectF(0, 0, size, size)
            if is_horizontal and self.programmatic_style != 5:
                rect.translate(-1, 0)
            elif not is_horizontal and self.programmatic_style != 5:
                rect.translate(0, 1)
                
            # Outline/Shadow glow to guarantee legibility on any theme
            bg_color = QtGui.QColor("#000000")
            painter.setPen(bg_color)
            
            for dx in [-1, 0, 1]:
                for dy in [-1, 0, 1]:
                    if dx != 0 or dy != 0:
                        painter.drawText(rect.translated(dx, dy), QtAlignHCenter | QtAlignVCenter, txt)
                        
            # Inner text
            color = QtGui.QColor(battery_color_hex)
            painter.setPen(color)
            painter.drawText(rect, QtAlignHCenter | QtAlignVCenter, txt)
            
        painter.end()
        return self._cache_rendered_icon(cache_key, QtGui.QIcon(pixmap))

    def load_svg_icon(self, filename, show_text, is_horizontal, color_override=None, percentage=None):
        zoom_scale = getattr(self, "icon_scale", 100) / 100.0
        pct = self.battery_percentage if percentage is None else percentage
        draw_txt = bool(show_text and self.has_valid_data and not self.is_charging)
        cache_key = (
            "svg",
            filename,
            draw_txt,
            int(pct) if draw_txt else -1,
            bool(is_horizontal),
            str(color_override or ""),
            round(zoom_scale, 3),
        )
        cached = getattr(self, "_rendered_icon_cache", {}).get(cache_key)
        if cached is not None:
            return cached

        svg_path = os.path.join(self.script_dir, "icons", filename)
        size = 32
        pixmap = QtGui.QPixmap(size, size)
        pixmap.fill(QtGui.QColor(0, 0, 0, 0))
        painter = QtGui.QPainter(pixmap)

        svg_cache = getattr(self, "_svg_text_cache", None)
        if svg_cache is None:
            svg_cache = {}
            self._svg_text_cache = svg_cache

        if color_override:
            try:
                svg_data = svg_cache.get(svg_path)
                if svg_data is None:
                    with open(svg_path, encoding='utf-8') as f:
                        svg_data = f.read()
                    svg_cache[svg_path] = svg_data
                recolored = re.sub(r'fill="[^"]*"', f'fill="{color_override}"', svg_data)
                renderer = QtSvg.QSvgRenderer(QtCore.QByteArray(recolored.encode('utf-8')))
            except Exception:
                renderer = QtSvg.QSvgRenderer(svg_path)
        else:
            renderer = QtSvg.QSvgRenderer(svg_path)
        
        # Apply visual zoom scaling around center
        if zoom_scale != 1.0:
            painter.translate(size / 2.0, size / 2.0)
            painter.scale(zoom_scale, zoom_scale)
            painter.translate(-size / 2.0, -size / 2.0)
        
        if not is_horizontal:
            painter.translate(size / 2.0, size / 2.0)
            painter.rotate(-90)
            painter.translate(-size / 2.0, -size / 2.0)
            
        renderer.render(painter)
        painter.resetTransform()
            
        if draw_txt:
            painter.setRenderHint(AntialiasingHint)
            painter.setRenderHint(TextAntialiasingHint)
            
            font = QtGui.QFont("Sans Serif", max(6, round(9 * zoom_scale)), FontWeightBold)
            painter.setFont(font)
            
            text = str(pct)
            rect = QtCore.QRectF(pixmap.rect())
            
            bg_color = QtGui.QColor("#FFFFFF")
            painter.setPen(bg_color)
            for dx in (-1.0, 0.0, 1.0):
                for dy in (-1.0, 0.0, 1.0):
                    if dx != 0.0 or dy != 0.0:
                        painter.drawText(rect.translated(dx * zoom_scale, dy * zoom_scale), QtAlignHCenter | QtAlignVCenter, text)
                        
            painter.setPen(QtGui.QColor("#2C3E50"))
            painter.drawText(rect, QtAlignHCenter | QtAlignVCenter, text)
            
        painter.end()
        return self._cache_rendered_icon(cache_key, QtGui.QIcon(pixmap))

    def _sync_control_checks(self):
        if hasattr(self, 'action_autostart'):
            self.action_autostart.setIcon(self.get_checkbox_icon(self.autostart_enabled))
        if hasattr(self, 'profile_menu') and hasattr(self, 'profile_actions'):
            prof_map = {int(p["slot"]): p for p in (getattr(self, "profiles", []) or [])}
            any_visible = False
            prof_group = getattr(self, "profile_group", None)
            if prof_group is not None:
                prof_group.setExclusive(False)
            active_slot = getattr(self, "active_profile", None)
            for idx, act in enumerate(self.profile_actions, 1):
                p = prof_map.get(idx)
                if p and p.get("enabled", False):
                    pname = p.get("name") or f"Profile {idx}"
                    rate_hz = p.get("report_rate_hz")
                    label = f"{pname} ({rate_hz} Hz)" if rate_hz else pname
                    act.setText(label)
                    act.setVisible(True)
                    act.setChecked(idx == active_slot)
                    any_visible = True
                else:
                    act.setVisible(False)
                    act.setChecked(False)
            if prof_group is not None:
                prof_group.setExclusive(True)
            self.profile_menu.menuAction().setVisible(any_visible)
        if hasattr(self, 'interval_menu'):
            target = self.poll_interval
            for act in self.interval_menu.actions():
                data = act.data()
                if data is None:
                    parts = act.text().split()
                    data = int(parts[0]) if parts and parts[0].isdigit() else None
                act.setChecked(data == target)
        if hasattr(self, 'report_rate_menu'):
            target_rate = getattr(self, "current_report_rate_hz", None)
            supported_rates = set(getattr(self, "supported_report_rates", [1000, 500, 250, 125]))
            for act in self.report_rate_menu.actions():
                hz_val = act.data()
                if hz_val is None:
                    parts = act.text().split()
                    hz_val = int(parts[0]) if parts and parts[0].isdigit() else None
                act.setEnabled(hz_val in supported_rates if hz_val is not None else False)
                act.setChecked(hz_val is not None and hz_val == target_rate)

    def sync_menu_states(self, sync_dbus=True):
        self._sync_control_checks()
        if hasattr(self, 'status_action'):
            self.status_action.setIcon(self.get_battery_status_icon(self.battery_percentage, self.is_charging))
        if sync_dbus and hasattr(self, 'tray_icon') and hasattr(self.tray_icon, "sync_menu"):
            self.tray_icon.sync_menu()

    def set_interval(self, seconds):
        self.poll_interval = seconds
        self.settings.setValue("poll_interval", seconds)
        self.settings.sync()
        self.poll_timer.setInterval(seconds * 1000)
        self.poll_timer.start()
        self._sync_control_checks()

    def toggle_autostart(self, checked):
        self.autostart_enabled = checked
        self.settings.setValue("autostart", checked)
        self.settings.sync()
        if hasattr(self, 'action_autostart'):
            self.action_autostart.setIcon(self.get_checkbox_icon(checked))
        autostart_dir = os.path.join(QtCore.QStandardPaths.writableLocation(QtCore.QStandardPaths.StandardLocation.ConfigLocation), "autostart")
        desktop_file = os.path.join(autostart_dir, "logitech-battery-tray.desktop")
        
        if checked:
            os.makedirs(autostart_dir, exist_ok=True)
            content = """[Desktop Entry]
Type=Application
Version=1.0
Name=Logitech Battery
Comment=Logitech wireless mouse and device battery monitor tray application
Exec=sh -c "exec ~/.local/bin/logitech-battery-tray"
Icon=logitech-battery-tray
Terminal=false
Categories=Utility;Qt;
StartupNotify=false
"""
            try:
                with open(desktop_file, "w") as f:
                    f.write(content)
                os.chmod(desktop_file, 0o644)
            except Exception as e:
                print(f"Error creating autostart entry: {e}")
        else:
            if os.path.exists(desktop_file):
                try:
                    os.remove(desktop_file)
                except Exception as e:
                    print(f"Error removing autostart entry: {e}")


if __name__ == '__main__':
    runtime_dir = QtCore.QStandardPaths.writableLocation(QtCore.QStandardPaths.StandardLocation.RuntimeLocation)
    if runtime_dir:
        lock_path = os.path.join(runtime_dir, "logitech-battery-tray.lock")
    else:
        temp_dir = QtCore.QStandardPaths.writableLocation(QtCore.QStandardPaths.StandardLocation.TempLocation)
        lock_path = os.path.join(temp_dir, f"logitech-battery-tray-{os.getuid()}.lock")
    lock_file = QtCore.QLockFile(lock_path)
    if not lock_file.tryLock(100):
        print("Logitech Battery Tray is already running. Exiting.", file=sys.stderr)
        sys.exit(0)

    app = LogitechBatteryTrayApp(sys.argv)
    exit_func = getattr(app, 'exec', getattr(app, 'exec_', None))
    exit_code = exit_func() if exit_func else 0
    lock_file.unlock()
    sys.exit(exit_code)
