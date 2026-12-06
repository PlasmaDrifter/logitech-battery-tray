# Logitech Battery Monitor System Tray

[![Version](https://img.shields.io/badge/version-1.1.9-blue?style=for-the-badge)](https://github.com/PlasmaDrifter/logitech-battery-tray)
[![Python 3.8+](https://img.shields.io/badge/Python-3.8+-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![PySide6](https://img.shields.io/badge/GUI-PySide6%2FPyQt5-41CD52?style=for-the-badge&logo=qt&logoColor=white)](https://pypi.org/project/PySide6/)
[![Linux](https://img.shields.io/badge/Platform-Linux%20%2F%20KDE%20Plasma-FCC624?style=for-the-badge&logo=linux&logoColor=black)](https://kde.org/plasma-desktop/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg?style=for-the-badge)](LICENSE)

A lightweight, feature-rich system tray battery monitor for Logitech wireless mice (such as the G502 X, PRO X Superlight, G305, etc.) on Linux desktops. Built natively with Python and PySide6/PyQt5, it provides real-time charge monitoring, battery depletion rate estimation, per-profile hardware polling rate control (letting you lower polling rate to reduce battery drain while automatically switching with your active onboard profile), custom vector layouts, and colored icon themes with zero background CPU overhead.

---

## Previews

### Settings & Preferences (General & Alerts, Appearance, Mouse Profiles)
![Preferences Window](assets/preferences_preview.png)

### System Tray Menu & Battery States
![Tray Menu States](assets/tray_menu_all_states.png)

### Programmatic Battery Layout Styles
![Programmatic Styles Gallery](assets/preview_styles.png)

### Colored SVG Theme Icons (60 Vector SVGs Included)
![Colored Icon Themes](assets/preview_colors.png)

---

## Features

- **Direct HID Probing**: Low-level communication over `/dev/hidraw*` with Logitech receivers for fast, accurate battery reports without daemon overhead.
- **Hardware Polling Rate & Onboard Profile Control**: Lower your mouse polling rate (`1000 Hz`, `500 Hz`, `250 Hz`, `125 Hz`) over HID++ (`0x8060` / `0x8100`) to help reduce active battery drain, configure per-profile polling rates and available profile slots, and switch between onboard profiles from the tray so the polling rate automatically changes with the active profile.
- **Dynamic Condition Colored Progress Bar**: Visual battery level indicator in the context menu with condition colors:
  - 🟩 **Charging**
  - ⬜ **Normal Discharging**
  - 🟧 **Warning Threshold** (guaranteed minimum 1-block display)
  - 🟥 **Critical Threshold** (guaranteed minimum 1-block display)
  - ⬛ **Empty Capacity Slots**
- **Configurable Desktop Notifications**: Native desktop notifications when crossing **Critical**, **Warning**, and **Full Charge** thresholds, each with an independent enable/disable toggle.
- **Smart Notification Latching**: Anti-spam latching alerts only once per threshold crossing and resets automatically when battery state changes.
- **Configurable Full Charge Threshold**: User-adjustable threshold (80%–100%) to reset the runtime clock and discharge cycle estimator without waiting for 100% trickle charging.
- **Time-Remaining & Charge ETA Estimator**: Exponentially time-weighted multi-scale drain regression (adapting across RGB/load shifts and day/night idle cycles without diurnal swings), gap compensation across restarts, and charging time-to-full estimation.
- **Runtime & On-Charger Tracking**: Real-time counters for elapsed battery runtime since last full charge and active time connected to a charger.
- **6 Programmatic Vector Styles**:
  - **Solid Continuous**
  - **Segmented (3 Blocks)**
  - **Minimalist Outline**
  - **Rounded Capsule**
  - **Rainbow Gradient**
  - **Circular Ring Gauge**
- **60 Included Colored SVG Theme Icons**: Full multi-level icon packs across 12 distinct color themes.
- **Vertical & Horizontal Layouts**: Custom icon orientations tailored to top, bottom, or vertical panel docks.
- **Real-Time Live Previews**: Changes in the Preferences dialog apply immediately to the tray icon and menu.
- **Native KDE Breeze & Dark Theme Support**: Follows system palette with custom color pickers for every battery state.
- **Autostart Support**: Easily toggle boot autostart directly from the context menu or Preferences.

---

## Requirements & Dependencies

- **Python**: 3.8 or higher
- **GUI Framework**: `PySide6` (or `PyQt6` / `PyQt5`)
- **Process Utility**: `setproctitle` (optional)
- **Native Wayland SNI Tray**: `PyGObject` (`python3-gobject` / `python3-gi`, optional; enables native left-click `ItemIsMenu` tray support on KDE Plasma Wayland, falling back to `QSystemTrayIcon` if absent)
- **System Permissions**: Read/Write access to `/dev/hidraw*` device nodes (configured via udev rule).

---

## Installation

### Automated Installation (Recommended)

Clone the repository and run the installer:

```bash
git clone https://github.com/PlasmaDrifter/logitech-battery-tray.git
cd logitech-battery-tray
chmod +x install.sh
./install.sh
```

#### Installer Options
- **Enable Autostart on Boot**:
  ```bash
  ./install.sh --autostart
  ```
- **Install Logitech HID++ udev Rules (requires sudo)**:
  ```bash
  ./install.sh --udev
  ```

#### What `install.sh` Does
1. Verifies Python 3 (>= 3.8) and installs any missing Python packages via pip if necessary.
2. Installs application files to `~/.local/share/logitech-battery-tray/`.
3. Creates a command-line launcher at `~/.local/bin/logitech-battery-tray`.
4. Installs the vector application icon to `~/.local/share/icons/hicolor/scalable/apps/logitech-battery-tray.svg`.
5. Installs the desktop application launcher to `~/.local/share/applications/logitech-battery-tray.desktop`.
6. Checks for Logitech USB receiver udev permissions and refreshes system icon and desktop databases.

---

### Manual Installation (Alternative)

#### 1. Install Python Dependencies
```bash
pip install -r requirements.txt
```

#### 2. Setup USB udev Permissions (Linux)
To allow querying Logitech receiver devices without running as root, add your user to the `input` or `plugdev` group and install a udev rule:

```bash
# Add udev rule for Logitech HID++ receivers
echo 'KERNEL=="hidraw*", SUBSYSTEM=="hidraw", ATTRS{idVendor}=="046d", MODE="0666"' | sudo tee /etc/udev/rules.d/99-logitech-wheel.rules

# Reload udev rules
sudo udevadm control --reload-rules
sudo udevadm trigger
```

---

## Updating

To update an existing installation to the latest version:

```bash
cd logitech-battery-tray
git pull
./install.sh
```

If the tray monitor is currently running, relaunch it to apply updates:
```bash
killall -q logitech-battery-tray || true
logitech-battery-tray &
```

---

## Uninstallation

To remove the application, CLI launcher, desktop entries, and icons:

```bash
chmod +x uninstall.sh
./uninstall.sh
```

To also delete saved user configurations (`~/.config/logitech-battery-tray`):

```bash
./uninstall.sh --purge
```

---

## Usage

Launch the application using any of the following methods:

- **Application Menu**: Search for **Logitech Battery** in your desktop environment's launcher (KDE Plasma, GNOME, etc.).
- **Command Line**: Run `logitech-battery-tray` from any terminal.
- **Direct Script**: Run `python3 logitech_battery.py` from the project directory.

### System Tray Menu (Left-Click or Right-Click)
- **Logitech Device**: Connected device model name.
- **Battery Status & Progress Bar**: Live battery percentage, condition-colored progress bar, and status icon.
- **Estimated Time Left**: Remaining hours estimate calculated from recent discharge rate (or estimated time to full while charging).
- **Drain Rate**: Displays overall cycle drain rate alongside the trailing 2-hour drain rate (`X.XX%/hr (Y.YY%/hr)`).
- **Charging State**: Detailed charging indicator (`Charging`, `Charging (Almost Full)`, `Fully Charged`, `Charging (Slow)`) displayed when connected to a charger.
- **Runtime Tracker**: Elapsed time since reaching the full charge threshold (or elapsed time on charger while charging).
- **Refresh Now**: Force an immediate battery query.
- **Onboard Profile**: Switch directly between enabled hardware onboard profiles (displaying each profile's name and polling rate).
- **Update Interval**: Select background battery check frequency (5s, 10s, 30s, 60s).
- **Polling Rate**: View and change the active profile's hardware report rate (1000 Hz, 500 Hz, 250 Hz, 125 Hz) directly over HID++.
- **Start on Boot**: Enable or disable user session autostart.
- **Preferences...**: Tabbed settings dialog (**General & Alerts**, **Appearance**, and **Mouse Profiles**) to configure thresholds, notifications, vector styles, colors, visual scale, and per-profile mouse polling rates / available profiles count.

---

## Configuration

Settings are saved in standard INI format at:
`~/.config/logitech-battery-tray/Settings.conf`

---

## License

This project is licensed under the [MIT License](LICENSE).

---

## Community & Discussions

Got questions, setup ideas, or feedback?

* Join our subreddit at [**r/PlasmaDrifterProjects**](https://reddit.com/r/PlasmaDrifterProjects) to discuss updates, get support, and share configurations.
* Contact directly via email at [**plasmadrifter121@gmail.com**](mailto:plasmadrifter121@gmail.com).

