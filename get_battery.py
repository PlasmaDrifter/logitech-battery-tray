#!/usr/bin/env python3
import json
import os
import select
import time


# HID++ 2.0 link-level errors indicating the target device index is offline/unknown
_OFFLINE_HIDPP20_ERRORS = {0x08, 0x09, 0x0A}


def get_logitech_hidraw_devices():
    """Return Logitech hidraw devices, prioritizing dedicated mouse/keyboard nodes."""
    devices = []
    for entry in sorted(os.listdir('/sys/class/hidraw/')):
        path = f"/sys/class/hidraw/{entry}/device"
        uevent_path = os.path.join(path, 'uevent')
        if not os.path.exists(uevent_path):
            continue
        try:
            with open(uevent_path, 'r') as f:
                content = f.read()

            vendor = None
            product = None
            name = ""
            for line in content.splitlines():
                if line.startswith('HID_ID='):
                    parts = line.split('=')[1].split(':')
                    if len(parts) >= 3:
                        vendor = parts[1].strip().lower().lstrip('0')
                        product = parts[2].strip().lower().lstrip('0')
                elif line.startswith('HID_NAME='):
                    name = line.split('=')[1]

            if vendor == '46d':
                devices.append({
                    'dev_path': f"/dev/{entry}",
                    'name': name,
                    'vendor': '046d',
                    'product': product
                })
        except (OSError, ValueError):
            pass
    # Prioritize dedicated mouse/keyboard devices over generic USB receiver nodes
    devices.sort(key=lambda d: 1 if 'receiver' in d['name'].lower() else 0)
    return devices


def _flush_fd(fd):
    """Drain any pending unread HID reports from fd."""
    try:
        while os.read(fd, 64):
            pass
    except OSError:
        pass


def _send_and_wait_hidpp(fd, cmd, device_idx, expected_feat_idx, expected_fn_sw, timeout_sec=0.25):
    """Write a short HID++ request and wait via select() for a matching response or error.

    Returns (data, is_offline_error). data is None on timeout or error.
    """
    try:
        os.write(fd, cmd)
    except OSError:
        return None, True

    deadline = time.monotonic() + timeout_sec
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, False
        try:
            readable, _, _ = select.select([fd], [], [], remaining)
        except (OSError, ValueError):
            return None, False
        if not readable:
            return None, False

        try:
            data = os.read(fd, 64)
        except BlockingIOError:
            continue
        except OSError:
            return None, True

        if not data or data[0] not in (0x10, 0x11) or len(data) < 5:
            continue
        if data[1] != device_idx:
            continue

        # HID++ 1.0 error frame
        if data[2] == 0x8F:
            return None, True

        # HID++ 2.0 error frame
        if data[2] == 0xFF and len(data) >= 6 and data[3] == expected_feat_idx and data[4] == expected_fn_sw:
            err_code = data[5]
            return None, (err_code in _OFFLINE_HIDPP20_ERRORS)

        if data[2] == expected_feat_idx and data[3] == expected_fn_sw:
            return data, False


def _query_feature_index_status(fd, device_idx, feature_id, sw_id=0x01):
    """Resolve an HID++ 2.0 feature index on device_idx. Returns (feat_idx, is_offline)."""
    expected_fn_sw = (0x0 << 4) | (sw_id & 0x0f)
    cmd = bytearray([0x10, device_idx, 0x00, expected_fn_sw, (feature_id >> 8) & 0xff, feature_id & 0xff, 0x00])
    data, is_offline = _send_and_wait_hidpp(fd, cmd, device_idx, 0x00, expected_fn_sw)
    if data and len(data) >= 5:
        feat_idx = data[4]
        return (feat_idx if feat_idx > 0 else None), is_offline
    return None, is_offline


def query_feature_index(fd, device_idx, feature_id, sw_id=0x01):
    """Resolve an HID++ 2.0 feature index on device_idx."""
    feat_idx, _ = _query_feature_index_status(fd, device_idx, feature_id, sw_id=sw_id)
    return feat_idx


def _query_feature_battery(fd, device_idx, feature_id, fn_id, sw_feat, sw_bat, protocol_name):
    """Query a single HID++ battery feature (0x1004 or 0x1000).

    Returns (result_dict_or_None, should_stop_device_idx).
    """
    _flush_fd(fd)
    feature_idx, is_offline = _query_feature_index_status(fd, device_idx, feature_id, sw_id=sw_feat)
    if is_offline:
        return None, True
    if not feature_idx:
        return None, False

    expected_fn_sw = ((fn_id & 0x0f) << 4) | (sw_bat & 0x0f)
    bat_cmd = bytearray([0x10, device_idx, feature_idx, expected_fn_sw, 0x00, 0x00, 0x00])
    data, bat_offline = _send_and_wait_hidpp(fd, bat_cmd, device_idx, feature_idx, expected_fn_sw)
    if data and len(data) >= 7:
        percentage = data[4]
        status_code = data[6]
        # 0x00: Discharging, 0x01: Recharging, 0x02: Almost full, 0x03: Full, 0x04: Slow recharge
        # >= 0x05 indicates invalid battery or thermal/hardware error
        if 0 <= percentage <= 100 and status_code <= 0x04:
            is_charging = status_code in (0x01, 0x02, 0x03, 0x04)
            return {
                'percentage': percentage,
                'status_code': status_code,
                'is_charging': is_charging,
                'protocol': protocol_name
            }, True
    # Do not fall back to 0x1000 if 0x1004 was already identified on this device
    return None, (bat_offline or feature_id == 0x1004)


def query_battery(dev_path, device_idx):
    """Open dev_path and query Unified Battery (0x1004) then Legacy Battery Status (0x1000)."""
    try:
        fd = os.open(dev_path, os.O_RDWR | os.O_NONBLOCK)
    except OSError:
        return None

    try:
        for feature_id, fn_id, sw_feat, sw_bat, proto in (
            (0x1004, 0x1, 0x01, 0x02, 'Unified Battery (0x1004)'),
            (0x1000, 0x0, 0x03, 0x04, 'Battery Status (0x1000)'),
        ):
            res, stop = _query_feature_battery(fd, device_idx, feature_id, fn_id, sw_feat, sw_bat, proto)
            if res:
                return res
            if stop:
                return None
    finally:
        os.close(fd)
    return None

def main():
    devices = get_logitech_hidraw_devices()
    if not devices:
        print(json.dumps({"success": False, "error": "No Logitech HID devices found"}))
        return

    for dev in devices:
        for idx in [0x01, 0x02, 0xff]:
            res = query_battery(dev['dev_path'], idx)
            if res:
                status_str = "charging" if res['is_charging'] else "discharging"
                out = {
                    "success": True,
                    "percentage": res['percentage'],
                    "status": status_str,
                    "status_code": res['status_code'],
                    "protocol": res['protocol'],
                    "device_name": dev['name'],
                    "dev_path": dev['dev_path']
                }
                print(json.dumps(out))
                return

    print(json.dumps({"success": False, "error": "Logitech device found but did not respond to battery queries"}))

if __name__ == '__main__':
    main()
