#!/usr/bin/env python3
import os
import sys
import json
import math
import time
import subprocess
try:
    import setproctitle
except ImportError:
    setproctitle = None


__version__ = "1.1.6"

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
        equiv_rem = max(0, 100 - current_percentage)
    est_sec = (equiv_rem / rate_pct_hr) * 3600.0
    elapsed_since_tick = max(0.0, ref_now - t_last)
    max_deduct = min(elapsed_since_tick, (1.0 / rate_pct_hr) * 3600.0 * 0.9)
    return max(60.0, est_sec - max_deduct)

# 1. Dynamic Qt Bindings Discovery & Compatibility layer
try:
    from PySide6 import QtWidgets, QtGui, QtCore
    QtVariant = "PySide6"
    QtCoreSignal = QtCore.Signal
    QActionClass = QtGui.QAction
except ImportError:
    try:
        from PyQt6 import QtWidgets, QtGui, QtCore
        QtVariant = "Qt6"
        QtCoreSignal = QtCore.pyqtSignal
        QActionClass = QtGui.QAction
    except ImportError:
        try:
            from PyQt5 import QtWidgets, QtGui, QtCore
            QtVariant = "PyQt5"
            QtCoreSignal = QtCore.pyqtSignal
            QActionClass = QtWidgets.QAction
        except ImportError:
            print("Error: PySide6, PyQt6, or PyQt5 is required to run this application.")
            sys.exit(1)

# Alignments cross-compatibility definitions
if QtVariant == "PyQt5":
    QtAlignHCenter = QtCore.Qt.AlignHCenter
    QtAlignVCenter = QtCore.Qt.AlignVCenter
    QtAlignTop = QtCore.Qt.AlignTop
else:
    QtAlignHCenter = QtCore.Qt.AlignmentFlag.AlignHCenter
    QtAlignVCenter = QtCore.Qt.AlignmentFlag.AlignVCenter
    QtAlignTop = QtCore.Qt.AlignmentFlag.AlignTop

CE_MenuItem = getattr(QtWidgets.QStyle.ControlElement, 'CE_MenuItem', getattr(QtWidgets.QStyle, 'CE_MenuItem', 14))
CT_MenuItem = getattr(QtWidgets.QStyle.ContentsType, 'CT_MenuItem', getattr(QtWidgets.QStyle, 'CT_MenuItem', 3))
PM_SmallIconSize = getattr(QtWidgets.QStyle.PixelMetric, 'PM_SmallIconSize', getattr(QtWidgets.QStyle, 'PM_SmallIconSize', 13))
PM_MenuHMargin = getattr(QtWidgets.QStyle.PixelMetric, 'PM_MenuHMargin', getattr(QtWidgets.QStyle, 'PM_MenuHMargin', 4))
State_Selected = getattr(QtWidgets.QStyle.StateFlag, 'State_Selected', getattr(QtWidgets.QStyle, 'State_Selected', 1))

class RichMenuStyle(QtWidgets.QProxyStyle):
    def sizeFromContents(self, ct, opt, size, widget=None):
        sz = super().sizeFromContents(ct, opt, size, widget)
        if ct == CT_MenuItem and opt and hasattr(opt, 'text') and opt.text.startswith('<html>'):
            doc = QtGui.QTextDocument()
            doc.setDefaultFont(opt.font)
            doc.setHtml(opt.text)
            extra_w = int(doc.idealWidth()) - opt.fontMetrics.horizontalAdvance(opt.text)
            if extra_w > 0:
                sz.setWidth(sz.width() + extra_w)
        return sz

    def drawControl(self, element, opt, painter, widget=None):
        if element == CE_MenuItem and opt.text.startswith('<html>'):
            raw_html = opt.text
            copy_opt = QtWidgets.QStyleOptionMenuItem(opt)
            copy_opt.text = ''
            super().drawControl(element, copy_opt, painter, widget)
            
            doc = QtGui.QTextDocument()
            doc.setDefaultFont(opt.font)
            
            is_selected = bool(opt.state & State_Selected)
            text_color = opt.palette.color(QtGui.QPalette.ColorGroup.Active, QtGui.QPalette.ColorRole.HighlightedText if is_selected else QtGui.QPalette.ColorRole.WindowText).name()
            doc.setDefaultStyleSheet(f'* {{ color: {text_color}; }}')
            doc.setHtml(raw_html)
            
            icon_size = self.pixelMetric(PM_SmallIconSize, opt, widget)
            if icon_size <= 0:
                icon_size = 16
            h_margin = self.pixelMetric(PM_MenuHMargin, opt, widget)
            spacing = 8
            text_x = opt.rect.x() + h_margin + icon_size + spacing
            text_y = opt.rect.y() + (opt.rect.height() - doc.size().height()) / 2
            
            painter.save()
            painter.translate(text_x, text_y)
            doc.drawContents(painter)
            painter.restore()
            return
        super().drawControl(element, opt, painter, widget)


