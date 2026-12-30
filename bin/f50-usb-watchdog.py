#!/usr/bin/env python3
'''M5 侧中兴 F50 Pro USB CDC-NCM 假死自动恢复看门狗。

背景：macOS 下 F50 Pro（19d2:1354，USB CDC-NCM）长时间高流量后可能出现
AppleUSBHost endpoint 0x82 事务错误（0xe00002ed），表现为网卡 IPv4/网关仍在、
Ipkts 彻底冻结、Oerrs 持续增长、网关不可达，而设备本体和 5G 蜂窝均正常。
通过 libusb_reset_device(0x19d2, 0x1354) 可在约 2 秒内热恢复 USB 网卡，不影响 Wi-Fi。

用法：
    python3 bin/f50-usb-watchdog.py --once          # 单次巡检（LaunchAgent 默认模式）
    python3 bin/f50-usb-watchdog.py --status        # 只读输出当前状态 JSON
    python3 bin/f50-usb-watchdog.py --dry-run       # 演练判定，不触发 USB reset
    python3 bin/f50-usb-watchdog.py --reset-now     # 人工立即执行一次 USB reset（仅限 GADGET_NCM）
'''
from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from f50pro.net import Nic, find_nic  # noqa: E402

VID_ZTE = 0x19D2
PID_NCM = 0x1354
VID_SPRD = 0x1782
USB_STATE_NAMES = {
    (VID_SPRD, 0x4D00): 'DOWNLOAD',
    (VID_ZTE, PID_NCM): 'GADGET_NCM',
    (VID_ZTE, 0x0246): 'GADGET_RNDIS',
    (VID_ZTE, 0x2D00): 'GADGET_2D00',
}
DEVICE_RE = re.compile(r'\+-o .*<class (?:IOUSBHostDevice|IOUSBDevice)(?:[, >])')
FIELD_RE = re.compile(r'"(idVendor|idProduct)"\s*=\s*(0[xX][0-9a-fA-F]+|[0-9]+)')

LIBUSB_SUCCESS = 0
LIBUSB_ERROR_NOT_FOUND = -5

DEFAULT_STATE_DIR = Path.home() / '.local' / 'state' / 'joker-f50-usb-watchdog'
DEFAULT_THRESHOLD = 2
DEFAULT_COOLDOWN = 120.0
DEFAULT_MAX_RESETS_PER_HOUR = 6
DEFAULT_STREAK_WINDOW = 120.0
DEFAULT_RECOVERY_WAIT = 8.0
DEFAULT_PROBE_TIMEOUT_MS = 1000
REQUIRED_PATH_ENTRIES = ('/usr/sbin', '/sbin', '/usr/bin', '/bin')


@dataclass(frozen=True)
class IfaceCounters:
    ipkts: int
    oerrs: int


@dataclass(frozen=True)
class ResetResult:
    ok: bool
    code: Optional[int]
    detail: str
    re_enumerated: bool = False


@dataclass
class Deps:
    get_usb_state: Callable[[], Optional[str]]
    find_nic: Callable[[], Optional[Nic]]
    read_counters: Callable[[str], Optional[IfaceCounters]]
    probe_gateway: Callable[[str, str], bool]
    reset_usb: Callable[[int, int], ResetResult]
    now: Callable[[], float]
    sleep: Callable[[float], None]


def ensure_system_path() -> None:
    '''确保 launchd 精简环境下系统命令目录在 PATH 中（f50pro.net 依赖它）。'''
    current = os.environ.get('PATH', '')
    parts = [p for p in current.split(os.pathsep) if p]
    missing = [p for p in REQUIRED_PATH_ENTRIES if p not in parts]
    if missing:
        os.environ['PATH'] = os.pathsep.join(parts + missing)


def classify_usb_ioreg(text: str) -> str:
    '''按 ioreg -p IOUSB -l -w 0 输出分类当前 F50 Pro USB 状态。'''
    devices: List[Dict[str, int]] = []
    current: Optional[Dict[str, int]] = None
    for line in text.splitlines():
        if DEVICE_RE.search(line):
            if current is not None:
                devices.append(current)
            current = {}
            continue
        if current is None:
            continue
        match = FIELD_RE.search(line)
        if match:
            current[match.group(1)] = int(match.group(2), 0)
    if current is not None:
        devices.append(current)
    pairs = {(d.get('idVendor'), d.get('idProduct')) for d in devices}
    for key, name in USB_STATE_NAMES.items():
        if key in pairs:
            return name
    if any(vendor in (VID_ZTE, VID_SPRD) for vendor, _ in pairs):
        return 'OTHER'
    return 'ABSENT'


