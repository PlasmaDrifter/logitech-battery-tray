#!/usr/bin/env python3
import contextlib
import fcntl
import json
import os
import select
import sys
import tempfile
import time

# HID++ 2.0 feature IDs
_FEATURE_REPORT_RATE = 0x8060
_FEATURE_ONBOARD_PROFILES = 0x8100

_REPORT_RATE_MS_TO_HZ = {1: 1000, 2: 500, 4: 250, 8: 125}
_REPORT_RATE_HZ_TO_MS = {hz: ms for ms, hz in _REPORT_RATE_MS_TO_HZ.items()}

# HID++ 1.0/2.0 link-level errors indicating the target device index is offline/unknown/unsupported
_OFFLINE_HIDPP10_ERRORS = {0x01, 0x08, 0x09, 0x0A}
_OFFLINE_HIDPP20_ERRORS = {0x08, 0x09, 0x0A}

_SW_SEQ = 0


@contextlib.contextmanager
def _hidraw_lock(timeout_sec=3.0):
    """Serialize concurrent get_battery.py processes accessing Logitech hidraw devices."""
    lock_dir = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    lock_path = os.path.join(lock_dir, f"logitech-battery-hidraw-{os.getuid()}.lock")
    lock_fd = None
    acquired = False
    try:
        try:
            lock_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            lock_fd = os.open(lock_path, lock_flags, 0o600)
        except OSError:
            yield True
            return
        deadline = time.monotonic() + timeout_sec
        while True:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.025)
            except OSError:
                yield True
                return
        yield True
    finally:
        if lock_fd is not None:
            if acquired:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(lock_fd)
            except OSError:
                pass


def _next_sw_id():
    """Return a rotating HID++ 2.0 software ID (1..15) so delayed replies cannot desync."""
    global _SW_SEQ
    _SW_SEQ = (_SW_SEQ % 15) + 1
    return _SW_SEQ


def get_logitech_hidraw_devices():
    """Return Logitech hidraw devices, prioritizing dedicated mouse/keyboard nodes."""
    if not os.path.isdir('/sys/class/hidraw/'):
        return []
    devices = []
    for entry in sorted(os.listdir('/sys/class/hidraw/')):
        path = f"/sys/class/hidraw/{entry}/device"
        uevent_path = os.path.join(path, 'uevent')
        if not os.path.exists(uevent_path):
            continue
        try:
            with open(uevent_path) as f:
                content = f.read()

            vendor = None
            product = None
            name = ""
            for line in content.splitlines():
                if line.startswith('HID_ID='):
                    parts = line.split('=', 1)[1].split(':')
                    if len(parts) >= 3:
                        vendor = parts[1].strip().lower().lstrip('0')
                        product = parts[2].strip().lower().lstrip('0')
                elif line.startswith('HID_NAME='):
                    name = line.split('=', 1)[1]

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
            if len(data) >= 6 and data[3] == expected_feat_idx and data[4] == expected_fn_sw:
                return None, (data[5] in _OFFLINE_HIDPP10_ERRORS)
            continue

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


def query_battery(dev_path, device_idx, include_report_rate=False):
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
                if include_report_rate:
                    rate_hz, supported, is_offline, ctx = _query_report_rate_status_fd(fd, device_idx)
                    if rate_hz is not None:
                        res['report_rate_hz'] = rate_hz
                    if supported:
                        res['supported_report_rates'] = supported
                    if not is_offline:
                        prof_info = _list_onboard_profiles_fd(fd, device_idx, ctx=ctx)
                        if prof_info:
                            res.update(prof_info)
                return res
            if stop:
                return None
    finally:
        os.close(fd)
    return None