# 2. Worker Thread for Hardware Read (prevents main GUI thread blocking/freezing)
class QueryWorker(QtCore.QThread):
    result_ready = QtCoreSignal(dict)
    
    def __init__(self, script_path):
        super().__init__()
        self.script_path = script_path
        
    def run(self):
        try:
            res = subprocess.run(
                ["python3", self.script_path],
                capture_output=True,
                text=True,
                timeout=4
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
        self.setWindowTitle("Preferences")
        self.setWindowIcon(QtGui.QIcon.fromTheme("input-mouse"))
        self.setMinimumWidth(340)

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
        form = QtWidgets.QFormLayout()
        
        self.charged_spin = QtWidgets.QSpinBox()
        self.charged_spin.setRange(80, 100)
        self.charged_spin.setValue(getattr(self.app, "charged_threshold", 95))
        self.charged_spin.setSuffix(" %")
        self.charged_spin.setFixedWidth(72)
        self.charged_spin.valueChanged.connect(self.on_thresholds_changed)
        
        self.warning_spin = QtWidgets.QSpinBox()
        self.warning_spin.setRange(2, 99)
        self.warning_spin.setValue(self.app.warning_threshold)
        self.warning_spin.setSuffix(" %")
        self.warning_spin.setFixedWidth(72)
        
        self.critical_spin = QtWidgets.QSpinBox()
        self.critical_spin.setRange(1, 98)
        self.critical_spin.setValue(self.app.critical_threshold)
        self.critical_spin.setSuffix(" %")
        self.critical_spin.setFixedWidth(72)
        
        self.warning_spin.valueChanged.connect(self.on_thresholds_changed)
        self.critical_spin.valueChanged.connect(self.on_thresholds_changed)
        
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
        self.interval_combo = QtWidgets.QComboBox()
        self.interval_combo.addItems(["5 Seconds", "10 Seconds", "30 Seconds", "60 Seconds"])
        interval_map = {5: 0, 10: 1, 30: 2, 60: 3}
        self.interval_combo.setCurrentIndex(interval_map.get(self.app.poll_interval, 1))
        
        self.text_check = QtWidgets.QCheckBox("Show Percentage Text")
        self.text_check.setChecked(self.app.show_text)
        
        self.autostart_check = QtWidgets.QCheckBox("Start on Boot")
        self.autostart_check.setChecked(self.app.autostart_enabled)
        
        # Connect layout combos for instant visual previews without persisting until OK
        self.layout_combo.currentIndexChanged.connect(self.preview_settings)
        self.source_combo.currentIndexChanged.connect(self.preview_settings)
        self.theme_combo.currentIndexChanged.connect(self.preview_settings)
        self.prog_style_combo.currentIndexChanged.connect(self.preview_settings)
        self.text_check.toggled.connect(self.preview_settings)
        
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

        self.update_btn_style(self.btn_color_normal, self.color_normal_val)
        self.update_btn_style(self.btn_color_warning, self.color_warning_val)
        self.update_btn_style(self.btn_color_critical, self.color_critical_val)
        self.update_btn_style(self.btn_color_charging, self.color_charging_val)
        self.update_btn_style(self.btn_color_empty, self.color_empty_val)

        self.btn_color_normal.clicked.connect(lambda: self.pick_color("color_normal_val", self.btn_color_normal))
        self.btn_color_warning.clicked.connect(lambda: self.pick_color("color_warning_val", self.btn_color_warning))
        self.btn_color_critical.clicked.connect(lambda: self.pick_color("color_critical_val", self.btn_color_critical))
        self.btn_color_charging.clicked.connect(lambda: self.pick_color("color_charging_val", self.btn_color_charging))
        self.btn_color_empty.clicked.connect(lambda: self.pick_color("color_empty_val", self.btn_color_empty))

        self.icon_scale_spin = QtWidgets.QSpinBox()
        self.icon_scale_spin.setRange(70, 140)
        self.icon_scale_spin.setValue(self.app.icon_scale)
        self.icon_scale_spin.setSuffix(" %")
        self.icon_scale_spin.setSingleStep(5)
        self.icon_scale_spin.setFixedWidth(85)
        self.icon_scale_spin.valueChanged.connect(self.preview_settings)

        self.track_opacity_slider = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.track_opacity_slider.setRange(0, 100)
        self.track_opacity_slider.setValue(getattr(self.app, "track_opacity", 25))
        self.track_opacity_slider.setTickPosition(QtWidgets.QSlider.TickPosition.TicksBelow)
        self.track_opacity_slider.setTickInterval(10)
        self.track_opacity_slider.valueChanged.connect(self.preview_settings)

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

        form.addRow("Full Charge Threshold:", charged_layout)
        form.addRow("Warning (Orange) Threshold:", warn_layout)
        form.addRow("Critical (Red) Threshold:", crit_layout)
        form.addRow("Tray Icon Visual Zoom:", self.icon_scale_spin)
        form.addRow("Normal Level Color:", self.btn_color_normal)
        form.addRow("Warning Level Color:", self.btn_color_warning)
        form.addRow("Critical Level Color:", self.btn_color_critical)
        form.addRow("Charging State Color:", self.btn_color_charging)
        
        empty_track_layout = QtWidgets.QHBoxLayout()
        empty_track_layout.addWidget(self.btn_color_empty)
        lbl_empty_note = QtWidgets.QLabel("(Circular Ring Gauge only)")
        lbl_empty_note.setStyleSheet("color: #777777; font-size: 8.5pt;")
        empty_track_layout.addWidget(lbl_empty_note)
        empty_track_layout.addStretch()
        self.btn_color_empty.setToolTip("Applies only to the Circular Ring Gauge icon style")
        self.track_opacity_slider.setToolTip("Applies only to the Circular Ring Gauge icon style")
        
        form.addRow("Empty Track Color:", empty_track_layout)
        form.addRow("Empty Track Opacity:", self.track_opacity_slider)
        form.addRow("Icon Direction Style:", self.layout_combo)
        form.addRow("Icon Source Set:", self.source_combo)
        form.addRow("Programmatic Draw Style:", self.prog_style_combo)
        form.addRow("Colored Icon Theme:", self.theme_combo)
        form.addRow("Refresh Frequency:", self.interval_combo)
        form.addRow("", self.text_check)
        form.addRow("", self.autostart_check)
        
        layout.addLayout(form)
        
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
            self.app.toggle_autostart(autostart)

        self.app.poll_timer.setInterval(interval_val * 1000)
        self.app.sync_menu_states()
        self.app.refresh_status_display()
        self.app.update_icon()

    def reject(self):
        for key, value in self._initial_snapshot.items():
            setattr(self.app, key, value)
        self.app.poll_timer.setInterval(self.app.poll_interval * 1000)
        self.app.sync_menu_states()
        self.app.refresh_status_display()
        self.app.update_icon()
        super().reject()

    def save_settings(self):
        self.apply_settings(persist=True)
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
        if raw_style == 2:
            self.icon_style = 1 # Colored SVG Icons
        else:
            self.icon_style = raw_style
            
        self.colored_theme = self.settings.value("colored_theme", 0, type=int) # 0=dynamic, 1=amber, etc.
        self.theme_colors = [
            "dynamic", "amber", "blue", "cyan", "green", "indigo", 
            "lime", "orange", "pink", "purple", "red", "teal", "yellow"
        ]
        self.show_text = self.settings.value("show_text", False, type=bool)
        self.poll_interval = self.settings.value("poll_interval", 10, type=int)
        self.autostart_enabled = self.settings.value("autostart", False, type=bool)
        self.charged_threshold = self.settings.value("charged_threshold", 95, type=int)
        self.warning_threshold = self.settings.value("warning_threshold", 20, type=int)
        self.critical_threshold = self.settings.value("critical_threshold", 14, type=int)
        self.notify_charged = self.settings.value("notify_charged", True, type=bool)
        self.notify_warning = self.settings.value("notify_warning", True, type=bool)
        self.notify_critical = self.settings.value("notify_critical", True, type=bool)
        self.icon_scale = self.settings.value("icon_scale", 100, type=int)
        
        # Status colors configuration
        self.color_normal = self.settings.value("color_normal", "#E0E0E0", type=str)
        self.color_warning = self.settings.value("color_warning", "#F39C12", type=str)
        self.color_critical = self.settings.value("color_critical", "#FF6B6B", type=str)
        self.color_charging = self.settings.value("color_charging", "#2ECC71", type=str)
        self.color_empty = self.settings.value("color_empty", "#FFFFFF", type=str)
        
        # Clean any old #AARRGGBB hex codes to #RRGGBB
        if len(self.color_empty) == 9:
            self.color_empty = "#" + self.color_empty[3:]
            
        self.track_opacity = self.settings.value("track_opacity", 25, type=int)
        
        # Load charged timestamp (float or None)
        self.last_charged_time = self.settings.value("last_charged_time", 0.0, type=float)
        
        # Load programmatic style (0=solid, 1=segmented, 2=minimalist, 3=capsule)
        self.programmatic_style = self.settings.value("programmatic_style", 0, type=int)

        # Set Breeze or Fusion style with RichMenuStyle proxy
        if "Breeze" in QtWidgets.QStyleFactory.keys():
            base_style = QtWidgets.QStyleFactory.create("Breeze")
        else:
            base_style = QtWidgets.QStyleFactory.create("Fusion")
        self.setStyle(RichMenuStyle(base_style))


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
        self.debounce_target_percentage = 0
        self.debounce_target_charging = False
        self.debounce_target_status_code = 0
        
        # Thread worker setup
        self.worker = None
        
        # History and smart estimator setup
        try:
            self.battery_history = json.loads(self.settings.value("battery_history", "[]"))
            if not isinstance(self.battery_history, list):
                self.battery_history = []
        except Exception:
            self.battery_history = []

        now = time.time()
        saved_rate = self.settings.value("learned_drain_rate", DEFAULT_DRAIN_RATE, type=float)
        self.learned_drain_rate = _clamp(saved_rate, MIN_DRAIN_RATE, MAX_DRAIN_RATE)
        self.cycle_active_seconds = max(0.0, self.settings.value("cycle_active_seconds", 0.0, type=float))
        self.cycle_start_percent = self.settings.value("cycle_start_percent", 100, type=int)

        saved_poll_time = self.settings.value("last_poll_time", 0.0, type=float)
        self.last_poll_time = saved_poll_time if 0.0 < saved_poll_time <= now else now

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
            filled = max(1, int(round((clamped / 100.0) * width)))
        else:
            filled = 0
        empty = width - filled
        
        crit_thresh = getattr(self, "critical_threshold", 14)
        warn_thresh = getattr(self, "warning_threshold", 20)
        
        if is_charging:
            fill_char = "🟩"
        elif clamped <= crit_thresh:
            fill_char = "🟥"
        elif clamped <= warn_thresh:
            fill_char = "🟧"
        else:
            fill_char = "⬜"
            
        empty_char = "⬛"
        return fill_char * filled + empty_char * empty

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

        # Select corresponding SVG icon level
        if is_charging:
            filename = "battery-charging-green.svg"
        elif percentage <= crit_thresh:
            filename = "battery-empty-green.svg"
        elif percentage <= warn_thresh:
            filename = "battery-low-green.svg"
        elif percentage >= 80:
            filename = "battery-full-green.svg"
        elif percentage >= 40:
            filename = "battery-half-green.svg"
        else:
            filename = "battery-low-green.svg"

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
        
        NoPen = getattr(QtCore.Qt.PenStyle, 'NoPen', getattr(QtCore.Qt, 'NoPen', 0))
        NoBrush = getattr(QtCore.Qt.BrushStyle, 'NoBrush', getattr(QtCore.Qt, 'NoBrush', 0))
        RoundCap = getattr(QtCore.Qt.PenCapStyle, 'RoundCap', getattr(QtCore.Qt, 'RoundCap', 0x20))
        RoundJoin = getattr(QtCore.Qt.PenJoinStyle, 'RoundJoin', getattr(QtCore.Qt, 'RoundJoin', 0x40))
        Antialiasing = getattr(QtGui.QPainter.RenderHint, 'Antialiasing', getattr(QtGui.QPainter, 'Antialiasing', 1))
        
        p = QtGui.QPainter(pix)
        p.setRenderHint(Antialiasing)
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
        # Create System Tray Icon
        self.tray_icon = QtWidgets.QSystemTrayIcon(self)
        self.update_icon()
        
        # Construct Context Menu
        self.menu = QtWidgets.QMenu()
        
        # 1. Device Status Section
        self.menu.addSection("DEVICE STATUS")
        
        self.header_action = QActionClass("Logitech Device", self.menu)
        self.header_action.setIcon(QtGui.QIcon.fromTheme("input-mouse"))
        self.menu.addAction(self.header_action)
        
        self.status_action = QActionClass("Querying state...", self.menu)
        self.status_action.setIcon(self.get_battery_status_icon(0, False))
        self.menu.addAction(self.status_action)
        
        self.time_left_action = QActionClass("Calculating time left...", self.menu)
        self.time_left_action.setIcon(QtGui.QIcon.fromTheme("preferences-system-time", QtGui.QIcon.fromTheme("clock")))
        self.menu.addAction(self.time_left_action)
        
        self.state_action = QActionClass("Charging", self.menu)
        self.state_action.setIcon(QtGui.QIcon.fromTheme("battery-charging", QtGui.QIcon.fromTheme("weather-storm")))
        self.state_action.setVisible(False)
        self.menu.addAction(self.state_action)
        
        self.time_on_battery_action = QActionClass("Runtime: Unknown", self.menu)
        self.time_on_battery_action.setIcon(QtGui.QIcon.fromTheme("document-open-recent", QtGui.QIcon.fromTheme("preferences-system-time")))
        self.menu.addAction(self.time_on_battery_action)
        
        self.menu.addSeparator()
        
        # 2. Refresh Action
        self.refresh_action = QActionClass("Refresh Now", self.menu)
        self.refresh_action.setIcon(QtGui.QIcon.fromTheme("view-refresh"))
        self.refresh_action.triggered.connect(self.start_query)
        self.menu.addAction(self.refresh_action)
        
        self.menu.addSeparator()
        
        # 3. Controls Section
        self.menu.addSection("CONTROLS")
        
        self.interval_menu = self.menu.addMenu("Polling Interval")
        self.interval_menu.setIcon(QtGui.QIcon.fromTheme("appointment-recurring", QtGui.QIcon.fromTheme("preferences-system-time")))
        self.interval_group = QtGui.QActionGroup(self.interval_menu)
        
        intervals = [5, 10, 30, 60]
        for sec in intervals:
            act = QActionClass(f"{sec} Seconds", self.interval_menu)
            act.setCheckable(True)
            act.setChecked(self.poll_interval == sec)
            act.triggered.connect(lambda checked, s=sec: self.set_interval(s))
            self.interval_group.addAction(act)
            self.interval_menu.addAction(act)
            
        # 4. Autostart checkbox
        self.action_autostart = QActionClass("Start on Boot", self.menu)
        self.action_autostart.setIcon(self.get_checkbox_icon(self.autostart_enabled))
        self.action_autostart.triggered.connect(lambda checked=False: self.toggle_autostart(not self.autostart_enabled))
        self.menu.addAction(self.action_autostart)
        
        # 5. Preferences settings panel launcher
        self.prefs_action = QActionClass("Preferences...", self.menu)
        self.prefs_action.setIcon(QtGui.QIcon.fromTheme("preferences-system", QtGui.QIcon.fromTheme("configure")))
        self.prefs_action.triggered.connect(self.show_preferences)
        self.menu.addAction(self.prefs_action)
        
        self.menu.addSeparator()
        
        # 6. Quit Action
        self.quit_action = QActionClass("Quit Monitor", self.menu)
        self.quit_action.setIcon(QtGui.QIcon.fromTheme("application-exit"))
        self.quit_action.triggered.connect(self.quit)
        self.menu.addAction(self.quit_action)
        
        # Assign menu and show tray
        self.tray_icon.setContextMenu(self.menu)
        self.tray_icon.show()
        
        # Support clicking the tray icon to trigger manual refresh
        self.tray_icon.activated.connect(self.on_tray_activated)

    def on_tray_activated(self, reason):
        # Click or double click refreshes the battery state instantly
        if reason in [QtWidgets.QSystemTrayIcon.ActivationReason.Trigger, QtWidgets.QSystemTrayIcon.ActivationReason.DoubleClick]:
            self.start_query()

    def show_preferences(self):
        if getattr(self, "dialog", None) is not None and self.dialog.isVisible():
            self.dialog.raise_()
            self.dialog.activateWindow()
            return
        self.dialog = SettingsDialog(app_instance=self)
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()

    def start_query(self):
        # Prevent starting a worker if one is currently active
        if self.worker and self.worker.isRunning():
            return
        
        # Disable Refresh button during query to indicate activity
        self.refresh_action.setEnabled(False)
        
        self.worker = QueryWorker(self.query_script)
        self.worker.result_ready.connect(self.handle_query_result)
        self.worker.start()

    def handle_query_result(self, result):
        self.refresh_action.setEnabled(True)
        if result.get("success", False):
            new_percentage = result.get("percentage", 0)
            new_charging = (result.get("status") == "charging")
            new_status_code = result.get("status_code", 1 if new_charging else 0)
            
            self.query_success = True
            self.error_details = ""
            self.device_name = result.get("device_name", "Logitech Device")
            
            # Debouncer filter: filter out transient low battery/charging handshakes
            sudden_jump = self.has_valid_data and (abs(new_percentage - self.last_percentage) > 20)
            low_battery_charging_state_change = self.has_valid_data and (new_charging != self.last_charging) and new_charging and (new_percentage < 25)
            
            if sudden_jump or low_battery_charging_state_change:
                if not self.is_debouncing:
                    self.is_debouncing = True
                    self.debounce_target_percentage = new_percentage
                    self.debounce_target_charging = new_charging
                    self.debounce_target_status_code = new_status_code
                    # Single shot 2 seconds timer to confirm
                    QtCore.QTimer.singleShot(2000, self.confirm_debounce)
                    return
                else:
                    self.is_debouncing = False
                    if new_percentage == self.debounce_target_percentage and new_charging == self.debounce_target_charging:
                        self.apply_battery_data(new_percentage, new_charging, status_code=new_status_code)
                    else:
                        return
            else:
                self.is_debouncing = False
                self.apply_battery_data(new_percentage, new_charging, status_code=new_status_code)
        else:
            self.is_debouncing = False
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

    def refresh_status_display(self):
        """Update tray menu rows and tooltip to match current battery state and thresholds."""
        if not self.query_success:
            self.header_action.setText("Logitech Device")
            last_seen_pct = self.battery_percentage if self.has_valid_data else 0
            bar = self.make_battery_bar(last_seen_pct)
            self.status_action.setText(f"Not Connected (Last: {last_seen_pct}%) [{bar}]" if self.has_valid_data else "Not Connected")
            self.status_action.setIcon(self.get_battery_status_icon(last_seen_pct, False))
            if hasattr(self, 'time_left_action'):
                self.time_left_action.setVisible(False)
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
                self.state_action.setIcon(QtGui.QIcon.fromTheme("battery-charging", QtGui.QIcon.fromTheme("weather-storm")))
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

            if self.charge_start_time > 0.0:
                chg_elapsed = max(0.0, time.time() - self.charge_start_time)
                on_batt_text = f"On Charger: {self.format_duration(chg_elapsed)}"
            else:
                on_batt_text = "On Charger: 0s"

            if hasattr(self, 'time_on_battery_action'):
                self.time_on_battery_action.setText(on_batt_text)
                self.time_on_battery_action.setIcon(QtGui.QIcon.fromTheme("document-open-recent", QtGui.QIcon.fromTheme("preferences-system-time")))

            self.tray_icon.setToolTip(
                f"{self.device_name}\nCharge: {percentage}% ({state_label}{charge_est_suffix})\n{on_batt_text}"
            )
            return

        if hasattr(self, 'state_action'):
            self.state_action.setVisible(False)

        estimate = self.estimate_hours_left(percentage)
        rate_val, _ = estimate_discharge_rate(
            self.battery_history,
            percentage,
            self.cycle_active_seconds,
            self.cycle_start_percent,
            self.learned_drain_rate,
        )
        clean_estimate = estimate.strip().strip("()")
        if hasattr(self, 'time_left_action'):
            if clean_estimate:
                self.time_left_action.setText(clean_estimate)
                self.time_left_action.setVisible(True)
            else:
                self.time_left_action.setText("Estimating time left...")
                self.time_left_action.setVisible(True)

        if self.last_charged_time > 0.0:
            elapsed = max(0.0, time.time() - self.last_charged_time)
            on_batt_text = f"Runtime: {self.format_duration(elapsed)}"
        else:
            on_batt_text = "Runtime: Unknown"

        if hasattr(self, 'time_on_battery_action'):
            self.time_on_battery_action.setText(on_batt_text)
            self.time_on_battery_action.setIcon(QtGui.QIcon.fromTheme("document-open-recent", QtGui.QIcon.fromTheme("preferences-system-time")))

        self.tray_icon.setToolTip(
            f"{self.device_name}\nCharge: {percentage}%{estimate}\n{on_batt_text}\nDrain Rate: ~{rate_val:.2f}%/hr"
        )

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
        """Flush runtime tracking state cleanly on application exit."""
        self._persist_cycle_state()
        self.settings.setValue("learned_drain_rate", self.learned_drain_rate)
        self.settings.sync()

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

        # Accumulate active discharge time
        if 0 < poll_gap <= max_normal_gap:
            self.cycle_active_seconds += poll_gap
            self.settings.setValue("cycle_active_seconds", self.cycle_active_seconds)
            self.settings.setValue("last_poll_time", self.last_poll_time)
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
        else:
            self.settings.setValue("last_poll_time", self.last_poll_time)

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

    def estimate_hours_left(self, current_percentage):
        if self.is_charging:
            return ""

        effective_rate, _ = estimate_discharge_rate(
            self.battery_history,
            current_percentage,
            getattr(self, "cycle_active_seconds", 0.0),
            getattr(self, "cycle_start_percent", current_percentage),
            getattr(self, "learned_drain_rate", DEFAULT_DRAIN_RATE),
        )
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


        
    def draw_battery_icon(self, percentage, is_charging, is_horizontal, show_text, battery_color_hex):
        size = 32
        pixmap = QtGui.QPixmap(size, size)
        pixmap.fill(QtGui.QColor(0, 0, 0, 0)) # transparent background
        
        painter = QtGui.QPainter(pixmap)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        
        # Apply visual zoom scaling around center
        zoom_scale = getattr(self, "icon_scale", 100) / 100.0
        if zoom_scale != 1.0:
            painter.translate(size / 2.0, size / 2.0)
            painter.scale(zoom_scale, zoom_scale)
            painter.translate(-size / 2.0, -size / 2.0)
        
        # Style 5 is Circular Ring Gauge
        if self.programmatic_style == 5:
            rect = QtCore.QRectF(3, 3, 26, 26)
            stroke_w = 5.0
            
            # Background track ring (customizable color & opacity, default to 25% white)
            track_color = QtGui.QColor(getattr(self, "color_empty", "#FFFFFF"))
            track_opacity_val = getattr(self, "track_opacity", 25)
            track_color.setAlpha(int((track_opacity_val / 100.0) * 255))
            painter.setPen(QtGui.QPen(track_color, stroke_w))
            painter.setBrush(QtCore.Qt.NoBrush)
            painter.drawArc(rect, 0, 360 * 16)
            
            # Progress arc overlay
            color = QtGui.QColor(battery_color_hex)
            pen = QtGui.QPen(color, stroke_w, QtCore.Qt.SolidLine, QtCore.Qt.RoundCap)
            painter.setPen(pen)
            
            starting_angle = 90 * 16 # Top center
            span_angle = int(- (percentage / 100.0) * 360 * 16)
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
            
            # Text will draw in center natively by text overlay if enabled
            
        else:
            color = QtGui.QColor(battery_color_hex)
            pen_width = 1.2 if self.programmatic_style == 2 else 2.5
            pen = QtGui.QPen(color, pen_width)
            painter.setPen(pen)
            
            is_gradient = (self.programmatic_style == 4)
            
            if is_horizontal:
                # Draw Horizontal battery shape
                shell_rect = QtCore.QRectF(2, 7, 24, 18)
                term_rect = QtCore.QRectF(26, 12, 3, 8)
                
                # Rounded capsule style rounding
                shell_round = shell_rect.height() / 2.0 if self.programmatic_style == 3 else 3.0
                painter.drawRoundedRect(shell_rect, shell_round, shell_round)
                painter.setBrush(QtGui.QBrush(color))
                painter.drawRoundedRect(term_rect, 1, 1)
                
                margin = 2.0 if self.programmatic_style == 2 else 4.0
                fill_width = shell_rect.width() - (margin * 2)
                
                if not show_text:
                    if self.programmatic_style == 1:
                        # Segmented (3 blocks)
                        gap = 2.0
                        seg_w = (fill_width - 2 * gap) / 3.0
                        for i in range(3):
                            if i == 0 and percentage < 15: continue
                            if i == 1 and percentage < 50: continue
                            if i == 2 and percentage < 80: continue
                            
                            x = shell_rect.x() + margin + seg_w * i + gap * i
                            seg_rect = QtCore.QRectF(x, shell_rect.y() + margin, seg_w, shell_rect.height() - (margin * 2))
                            painter.drawRoundedRect(seg_rect, 1.0, 1.0)
                    else:
                        # Solid or Capsule
                        bar_w = max(0.0, fill_width * (percentage / 100.0))
                        if bar_w > 0:
                            fill_rect = QtCore.QRectF(shell_rect.x() + margin, shell_rect.y() + margin, bar_w, shell_rect.height() - (margin * 2))
                            fill_round = fill_rect.height() / 2.0 if self.programmatic_style == 3 else 1.5
                            
                            if is_gradient:
                                grad = QtGui.QLinearGradient(fill_rect.left(), 0, fill_rect.right(), 0)
                                grad.setColorAt(0.0, QtGui.QColor("#FF3B30")) # Red
                                grad.setColorAt(0.5, QtGui.QColor("#FF9500")) # Orange
                                grad.setColorAt(1.0, QtGui.QColor("#34C759")) # Green
                                painter.setBrush(QtGui.QBrush(grad))
                                painter.setPen(QtCore.Qt.NoPen)
                            else:
                                painter.setBrush(QtGui.QBrush(color))
                                
                            painter.drawRoundedRect(fill_rect, fill_round, fill_round)
            else:
                # Draw Vertical battery shape
                shell_rect = QtCore.QRectF(7, 5, 18, 25)
                term_rect = QtCore.QRectF(12, 2, 8, 3)
                
                # Rounded capsule style rounding
                shell_round = shell_rect.width() / 2.0 if self.programmatic_style == 3 else 3.0
                painter.drawRoundedRect(shell_rect, shell_round, shell_round)
                painter.setBrush(QtGui.QBrush(color))
                painter.drawRoundedRect(term_rect, 1, 1)
                
                margin = 2.0 if self.programmatic_style == 2 else 4.0
                fill_height = shell_rect.height() - (margin * 2)
                
                if not show_text:
                    if self.programmatic_style == 1:
                        # Segmented (3 blocks)
                        gap = 2.0
                        seg_h = (fill_height - 2 * gap) / 3.0
                        for i in range(3):
                            if i == 0 and percentage < 15: continue
                            if i == 1 and percentage < 50: continue
                            if i == 2 and percentage < 80: continue
                            
                            y = shell_rect.bottom() - margin - seg_h * (i + 1) - gap * i
                            seg_rect = QtCore.QRectF(shell_rect.x() + margin, y, shell_rect.width() - (margin * 2), seg_h)
                            painter.drawRoundedRect(seg_rect, 1.0, 1.0)
                    else:
                        # Solid or Capsule
                        bar_h = max(0.0, fill_height * (percentage / 100.0))
                        if bar_h > 0:
                            fill_rect = QtCore.QRectF(shell_rect.x() + margin, shell_rect.bottom() - margin - bar_h, shell_rect.width() - (margin * 2), bar_h)
                            fill_round = fill_rect.width() / 2.0 if self.programmatic_style == 3 else 1.5
                            
                            if is_gradient:
                                grad = QtGui.QLinearGradient(0, fill_rect.bottom(), 0, fill_rect.top())
                                grad.setColorAt(0.0, QtGui.QColor("#FF3B30")) # Red
                                grad.setColorAt(0.5, QtGui.QColor("#FF9500")) # Orange
                                grad.setColorAt(1.0, QtGui.QColor("#34C759")) # Green
                                painter.setBrush(QtGui.QBrush(grad))
                                painter.setPen(QtCore.Qt.NoPen)
                            else:
                                painter.setBrush(QtGui.QBrush(color))
                                
                            painter.drawRoundedRect(fill_rect, fill_round, fill_round)
                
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
            
        elif show_text and self.query_success:
            # Draw percentage numbers inside the battery shell
            font = QtGui.QFont("Inter", 8, QtGui.QFont.Weight.Bold)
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
        return QtGui.QIcon(pixmap)

    def load_svg_icon(self, filename, show_text, is_horizontal, color_override=None):
        svg_path = os.path.join(self.script_dir, "icons", filename)
        size = 32
        pixmap = QtGui.QPixmap(size, size)
        pixmap.fill(QtGui.QColor(0, 0, 0, 0))
        
        try:
            from PySide6 import QtSvg
        except ImportError:
            try:
                from PyQt5 import QtSvg
            except ImportError:
                from PyQt6 import QtSvg
                
        painter = QtGui.QPainter(pixmap)
        if color_override:
            try:
                with open(svg_path, 'r', encoding='utf-8') as f:
                    svg_data = f.read()
                import re
                recolored = re.sub(r'fill="[^"]*"', f'fill="{color_override}"', svg_data)
                renderer = QtSvg.QSvgRenderer(QtCore.QByteArray(recolored.encode('utf-8')))
            except Exception:
                renderer = QtSvg.QSvgRenderer(svg_path)
        else:
            renderer = QtSvg.QSvgRenderer(svg_path)
        
        # Apply visual zoom scaling around center
        zoom_scale = getattr(self, "icon_scale", 100) / 100.0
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
            
        if show_text and self.has_valid_data and not self.is_charging:
            AntialiasingHint = getattr(QtGui.QPainter.RenderHint, 'Antialiasing', getattr(QtGui.QPainter, 'Antialiasing', 1))
            TextAntialiasingHint = getattr(QtGui.QPainter.RenderHint, 'TextAntialiasing', getattr(QtGui.QPainter, 'TextAntialiasing', 2))
            FontWeightBold = getattr(QtGui.QFont.Weight, 'Bold', getattr(QtGui.QFont, 'Bold', 75))

            painter.setRenderHint(AntialiasingHint)
            painter.setRenderHint(TextAntialiasingHint)
            
            font = QtGui.QFont("Sans Serif", max(6, round(9 * zoom_scale)), FontWeightBold)
            painter.setFont(font)
            
            text = str(self.battery_percentage)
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
        return QtGui.QIcon(pixmap)

    def sync_menu_states(self):
        # Update autostart icon in tray menu
        if hasattr(self, 'action_autostart'):
            self.action_autostart.setIcon(self.get_checkbox_icon(self.autostart_enabled))
        # Update refresh interval checkmarks in tray menu
        if hasattr(self, 'interval_menu'):
            for act in self.interval_menu.actions():
                if act.text().startswith(str(self.poll_interval)):
                    act.setChecked(True)
                else:
                    act.setChecked(False)
        if hasattr(self, 'status_action'):
            self.status_action.setIcon(self.get_battery_status_icon(self.battery_percentage, self.is_charging))

    def set_interval(self, seconds):
        self.poll_interval = seconds
        self.settings.setValue("poll_interval", seconds)
        self.poll_timer.setInterval(seconds * 1000)
        self.poll_timer.start()

    def toggle_autostart(self, checked):
        self.autostart_enabled = checked
        self.settings.setValue("autostart", checked)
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
    lock_path = os.path.join(QtCore.QStandardPaths.writableLocation(QtCore.QStandardPaths.StandardLocation.TempLocation), "logitech-battery-tray.lock")
    lock_file = QtCore.QLockFile(lock_path)
    if not lock_file.tryLock(100):
        print("Logitech Battery Tray is already running. Exiting.", file=sys.stderr)
        sys.exit(0)

    app = LogitechBatteryTrayApp(sys.argv)
    exit_func = getattr(app, 'exec', getattr(app, 'exec_', None))
    exit_code = exit_func() if exit_func else 0
    lock_file.unlock()
    sys.exit(exit_code)