def get_usb_state() -> Optional[str]:
    '''读取 ioreg 并返回 USB 状态；命令失败返回 None（fail-closed）。'''
    try:
        proc = subprocess.run(
            ['/usr/sbin/ioreg', '-p', 'IOUSB', '-l', '-w', '0'],
            capture_output=True,
            text=True,
            errors='replace',
            timeout=5.0,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    return classify_usb_ioreg(proc.stdout or '')


def parse_netstat_counters(text: str, iface: str) -> Optional[IfaceCounters]:
    '''解析 macOS netstat -I <iface> -b 的 <Link#...> 行，提取 Ipkts 与 Oerrs。'''
    for line in text.splitlines():
        tokens = line.split()
        if len(tokens) < 10:
            continue
        if tokens[0] != iface or not tokens[2].startswith('<Link#'):
            continue
        try:
            ipkts = int(tokens[-7])
            oerrs = int(tokens[-3])
        except ValueError:
            return None
        return IfaceCounters(ipkts=ipkts, oerrs=oerrs)
    return None


def read_iface_counters(iface: str) -> Optional[IfaceCounters]:
    try:
        proc = subprocess.run(
            ['/usr/sbin/netstat', '-I', iface, '-b'],
            capture_output=True,
            text=True,
            errors='replace',
            timeout=4.0,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    return parse_netstat_counters(proc.stdout or '', iface)


def probe_gateway(iface: str, gateway: str, timeout_ms: int = DEFAULT_PROBE_TIMEOUT_MS) -> bool:
    '''绑定指定网卡向网关发送单次 ICMP 探针，绕开代理/TUN 与 macOS Local Network Privacy。'''
    sub_timeout = max(4.0, (timeout_ms / 1000.0) + 3.0)
    try:
        proc = subprocess.run(
            ['/sbin/ping', '-c', '1', '-W', str(timeout_ms), '-b', iface, gateway],
            capture_output=True,
            text=True,
            timeout=sub_timeout,
        )
    except Exception:
        return False
    return proc.returncode == 0


def _candidate_libusb_paths() -> List[str]:
    paths: List[str] = []
    env_path = os.environ.get('F50_LIBUSB_PATH')
    if env_path:
        paths.append(env_path)
    paths.extend([
        '/opt/homebrew/lib/libusb-1.0.dylib',
        '/usr/local/lib/libusb-1.0.dylib',
    ])
    found = ctypes.util.find_library('usb-1.0')
    if found and found not in paths:
        paths.append(found)
    paths.append('libusb-1.0.dylib')
    return paths


def _load_libusb() -> ctypes.CDLL:
    errors: List[str] = []
    for path in _candidate_libusb_paths():
        try:
            lib = ctypes.CDLL(path)
            lib.libusb_init.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
            lib.libusb_init.restype = ctypes.c_int
            lib.libusb_open_device_with_vid_pid.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint16,
                ctypes.c_uint16,
            ]
            lib.libusb_open_device_with_vid_pid.restype = ctypes.c_void_p
            lib.libusb_reset_device.argtypes = [ctypes.c_void_p]
            lib.libusb_reset_device.restype = ctypes.c_int
            lib.libusb_strerror.argtypes = [ctypes.c_int]
            lib.libusb_strerror.restype = ctypes.c_char_p
            lib.libusb_close.argtypes = [ctypes.c_void_p]
            lib.libusb_close.restype = None
            lib.libusb_exit.argtypes = [ctypes.c_void_p]
            lib.libusb_exit.restype = None
            return lib
        except OSError as exc:
            errors.append('%s: %s' % (path, exc))
    raise RuntimeError('无法加载 libusb-1.0: ' + '; '.join(errors))


def reset_usb_device(vid: int = VID_ZTE, pid: int = PID_NCM) -> ResetResult:
    '''通过 libusb_reset_device 复位指定 VID:PID 设备。'''
    try:
        lib = _load_libusb()
    except RuntimeError as exc:
        return ResetResult(ok=False, code=None, detail=str(exc))

    ctx = ctypes.c_void_p()
    rc = int(lib.libusb_init(ctypes.byref(ctx)))
    if rc != LIBUSB_SUCCESS:
        detail = _libusb_strerror(lib, rc)
        return ResetResult(ok=False, code=rc, detail='libusb_init failed: %s' % detail)

    handle = None
    try:
        handle = lib.libusb_open_device_with_vid_pid(ctx, vid, pid)
        if not handle:
            return ResetResult(
                ok=False,
                code=None,
                detail='libusb_open_device_with_vid_pid(%04x:%04x) returned NULL' % (vid, pid),
            )
        rc = int(lib.libusb_reset_device(handle))
        detail = _libusb_strerror(lib, rc)
        if rc == LIBUSB_SUCCESS:
            return ResetResult(ok=True, code=rc, detail=detail, re_enumerated=False)
        if rc == LIBUSB_ERROR_NOT_FOUND:
            return ResetResult(
                ok=True,
                code=rc,
                detail='%s (device re-enumerated)' % detail,
                re_enumerated=True,
            )
        return ResetResult(ok=False, code=rc, detail='libusb_reset_device failed: %s' % detail)
    finally:
        if handle:
            lib.libusb_close(handle)
        lib.libusb_exit(ctx)


def _libusb_strerror(lib: ctypes.CDLL, rc: int) -> str:
    raw = lib.libusb_strerror(rc)
    if not raw:
        return 'code=%d' % rc
    return raw.decode('utf-8', errors='replace')


def default_state() -> Dict[str, Any]:
    return {
        'consecutive_failures': 0,
        'last_iface': None,
        'last_ipkts': None,
        'last_oerrs': None,
        'last_failure_ts': None,
        'last_reset_ts': None,
        'reset_timestamps': [],
        'total_resets': 0,
    }


def _normalize_state(raw: Any) -> Dict[str, Any]:
    state = default_state()
    if not isinstance(raw, dict):
        return state
    if isinstance(raw.get('consecutive_failures'), int) and not isinstance(raw.get('consecutive_failures'), bool):
        state['consecutive_failures'] = max(0, raw['consecutive_failures'])
    if isinstance(raw.get('last_iface'), str) or raw.get('last_iface') is None:
        state['last_iface'] = raw.get('last_iface')
    for key in ('last_ipkts', 'last_oerrs', 'total_resets'):
        val = raw.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            state[key] = val
    for key in ('last_failure_ts', 'last_reset_ts'):
        val = raw.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            state[key] = float(val)
    ts_list = raw.get('reset_timestamps')
    if isinstance(ts_list, list):
        state['reset_timestamps'] = [
            float(item)
            for item in ts_list
            if isinstance(item, (int, float)) and not isinstance(item, bool)
        ]
    return state


def ensure_state_dir(state_dir: Path) -> None:
    if state_dir.is_symlink():
        raise RuntimeError('state_dir 不能是 symlink: %s' % state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)


def load_state(state_path: Path) -> Dict[str, Any]:
    if state_path.is_symlink():
        raise RuntimeError('state 文件不能是 symlink: %s' % state_path)
    if not state_path.exists():
        return default_state()
    try:
        data = json.loads(state_path.read_text(encoding='utf-8'))
    except Exception:
        return default_state()
    return _normalize_state(data)


def save_state(state_path: Path, state: Dict[str, Any]) -> None:
    if state_path.is_symlink():
        raise RuntimeError('state 文件不能是 symlink: %s' % state_path)
    ensure_state_dir(state_path.parent)
    payload = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + '\n'
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode='w',
            encoding='utf-8',
            dir=str(state_path.parent),
            prefix='.state-',
            suffix='.tmp',
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            os.chmod(tmp_path, 0o600)
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, state_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _ts_prefix(now_ts: float) -> str:
    return time.strftime('%Y-%m-%dT%H:%M:%S%z', time.localtime(now_ts))


def _log(msg: str, now_ts: float, stream: Any = None) -> None:
    target = sys.stdout if stream is None else stream
    print('%s %s' % (_ts_prefix(now_ts), msg), file=target, flush=True)


def _clear_streak(state: Dict[str, Any]) -> bool:
    changed = (
        state['consecutive_failures'] != 0
        or state['last_iface'] is not None
        or state['last_ipkts'] is not None
        or state['last_oerrs'] is not None
        or state['last_failure_ts'] is not None
    )
    state['consecutive_failures'] = 0
    state['last_iface'] = None
    state['last_ipkts'] = None
    state['last_oerrs'] = None
    state['last_failure_ts'] = None
    return changed


def _prune_reset_timestamps(timestamps: Sequence[float], now_ts: float) -> List[float]:
    return [ts for ts in timestamps if 0.0 <= (now_ts - ts) < 3600.0]


def verify_recovery(deps: Deps, max_wait: float = DEFAULT_RECOVERY_WAIT) -> Dict[str, Any]:
    '''USB reset 后短暂轮询 NIC 与网关可达性，仅用于日志记录。'''
    deadline = deps.now() + max_wait
    last_iface: Optional[str] = None
    last_gw: Optional[str] = None
    while True:
        deps.sleep(1.0)
        nic = deps.find_nic()
        if nic is not None and nic.ip and nic.gateway:
            last_iface = nic.name
            last_gw = nic.gateway
            if deps.probe_gateway(nic.name, nic.gateway):
                return {'recovered': True, 'iface': nic.name, 'gateway': nic.gateway}
        if deps.now() >= deadline:
            return {'recovered': False, 'iface': last_iface, 'gateway': last_gw}


def run_once(
    state_path: Path,
    deps: Deps,
    threshold: int = DEFAULT_THRESHOLD,
    cooldown: float = DEFAULT_COOLDOWN,
    max_resets_per_hour: int = DEFAULT_MAX_RESETS_PER_HOUR,
    streak_window: float = DEFAULT_STREAK_WINDOW,
    recovery_wait: float = DEFAULT_RECOVERY_WAIT,
    dry_run: bool = False,
    verbose: bool = False,
) -> Dict[str, Any]:
    '''执行一次巡检；健康或未连接时默认静默且不写盘。'''
    now_ts = deps.now()
    state = load_state(state_path)
    usb_state = deps.get_usb_state()
    if usb_state is None:
        _log('warn: ioreg_failed; skip tick', now_ts, stream=sys.stderr)
        return {'action': 'skip_ioreg_error', 'usb_state': None}

    if usb_state != 'GADGET_NCM':
        if _clear_streak(state) and not dry_run:
            save_state(state_path, state)
        if verbose:
            _log('skip: usb_state=%s' % usb_state, now_ts)
        return {'action': 'skip_usb_state', 'usb_state': usb_state}

    nic = deps.find_nic()
    if nic is None or not nic.ip or not nic.gateway:
        if _clear_streak(state) and not dry_run:
            save_state(state_path, state)
        if verbose:
            _log('skip: nic_unconfigured', now_ts)
        return {'action': 'skip_no_nic', 'usb_state': usb_state}

    counters_before = deps.read_counters(nic.name)
    reachable = deps.probe_gateway(nic.name, nic.gateway)
    if reachable:
        prev_failures = state['consecutive_failures']
        if _clear_streak(state):
            if not dry_run:
                save_state(state_path, state)
            if prev_failures > 0:
                _log(
                    'recovered: iface=%s gateway=%s prev_failures=%d'
                    % (nic.name, nic.gateway, prev_failures),
                    now_ts,
                )
        elif verbose:
            _log('healthy: iface=%s gateway=%s' % (nic.name, nic.gateway), now_ts)
        return {'action': 'healthy', 'usb_state': usb_state, 'iface': nic.name, 'gateway': nic.gateway}

    counters_after = deps.read_counters(nic.name)
    if counters_before is None or counters_after is None:
        _log(
            'warn: probe_failed_counters_unavailable iface=%s gateway=%s' % (nic.name, nic.gateway),
            now_ts,
            stream=sys.stderr,
        )
        return {
            'action': 'counters_unavailable',
            'usb_state': usb_state,
            'iface': nic.name,
            'gateway': nic.gateway,
        }

    ipkts = counters_after.ipkts
    oerrs = counters_after.oerrs
    rx_frozen_during_probe = counters_after.ipkts == counters_before.ipkts

    prev_failures = state['consecutive_failures']
    prev_iface = state['last_iface']
    prev_ipkts = state['last_ipkts']
    prev_oerrs = state['last_oerrs']
    prev_ts = state['last_failure_ts']

    within_window = prev_ts is not None and 0.0 <= (now_ts - prev_ts) <= streak_window

    if not rx_frozen_during_probe:
        streak = 0
        reason = 'rx_active' if counters_after.ipkts > counters_before.ipkts else 'counter_reset'
    elif prev_failures > 0 and prev_iface == nic.name and prev_ipkts is not None and within_window:
        if ipkts == prev_ipkts:
            streak = prev_failures + 1
            reason = 'rx_frozen'
        elif ipkts > prev_ipkts:
            streak = 1
            reason = 'rx_active'
        else:
            streak = 1
            reason = 'counter_reset'
    else:
        streak = 1
        reason = 'first_failure'

    oerrs_delta = (oerrs - prev_oerrs) if (prev_oerrs is not None and prev_iface == nic.name) else (
        counters_after.oerrs - counters_before.oerrs
    )

    if streak == 0:
        _clear_streak(state)
    else:
        state['consecutive_failures'] = streak
        state['last_iface'] = nic.name
        state['last_ipkts'] = ipkts
        state['last_oerrs'] = oerrs
        state['last_failure_ts'] = now_ts

    if streak < threshold:
        if not dry_run:
            save_state(state_path, state)
        _log(
            'probe_failed: reason=%s streak=%d/%d iface=%s gateway=%s ipkts=%d oerrs=%d oerrs_delta=%d'
            % (reason, streak, threshold, nic.name, nic.gateway, ipkts, oerrs, oerrs_delta),
            now_ts,
        )
        return {
            'action': 'pending',
            'reason': reason,
            'streak': streak,
            'iface': nic.name,
            'gateway': nic.gateway,
            'ipkts': ipkts,
            'oerrs': oerrs,
        }

    recent_resets = _prune_reset_timestamps(state['reset_timestamps'], now_ts)
    state['reset_timestamps'] = recent_resets

    last_reset_ts = state['last_reset_ts']
    if last_reset_ts is not None and 0.0 <= (now_ts - last_reset_ts) < cooldown:
        remaining = int(round(cooldown - (now_ts - last_reset_ts)))
        if not dry_run:
            save_state(state_path, state)
        _log(
            'cooldown_skip: iface=%s streak=%d remaining=%ds' % (nic.name, streak, remaining),
            now_ts,
        )
        return {'action': 'cooldown', 'remaining': remaining, 'iface': nic.name}

    if len(recent_resets) >= max_resets_per_hour:
        if not dry_run:
            save_state(state_path, state)
        _log(
            'rate_limited: iface=%s resets_last_hour=%d limit=%d'
            % (nic.name, len(recent_resets), max_resets_per_hour),
            now_ts,
        )
        return {
            'action': 'rate_limited',
            'resets_last_hour': len(recent_resets),
            'limit': max_resets_per_hour,
        }

    if dry_run:
        _log(
            'dry_run_would_reset: iface=%s gateway=%s streak=%d ipkts=%d oerrs=%d'
            % (nic.name, nic.gateway, streak, ipkts, oerrs),
            now_ts,
        )
        return {'action': 'dry_run_would_reset', 'iface': nic.name, 'gateway': nic.gateway, 'streak': streak}

    # Reset 前二次确认仍是 GADGET_NCM，避免误碰刚切入 1782:4d00 下载模式的设备
    confirm_usb = deps.get_usb_state()
    if confirm_usb != 'GADGET_NCM':
        _clear_streak(state)
        save_state(state_path, state)
        _log('abort_usb_state_changed: usb_state=%s' % confirm_usb, now_ts)
        return {'action': 'abort_usb_state_changed', 'usb_state': confirm_usb}

    _log(
        'stall_detected: resetting 19d2:1354 iface=%s gateway=%s streak=%d ipkts=%d oerrs=%d oerrs_delta=%d'
        % (nic.name, nic.gateway, streak, ipkts, oerrs, oerrs_delta),
        now_ts,
    )
    reset_res = deps.reset_usb(VID_ZTE, PID_NCM)
    state['last_reset_ts'] = now_ts
    state['reset_timestamps'] = _prune_reset_timestamps(recent_resets + [now_ts], now_ts)
    state['total_resets'] = int(state.get('total_resets', 0)) + 1
    _clear_streak(state)
    save_state(state_path, state)

    if not reset_res.ok:
        _log(
            'usb_reset_failed: code=%s detail=%s' % (reset_res.code, reset_res.detail),
            now_ts,
            stream=sys.stderr,
        )
        return {
            'action': 'reset_failed',
            'code': reset_res.code,
            'detail': reset_res.detail,
        }

    recovery = verify_recovery(deps, max_wait=recovery_wait)
    _log(
        'usb_reset_done: code=%s re_enumerated=%s recovered=%s iface=%s gateway=%s'
        % (
            reset_res.code,
            str(reset_res.re_enumerated).lower(),
            str(recovery['recovered']).lower(),
            recovery.get('iface'),
            recovery.get('gateway'),
        ),
        now_ts,
    )
    return {
        'action': 'reset_ok',
        'code': reset_res.code,
        're_enumerated': reset_res.re_enumerated,
        'recovered': recovery['recovered'],
        'iface': recovery.get('iface'),
        'gateway': recovery.get('gateway'),
    }


def run_reset_now(
    state_path: Path,
    deps: Deps,
    recovery_wait: float = DEFAULT_RECOVERY_WAIT,
    dry_run: bool = False,
) -> Dict[str, Any]:
    '''人工触发单次 USB reset（仅允许在 GADGET_NCM 状态下执行）。'''
    now_ts = deps.now()
    usb_state = deps.get_usb_state()
    if usb_state != 'GADGET_NCM':
        _log('refuse_reset_now: usb_state=%s (expected GADGET_NCM)' % usb_state, now_ts, stream=sys.stderr)
        return {'action': 'refuse_usb_state', 'usb_state': usb_state}

    if dry_run:
        _log('dry_run_reset_now: would reset 19d2:1354', now_ts)
        return {'action': 'dry_run_reset_now', 'usb_state': usb_state}

    state = load_state(state_path)
    reset_res = deps.reset_usb(VID_ZTE, PID_NCM)
    state['last_reset_ts'] = now_ts
    state['reset_timestamps'] = _prune_reset_timestamps(list(state['reset_timestamps']) + [now_ts], now_ts)
    state['total_resets'] = int(state.get('total_resets', 0)) + 1
    _clear_streak(state)
    save_state(state_path, state)

    if not reset_res.ok:
        _log('usb_reset_failed: code=%s detail=%s' % (reset_res.code, reset_res.detail), now_ts, stream=sys.stderr)
        return {'action': 'reset_failed', 'code': reset_res.code, 'detail': reset_res.detail}

    recovery = verify_recovery(deps, max_wait=recovery_wait)
    _log(
        'usb_reset_done: manual=true code=%s re_enumerated=%s recovered=%s iface=%s gateway=%s'
        % (
            reset_res.code,
            str(reset_res.re_enumerated).lower(),
            str(recovery['recovered']).lower(),
            recovery.get('iface'),
            recovery.get('gateway'),
        ),
        now_ts,
    )
    return {
        'action': 'reset_ok',
        'manual': True,
        'code': reset_res.code,
        're_enumerated': reset_res.re_enumerated,
        'recovered': recovery['recovered'],
        'iface': recovery.get('iface'),
        'gateway': recovery.get('gateway'),
    }


def collect_status(state_path: Path, deps: Deps) -> Dict[str, Any]:
    '''只读采集当前 USB 状态、网卡、计数器、网关可达性与已保存状态。'''
    now_ts = deps.now()
    usb_state = deps.get_usb_state()
    nic = deps.find_nic() if usb_state == 'GADGET_NCM' else None
    counters: Optional[IfaceCounters] = None
    reachable: Optional[bool] = None
    if nic is not None and nic.ip and nic.gateway:
        counters = deps.read_counters(nic.name)
        reachable = deps.probe_gateway(nic.name, nic.gateway)
    saved = load_state(state_path)
    recent_resets = _prune_reset_timestamps(saved['reset_timestamps'], now_ts)
    return {
        'usb_state': usb_state,
        'nic': (
            {
                'name': nic.name,
                'hardware_port': nic.hardware_port,
                'ip': nic.ip,
                'gateway': nic.gateway,
            }
            if nic is not None
            else None
        ),
        'counters': (
            {'ipkts': counters.ipkts, 'oerrs': counters.oerrs}
            if counters is not None
            else None
        ),
        'gateway_reachable': reachable,
        'state_path': str(state_path),
        'state': {
            'consecutive_failures': saved['consecutive_failures'],
            'last_iface': saved['last_iface'],
            'last_ipkts': saved['last_ipkts'],
            'last_oerrs': saved['last_oerrs'],
            'last_failure_ts': saved['last_failure_ts'],
            'last_reset_ts': saved['last_reset_ts'],
            'resets_last_hour': len(recent_resets),
            'total_resets': saved['total_resets'],
        },
    }


def acquire_lock(lock_path: Path) -> Optional[Any]:
    '''获取非阻塞排他文件锁；若已有实例运行返回 None。'''
    if lock_path.is_symlink():
        raise RuntimeError('lock 文件不能是 symlink: %s' % lock_path)
    ensure_state_dir(lock_path.parent)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    fh = os.fdopen(fd, 'a+')
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    except Exception:
        fh.close()
        raise
    return fh


def default_deps() -> Deps:
    return Deps(
        get_usb_state=get_usb_state,
        find_nic=find_nic,
        read_counters=read_iface_counters,
        probe_gateway=probe_gateway,
        reset_usb=reset_usb_device,
        now=time.time,
        sleep=time.sleep,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='f50-usb-watchdog',
        description='macOS 侧中兴 F50 Pro USB CDC-NCM 假死自动恢复看门狗',
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--once', action='store_true', help='执行单次巡检（默认）')
    mode.add_argument('--status', action='store_true', help='只读输出当前状态 JSON')
    mode.add_argument('--reset-now', action='store_true', help='人工立即复位 19d2:1354（仅限 GADGET_NCM）')
    parser.add_argument('--dry-run', action='store_true', help='只打印判定，不触发 USB reset、不写状态')
    parser.add_argument('--verbose', action='store_true', help='健康/跳过时也打印日志')
    parser.add_argument('--state-dir', type=Path, default=DEFAULT_STATE_DIR, help='状态与锁目录')
    parser.add_argument('--threshold', type=int, default=DEFAULT_THRESHOLD, help='连续冻结失败次数阈值')
    parser.add_argument('--cooldown', type=float, default=DEFAULT_COOLDOWN, help='两次复位最小冷却秒数')
    parser.add_argument(
        '--max-resets-per-hour',
        type=int,
        default=DEFAULT_MAX_RESETS_PER_HOUR,
        help='滑动 1 小时最大复位次数',
    )
    parser.add_argument(
        '--streak-window',
        type=float,
        default=DEFAULT_STREAK_WINDOW,
        help='连续失败计数的最大时间间隔（秒，防止跨休眠误叠加）',
    )
    parser.add_argument(
        '--recovery-wait',
        type=float,
        default=DEFAULT_RECOVERY_WAIT,
        help='复位后验证恢复的最大等待秒数',
    )
    return parser


def main(argv: Optional[Sequence[str]] = None, deps: Optional[Deps] = None) -> int:
    ensure_system_path()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.threshold < 1:
        parser.error('--threshold 必须 >= 1')
    if args.cooldown < 0:
        parser.error('--cooldown 必须 >= 0')
    if args.max_resets_per_hour < 1:
        parser.error('--max-resets-per-hour 必须 >= 1')
    if args.streak_window < 1:
        parser.error('--streak-window 必须 >= 1')
    if args.recovery_wait < 0:
        parser.error('--recovery-wait 必须 >= 0')

    active_deps = default_deps() if deps is None else deps
    state_dir = args.state_dir.expanduser()
    state_path = state_dir / 'state.json'
    lock_path = state_dir / 'watchdog.lock'

    if args.status:
        status = collect_status(state_path, active_deps)
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 0

    lock_fh = acquire_lock(lock_path)
    if lock_fh is None:
        if args.verbose:
            _log('skip: lock_busy', active_deps.now())
        return 0

    try:
        if args.reset_now:
            result = run_reset_now(
                state_path=state_path,
                deps=active_deps,
                recovery_wait=args.recovery_wait,
                dry_run=args.dry_run,
            )
            if result['action'] in ('reset_failed', 'refuse_usb_state'):
                return 1
            return 0

        result = run_once(
            state_path=state_path,
            deps=active_deps,
            threshold=args.threshold,
            cooldown=args.cooldown,
            max_resets_per_hour=args.max_resets_per_hour,
            streak_window=args.streak_window,
            recovery_wait=args.recovery_wait,
            dry_run=args.dry_run,
            verbose=args.verbose,
        )
        return 1 if result['action'] == 'reset_failed' else 0
    finally:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        finally:
            lock_fh.close()


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as exc:
        print('f50-usb-watchdog fatal: %s' % exc, file=sys.stderr)
        sys.exit(2)