def _crc16_ccitt(data):
    """Compute Logitech HID++ 2.0 CRC-16 CCITT checksum over onboard sector payload."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if (crc & 0x8000) else (crc << 1)
            crc &= 0xFFFF
    return crc


def _seal_sector(raw_payload, pad_byte, sec_size):
    """Build a CRC-16 CCITT sealed sector payload of exact length `sec_size`."""
    data_len = max(32, sec_size - 2)
    buf = bytearray(raw_payload[:data_len])
    fill = pad_byte & 0xFF
    while len(buf) < data_len:
        buf.append(fill)
    crc = _crc16_ccitt(bytes(buf))
    return bytes(buf) + bytes([(crc >> 8) & 0xFF, crc & 0xFF])


def _hidpp20_long_request(fd, device_idx, feat_idx, fn_id, params=b"", sw_id=None, timeout_sec=0.3):
    """Send an HID++ 2.0 Long (0x11) request and wait for a matching response."""
    _flush_fd(fd)
    sid = _next_sw_id() if sw_id is None else sw_id
    expected_fn_sw = ((fn_id & 0x0F) << 4) | (sid & 0x0F)
    cmd = bytearray([0x11, device_idx, feat_idx, expected_fn_sw]) + bytearray(params)
    if len(cmd) < 20:
        cmd.extend(b"\x00" * (20 - len(cmd)))
    return _send_and_wait_hidpp(fd, cmd[:20], device_idx, feat_idx, expected_fn_sw, timeout_sec=timeout_sec)


def _decode_supported_rates(mask):
    """Decode HID++ 0x8060 getReportRateList bitmask into descending Hz list."""
    supported = [
        hz for ms, hz in sorted(_REPORT_RATE_MS_TO_HZ.items())
        if mask & (1 << (ms - 1))
    ]
    return supported or [1000, 500, 250, 125]


def _read_onboard_range(fd, device_idx, prof_idx, sector, start_offset, length):
    """Read `length` bytes starting at `start_offset` from an HID++ 0x8100 sector."""
    data = bytearray()
    offset = 0
    while offset < length:
        abs_off = start_offset + offset
        chunk_len = min(16, length - offset)
        read_offset = abs_off if (chunk_len == 16 or abs_off < 16) else (abs_off - (16 - chunk_len))
        resp, _ = _hidpp20_long_request(
            fd,
            device_idx,
            prof_idx,
            0x05,
            bytes([
                (sector >> 8) & 0xFF,
                sector & 0xFF,
                (read_offset >> 8) & 0xFF,
                read_offset & 0xFF,
            ]),
        )
        if not resp or len(resp) < 20:
            break
        start = abs_off - read_offset
        data.extend(resp[4 + start : 4 + start + chunk_len])
        offset += chunk_len
    return bytes(data)


def _read_onboard_sector(fd, device_idx, prof_idx, sector, length):
    """Read `length` bytes from an HID++ 0x8100 onboard memory sector."""
    return _read_onboard_range(fd, device_idx, prof_idx, sector, 0, length)


def _write_onboard_sector(fd, device_idx, prof_idx, sector, sealed, pad_byte=0x00):
    """Write CRC-sealed onboard sector via HID++ 0x8100 open/write/commit and verify."""
    length = len(sealed)
    open_req = bytes([
        (sector >> 8) & 0xFF,
        sector & 0xFF,
        0x00,
        0x00,
        (length >> 8) & 0xFF,
        length & 0xFF,
    ])
    resp, _ = _hidpp20_long_request(fd, device_idx, prof_idx, 0x06, open_req)
    if not resp:
        return False

    fill = bytes([pad_byte & 0xFF])
    for offset in range(0, length, 16):
        chunk = sealed[offset : offset + 16].ljust(16, fill)
        wresp, _ = _hidpp20_long_request(fd, device_idx, prof_idx, 0x07, chunk)
        if not wresp:
            # Avoid committing partial data with 0x08; issue a benign Sector 0 read to re-sync.
            _hidpp20_long_request(fd, device_idx, prof_idx, 0x05, b"\x00\x00\x00\x00")
            return False

    commit_resp, _ = _hidpp20_long_request(fd, device_idx, prof_idx, 0x08)
    if not commit_resp:
        return False

    read_back = _read_onboard_sector(fd, device_idx, prof_idx, sector, length)
    return len(read_back) == length and read_back == sealed


def _get_onboard_descr(fd, device_idx, prof_idx):
    """Return (sector_size, profile_count) from HID++ 0x8100 getProfilesDescr."""
    descr_resp, _ = _hidpp20_long_request(fd, device_idx, prof_idx, 0x00)
    sec_size = ((descr_resp[11] << 8) | descr_resp[12]) if (descr_resp and len(descr_resp) >= 13) else 255
    if sec_size not in (255, 256, 512, 1024):
        sec_size = 255
    prof_count = (descr_resp[7] or 5) if (descr_resp and len(descr_resp) >= 8) else 5
    prof_count = max(1, min(5, int(prof_count)))
    return sec_size, prof_count


def _get_onboard_context(fd, device_idx):
    """Return (prof_idx, active_slot, sector_size, profile_count) in 0x8100 onboard mode, else None."""
    prof_idx, is_offline = _query_feature_index_status(fd, device_idx, _FEATURE_ONBOARD_PROFILES, sw_id=0x05)
    if is_offline or not prof_idx:
        return None
    mode_resp, _ = _hidpp20_long_request(fd, device_idx, prof_idx, 0x02)
    if not mode_resp or len(mode_resp) < 5 or mode_resp[4] != 0x01:
        return None
    ap_resp, _ = _hidpp20_long_request(fd, device_idx, prof_idx, 0x04)
    if not ap_resp or len(ap_resp) < 6:
        return None
    slot = ((ap_resp[4] << 8) | ap_resp[5]) & 0xFF
    if not (1 <= slot <= 5):
        return None
    sec_size, prof_count = _get_onboard_descr(fd, device_idx, prof_idx)
    return prof_idx, slot, sec_size, prof_count


def _decode_profile_name_bytes(name_bytes, slot):
    """Decode UTF-16LE profile name from a 48-byte name slice."""
    if len(name_bytes) < 2:
        return f"Profile {slot}"
    name = name_bytes[:48].decode("utf-16le", errors="ignore").split("\x00", 1)[0].strip("\uffff").strip()
    if not name or name == "PROFILE_NAME_DEFAULT":
        return f"Profile {slot}"
    return name


def _parse_sec0_enabled(sec0, profile_count):
    """Return dict mapping slot (1..profile_count) -> enabled bool from Sector 0."""
    enabled = {}
    for slot in range(1, profile_count + 1):
        off = (slot - 1) * 4
        if len(sec0) >= off + 3 and sec0[off] == 0x00 and sec0[off + 1] == slot:
            enabled[slot] = (sec0[off + 2] == 1)
        else:
            enabled[slot] = (slot == 1)
    return enabled


def _list_onboard_profiles_fd(fd, device_idx, ctx=None):
    """Return active slot, profile_count, and profile metadata over HID++ 0x8100, or None."""
    if ctx is None:
        ctx = _get_onboard_context(fd, device_idx)
    if not ctx:
        return None
    prof_idx, active_slot, sec_size, profile_count = ctx
    sec0 = _read_onboard_sector(fd, device_idx, prof_idx, 0, min(32, sec_size))
    enabled_map = _parse_sec0_enabled(sec0, profile_count)

    profiles = []
    for slot in range(1, profile_count + 1):
        head = _read_onboard_range(fd, device_idx, prof_idx, slot, 0, 16)
        rate_hz = _REPORT_RATE_MS_TO_HZ.get(head[0]) if head else None
        name_slice = _read_onboard_range(fd, device_idx, prof_idx, slot, 160, 48) if sec_size >= 208 else b""
        name = _decode_profile_name_bytes(name_slice, slot)
        profiles.append({
            "slot": slot,
            "name": name,
            "enabled": bool(enabled_map.get(slot, False)),
            "report_rate_hz": rate_hz,
        })

    return {
        "active_profile": active_slot,
        "profile_count": profile_count,
        "profiles": profiles,
    }


def _reload_onboard_profile(fd, device_idx, prof_idx, slot, profile_count=5):
    """Cycle active onboard profile so mouse RAM picks up updated flash bytes immediately."""
    max_slot = max(1, min(5, int(profile_count)))
    sec0 = _read_onboard_sector(fd, device_idx, prof_idx, 0, min(32, max_slot * 4 + 12))
    alt_slot = None
    for cand in range(1, max_slot + 1):
        if cand == slot:
            continue
        off = (cand - 1) * 4
        if len(sec0) >= off + 3 and sec0[off] == 0x00 and sec0[off + 1] == cand and sec0[off + 2] == 1:
            alt_slot = cand
            break
    cycled = False
    if alt_slot is not None:
        alt_res, _ = _hidpp20_long_request(
            fd, device_idx, prof_idx, 0x03, bytes([(alt_slot >> 8) & 0xFF, alt_slot & 0xFF])
        )
        if alt_res is not None:
            time.sleep(0.05)
            cycled = True
    if not cycled:
        _hidpp20_long_request(fd, device_idx, prof_idx, 0x01, bytes([0x02]))
        time.sleep(0.02)
        _hidpp20_long_request(fd, device_idx, prof_idx, 0x01, bytes([0x01]))
        time.sleep(0.02)
    res, _ = _hidpp20_long_request(fd, device_idx, prof_idx, 0x03, bytes([(slot >> 8) & 0xFF, slot & 0xFF]))
    return res is not None


def _update_sec0_enabled(fd, device_idx, prof_idx, sec_size, profile_count, enabled_updates):
    """Persist enabled flags into Sector 0 while verifying existing CRC-16 and preserving trailing bytes."""
    sec0 = _read_onboard_sector(fd, device_idx, prof_idx, 0, sec_size)
    expected_crc = ((sec0[-2] << 8) | sec0[-1]) if len(sec0) == sec_size else -1
    if len(sec0) != sec_size or len(sec0) < 34 or _crc16_ccitt(sec0[:-2]) != expected_crc:
        return False
    usable = sec_size - 2
    sec0_b = bytearray(sec0[:usable])

    changed = False
    for slot, flag in enabled_updates.items():
        if not (1 <= slot <= profile_count):
            continue
        off = (slot - 1) * 4
        if off + 4 > usable:
            return False
        desired = 1 if flag else 0
        if sec0_b[off] != 0x00 or sec0_b[off + 1] != slot or sec0_b[off + 2] != desired or sec0_b[off + 3] != 0x00:
            sec0_b[off] = 0x00
            sec0_b[off + 1] = slot & 0xFF
            sec0_b[off + 2] = desired
            sec0_b[off + 3] = 0x00
            changed = True

    if not changed:
        return True
    sealed = _seal_sector(sec0_b, 0xFF, sec_size)
    return _write_onboard_sector(fd, device_idx, prof_idx, 0, sealed, pad_byte=0xFF)


def _query_report_rate_status_fd(fd, device_idx):
    """Read active report rate, supported list, offline flag, and onboard ctx from an open HID++ fd."""
    _flush_fd(fd)
    rate_idx, is_offline = _query_feature_index_status(fd, device_idx, _FEATURE_REPORT_RATE, sw_id=0x06)
    if is_offline:
        return None, [], True, None

    supported = []
    if rate_idx:
        list_resp, _ = _hidpp20_long_request(fd, device_idx, rate_idx, 0x00, sw_id=0x06)
        if list_resp and len(list_resp) >= 5:
            supported = _decode_supported_rates(list_resp[4])
        cur_resp, _ = _hidpp20_long_request(fd, device_idx, rate_idx, 0x01, sw_id=0x06)
        if cur_resp and len(cur_resp) >= 5:
            hz = _REPORT_RATE_MS_TO_HZ.get(cur_resp[4])
            if hz is not None:
                return hz, (supported or [1000, 500, 250, 125]), False, None

    ctx = _get_onboard_context(fd, device_idx)
    if ctx:
        prof_idx, slot, _sec_size, _prof_count = ctx
        raw = _read_onboard_range(fd, device_idx, prof_idx, slot, 0, 1)
        if raw:
            hz = _REPORT_RATE_MS_TO_HZ.get(raw[0])
            if hz is not None:
                return hz, (supported or [1000, 500, 250, 125]), False, ctx
    return None, supported, False, ctx


def _query_report_rate_fd(fd, device_idx):
    """Read active report rate (Hz) and supported rates list from an open HID++ fd."""
    rate_hz, supported, _is_offline, _ctx = _query_report_rate_status_fd(fd, device_idx)
    return rate_hz, supported


def _write_slot_report_rate(fd, device_idx, prof_idx, slot, sec_size, target_ms, is_active_slot, profile_count=5):
    """Patch report rate byte 0 in an onboard profile sector, preserving all other bytes."""
    raw = _read_onboard_sector(fd, device_idx, prof_idx, slot, sec_size)
    expected_crc = ((raw[-2] << 8) | raw[-1]) if len(raw) == sec_size else -1
    if len(raw) != sec_size or len(raw) < 208 or _crc16_ccitt(raw[:-2]) != expected_crc:
        return False, "Profile sector CRC check failed"
    if raw[0] != target_ms:
        updated = bytearray(raw)
        updated[0] = target_ms
        sealed = _seal_sector(updated[:-2], 0x00, sec_size)
        if not _write_onboard_sector(fd, device_idx, prof_idx, slot, sealed):
            return False, f"Failed writing onboard profile sector {slot}"
        if is_active_slot:
            _reload_onboard_profile(fd, device_idx, prof_idx, slot, profile_count=profile_count)
    return True, None


def _set_report_rate_fd(fd, device_idx, target_hz, target_slot=None):
    """Apply target_hz report rate via 0x8100 onboard flash (if active) and/or 0x8060."""
    target_ms = _REPORT_RATE_HZ_TO_MS.get(target_hz)
    if target_ms is None:
        return {"success": False, "error": f"Unsupported polling rate: {target_hz} Hz"}

    _flush_fd(fd)
    rate_idx, is_offline = _query_feature_index_status(fd, device_idx, _FEATURE_REPORT_RATE, sw_id=0x06)
    if is_offline:
        return None

    supported = [1000, 500, 250, 125]
    if rate_idx:
        list_resp, _ = _hidpp20_long_request(fd, device_idx, rate_idx, 0x00, sw_id=0x06)
        if list_resp and len(list_resp) >= 5:
            supported = _decode_supported_rates(list_resp[4])
            if target_hz not in supported:
                return {"success": False, "error": f"Device does not support {target_hz} Hz"}

    wrote = False
    ctx = _get_onboard_context(fd, device_idx)
    if ctx:
        prof_idx, active_slot, sec_size, prof_count = ctx
        slot = active_slot if target_slot is None else target_slot
        if not (1 <= slot <= prof_count):
            return {"success": False, "error": f"Invalid profile slot: {slot}"}
        ok, err = _write_slot_report_rate(
            fd,
            device_idx,
            prof_idx,
            slot,
            sec_size,
            target_ms,
            is_active_slot=(slot == active_slot),
            profile_count=prof_count,
        )
        if not ok:
            return {"success": False, "error": err or f"Failed updating profile {slot}"}
        wrote = True

    if rate_idx and not wrote and target_slot is None:
        res, _ = _hidpp20_long_request(fd, device_idx, rate_idx, 0x02, bytes([target_ms]), sw_id=0x06)
        if not res:
            return {"success": False, "error": "Failed setting report rate via HID++ 0x8060"}
        wrote = True

    if not wrote:
        return None

    actual_hz, _ = _query_report_rate_fd(fd, device_idx)
    if target_slot is None and rate_idx and actual_hz != target_hz:
        _hidpp20_long_request(fd, device_idx, rate_idx, 0x02, bytes([target_ms]), sw_id=0x06)
        actual_hz, _ = _query_report_rate_fd(fd, device_idx)

    out = {
        "success": True,
        "report_rate_hz": actual_hz if actual_hz is not None else target_hz,
        "supported_report_rates": supported,
    }
    if target_slot is not None and ctx:
        prof_info = _list_onboard_profiles_fd(fd, device_idx, ctx=ctx)
        if prof_info:
            out.update(prof_info)
    return out


def _set_active_profile_fd(fd, device_idx, target_slot):
    """Switch active HID++ 0x8100 onboard profile to target_slot."""
    _flush_fd(fd)
    ctx = _get_onboard_context(fd, device_idx)
    if not ctx:
        return None
    prof_idx, _cur_slot, sec_size, profile_count = ctx
    if not (1 <= target_slot <= profile_count):
        return {"success": False, "error": f"Profile {target_slot} is out of range (1..{profile_count})"}

    if not _update_sec0_enabled(fd, device_idx, prof_idx, sec_size, profile_count, {target_slot: True}):
        return {"success": False, "error": f"Failed enabling profile slot {target_slot}"}

    res, _ = _hidpp20_long_request(
        fd, device_idx, prof_idx, 0x03, bytes([(target_slot >> 8) & 0xFF, target_slot & 0xFF])
    )
    if not res:
        return {"success": False, "error": f"Failed switching to profile {target_slot}"}

    time.sleep(0.06)
    _flush_fd(fd)
    rate_hz, supported, _is_offline, new_ctx = _query_report_rate_status_fd(fd, device_idx)
    prof_info = _list_onboard_profiles_fd(fd, device_idx, ctx=new_ctx) or {}
    out = {
        "success": True,
        "active_profile": prof_info.get("active_profile", target_slot),
        "profile_count": prof_info.get("profile_count", profile_count),
        "profiles": prof_info.get("profiles", []),
        "supported_report_rates": supported or [1000, 500, 250, 125],
    }
    if rate_hz is not None:
        out["report_rate_hz"] = rate_hz
    return out


def _apply_profiles_fd(fd, device_idx, spec):
    """Apply per-profile enabled states, polling rates, and active slot in one HID++ session."""
    if not isinstance(spec, dict):
        return {"success": False, "error": "Invalid profile specification: expected JSON object"}
    raw_entries = spec.get("profiles", [])
    if raw_entries is None:
        entries = []
    elif isinstance(raw_entries, list):
        entries = raw_entries
    else:
        return {"success": False, "error": "Invalid profile specification: 'profiles' must be a list"}

    _flush_fd(fd)
    ctx = _get_onboard_context(fd, device_idx)
    if not ctx:
        return None
    prof_idx, active_slot, sec_size, profile_count = ctx

    rate_idx, _ = _query_feature_index_status(fd, device_idx, _FEATURE_REPORT_RATE, sw_id=0x06)
    supported = [1000, 500, 250, 125]
    if rate_idx:
        list_resp, _ = _hidpp20_long_request(fd, device_idx, rate_idx, 0x00, sw_id=0x06)
        if list_resp and len(list_resp) >= 5:
            supported = _decode_supported_rates(list_resp[4])

    # Validate all requested entries and polling rates before mutating flash memory
    enabled_updates = {}
    rate_updates = []
    for entry in entries:
        if not isinstance(entry, dict):
            return {"success": False, "error": "Invalid profile entry: expected object"}
        try:
            slot = int(entry.get("slot", 0))
        except (TypeError, ValueError):
            return {"success": False, "error": f"Invalid profile slot: {entry.get('slot')!r}"}
        if not (1 <= slot <= profile_count):
            continue
        if "enabled" in entry:
            enabled_updates[slot] = bool(entry["enabled"])
        hz_raw = entry.get("report_rate_hz")
        if hz_raw is not None:
            try:
                hz = int(hz_raw)
            except (TypeError, ValueError):
                return {"success": False, "error": f"Invalid polling rate for profile {slot}: {hz_raw!r}"}
            target_ms = _REPORT_RATE_HZ_TO_MS.get(hz)
            if target_ms is None or hz not in supported:
                return {"success": False, "error": f"Unsupported polling rate for profile {slot}: {hz} Hz"}
            rate_updates.append((slot, target_ms))

    desired_active = spec.get("active_profile")
    if desired_active is not None:
        try:
            target_active = int(desired_active)
        except (TypeError, ValueError):
            return {"success": False, "error": f"Invalid active profile: {desired_active!r}"}
    else:
        target_active = active_slot
    target_active = max(1, min(profile_count, target_active))

    sec0 = _read_onboard_sector(fd, device_idx, prof_idx, 0, min(32, sec_size))
    current_enabled = _parse_sec0_enabled(sec0, profile_count)
    merged_enabled = dict(current_enabled)
    merged_enabled.update(enabled_updates)
    merged_enabled[target_active] = True
    if not any(merged_enabled.values()):
        merged_enabled[1] = True

    if not _update_sec0_enabled(fd, device_idx, prof_idx, sec_size, profile_count, merged_enabled):
        return {"success": False, "error": "Failed updating profile enable flags"}

    for slot, target_ms in rate_updates:
        ok, err = _write_slot_report_rate(
            fd,
            device_idx,
            prof_idx,
            slot,
            sec_size,
            target_ms,
            is_active_slot=(slot == target_active and slot == active_slot),
            profile_count=profile_count,
        )
        if not ok:
            return {"success": False, "error": err or f"Failed updating profile {slot}"}

    if target_active != active_slot:
        sw_res, _ = _hidpp20_long_request(
            fd, device_idx, prof_idx, 0x03, bytes([(target_active >> 8) & 0xFF, target_active & 0xFF])
        )
        if not sw_res:
            return {"success": False, "error": f"Failed switching to profile {target_active}"}
        time.sleep(0.03)

    rate_hz, _sup, _is_offline, new_ctx = _query_report_rate_status_fd(fd, device_idx)
    prof_info = _list_onboard_profiles_fd(fd, device_idx, ctx=new_ctx) or {}
    out = {
        "success": True,
        "active_profile": prof_info.get("active_profile", target_active),
        "profile_count": prof_info.get("profile_count", profile_count),
        "profiles": prof_info.get("profiles", []),
        "supported_report_rates": supported,
    }
    if rate_hz is not None:
        out["report_rate_hz"] = rate_hz
    return out


def _run_on_first_device(handler, fallback_error):
    """Run an fd-based HID++ handler across prioritized Logitech hidraw nodes."""
    devices = get_logitech_hidraw_devices()
    if not devices:
        return {"success": False, "error": "No Logitech HID devices found"}

    for dev in devices:
        for idx in (0x01, 0x02, 0xFF):
            try:
                fd = os.open(dev['dev_path'], os.O_RDWR | os.O_NONBLOCK)
            except OSError:
                continue
            try:
                res = handler(fd, idx, dev)
                if res is not None:
                    res.setdefault("device_name", dev['name'])
                    res.setdefault("dev_path", dev['dev_path'])
                    return res
            finally:
                os.close(fd)
    return {"success": False, "error": fallback_error}


def query_report_rate():
    """Return active polling rate, supported rates, and onboard profile metadata."""
    def _handle(fd, idx, dev):
        rate_hz, supported, is_offline, ctx = _query_report_rate_status_fd(fd, idx)
        if is_offline:
            return None
        prof_info = _list_onboard_profiles_fd(fd, idx, ctx=ctx)
        if rate_hz is None and not prof_info:
            return None
        out = {
            "success": True,
            "supported_report_rates": supported or [1000, 500, 250, 125],
        }
        if rate_hz is not None:
            out["report_rate_hz"] = rate_hz
        if prof_info:
            out.update(prof_info)
        return out

    return _run_on_first_device(_handle, "Device does not report polling rate")


def set_report_rate(target_hz, target_slot=None):
    """Set polling rate (Hz) on target_slot or active profile across detected Logitech devices."""
    return _run_on_first_device(
        lambda fd, idx, dev: _set_report_rate_fd(fd, idx, target_hz, target_slot=target_slot),
        "Device did not accept polling rate update",
    )


def set_active_profile(target_slot):
    """Switch active HID++ 0x8100 onboard profile slot."""
    return _run_on_first_device(
        lambda fd, idx, dev: _set_active_profile_fd(fd, idx, target_slot),
        "Device does not support onboard profile switching",
    )


def apply_profiles(spec):
    """Apply multi-profile configuration (enabled flags, polling rates, active slot)."""
    return _run_on_first_device(
        lambda fd, idx, dev: _apply_profiles_fd(fd, idx, spec),
        "Device does not support onboard profile configuration",
    )


def main(argv=None):
    args = sys.argv[1:] if argv is None else list(argv)

    if "--get-rate" in args or "--get-profiles" in args:
        with _hidraw_lock() as ok:
            res = query_report_rate() if ok else {"success": False, "error": "Device busy (another query is in progress)"}
        print(json.dumps(res))
        return

    if "--set-profile" in args:
        pos = args.index("--set-profile")
        if pos + 1 >= len(args):
            print(json.dumps({"success": False, "error": "Missing profile slot after --set-profile"}))
            return
        try:
            slot = int(args[pos + 1])
        except ValueError:
            print(json.dumps({"success": False, "error": f"Invalid profile slot: {args[pos + 1]}"}))
            return
        with _hidraw_lock() as ok:
            res = set_active_profile(slot) if ok else {"success": False, "error": "Device busy (another query is in progress)"}
        print(json.dumps(res))
        return

    if "--apply-profiles" in args:
        pos = args.index("--apply-profiles")
        if pos + 1 >= len(args):
            print(json.dumps({"success": False, "error": "Missing JSON payload after --apply-profiles"}))
            return
        try:
            spec = json.loads(args[pos + 1])
        except (ValueError, TypeError) as e:
            print(json.dumps({"success": False, "error": f"Invalid JSON payload: {e}"}))
            return
        if not isinstance(spec, dict):
            print(json.dumps({"success": False, "error": "Invalid JSON payload: expected object"}))
            return
        with _hidraw_lock(timeout_sec=6.0) as ok:
            res = apply_profiles(spec) if ok else {"success": False, "error": "Device busy (another query is in progress)"}
        print(json.dumps(res))
        return

    if "--set-rate" in args:
        pos = args.index("--set-rate")
        if pos + 1 >= len(args):
            print(json.dumps({"success": False, "error": "Missing Hz value after --set-rate"}))
            return
        try:
            target_hz = int(args[pos + 1])
        except ValueError:
            print(json.dumps({"success": False, "error": f"Invalid Hz value: {args[pos + 1]}"}))
            return
        target_slot = None
        if "--profile" in args:
            ppos = args.index("--profile")
            if ppos + 1 >= len(args):
                print(json.dumps({"success": False, "error": "Missing slot after --profile"}))
                return
            try:
                target_slot = int(args[ppos + 1])
            except ValueError:
                print(json.dumps({"success": False, "error": f"Invalid profile slot: {args[ppos + 1]}"}))
                return
        with _hidraw_lock(timeout_sec=6.0) as ok:
            res = (
                set_report_rate(target_hz, target_slot=target_slot)
                if ok
                else {"success": False, "error": "Device busy (another query is in progress)"}
            )
        print(json.dumps(res))
        return

    include_rate = ("--with-rate" in args)
    with _hidraw_lock() as ok:
        if not ok:
            print(json.dumps({"success": False, "error": "Device busy (another query is in progress)"}))
            return
        devices = get_logitech_hidraw_devices()
        if not devices:
            print(json.dumps({"success": False, "error": "No Logitech HID devices found"}))
            return

        for dev in devices:
            for idx in [0x01, 0x02, 0xff]:
                res = query_battery(dev['dev_path'], idx, include_report_rate=include_rate)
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
                    for key in ('report_rate_hz', 'supported_report_rates', 'active_profile', 'profile_count', 'profiles'):
                        if key in res:
                            out[key] = res[key]
                    print(json.dumps(out))
                    return

    print(json.dumps({"success": False, "error": "Logitech device found but did not respond to battery queries"}))

if __name__ == '__main__':
    main()
