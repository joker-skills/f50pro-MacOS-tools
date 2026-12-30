import ctypes
import importlib.machinery
import importlib.util
import io
import json
import os
import plistlib
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Dict, List, Optional
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / 'bin' / 'f50-usb-watchdog.py'
PLIST_PATH = REPO_ROOT / 'bin' / 'com.joker.f50-usb-watchdog.plist'

sys.path.insert(0, str(REPO_ROOT))
from f50pro.net import Nic  # noqa: E402


def _load_watchdog_module():
    loader = importlib.machinery.SourceFileLoader('f50_usb_watchdog', str(SCRIPT_PATH))
    spec = importlib.util.spec_from_loader('f50_usb_watchdog', loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules['f50_usb_watchdog'] = mod
    loader.exec_module(mod)
    return mod


wd = _load_watchdog_module()

SAMPLE_NETSTAT = '\n'.join([
    'Name       Mtu   Network       Address            Ipkts Ierrs     Ibytes    Opkts Oerrs     Obytes  Coll',
    'en13       1500  <Link#34>   88:9e:96:15:8d:d0      438     0     115626      573     7     117221     0',
    'en13       1500  fe80::1087: fe80:22::1087:2f8      438     -     115626      573     -     117221     -',
    'en13       1500  192.168.0     192.168.0.46         438     -     115626      573     -     117221     -',
])

SAMPLE_NETSTAT_NO_ADDR = '\n'.join([
    'Name       Mtu   Network       Ipkts Ierrs     Ibytes    Opkts Oerrs     Obytes  Coll',
    'en13       1500  <Link#34>       999     0     115626      573    12     117221     0',
])

SAMPLE_IOREG_NCM = '''\
+-o F50 Pro@01100000  <class IOUSBHostDevice, id 0x100001, registered>
    "idVendor" = 0x19d2
    "idProduct" = 0x1354
'''

SAMPLE_IOREG_DOWNLOAD = '''\
+-o SPRD U2S Diag@01100000  <class IOUSBHostDevice, id 0x100002, registered>
    "idVendor" = 0x1782
    "idProduct" = 0x4d00
'''


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.t = start

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


class WatchdogParsingTest(unittest.TestCase):
    def test_parse_netstat_link_row(self):
        counters = wd.parse_netstat_counters(SAMPLE_NETSTAT, 'en13')
        self.assertEqual(counters, wd.IfaceCounters(ipkts=438, oerrs=7))

    def test_parse_netstat_without_mac_column(self):
        counters = wd.parse_netstat_counters(SAMPLE_NETSTAT_NO_ADDR, 'en13')
        self.assertEqual(counters, wd.IfaceCounters(ipkts=999, oerrs=12))

    def test_parse_netstat_ignores_wrong_iface_and_malformed(self):
        self.assertIsNone(wd.parse_netstat_counters(SAMPLE_NETSTAT, 'en0'))
        bad = 'en13 1500 <Link#34> 88:9e:96:15:8d:d0 - 0 0 0 - 0 0\n'
        self.assertIsNone(wd.parse_netstat_counters(bad, 'en13'))

    def test_classify_usb_ioreg(self):
        self.assertEqual(wd.classify_usb_ioreg(SAMPLE_IOREG_NCM), 'GADGET_NCM')
        self.assertEqual(wd.classify_usb_ioreg(SAMPLE_IOREG_DOWNLOAD), 'DOWNLOAD')
        self.assertEqual(wd.classify_usb_ioreg(''), 'ABSENT')


class WatchdogLogicTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmpdir.name) / 'state'
        self.state_path = self.state_dir / 'state.json'
        self.clock = FakeClock(10000.0)
        self.usb_state: Optional[str] = 'GADGET_NCM'
        self.nic: Optional[Nic] = Nic(name='en13', hardware_port='F50 Pro', ip='192.168.0.46', gateway='192.168.0.1')
        self.counters_seq: List[Optional[wd.IfaceCounters]] = [wd.IfaceCounters(ipkts=100, oerrs=0)]
        self.probe_seq: List[bool] = [True]
        self.reset_calls: List[tuple] = []
        self.reset_result = wd.ResetResult(ok=True, code=0, detail='Success')

    def tearDown(self):
        self.tmpdir.cleanup()

    def _deps(self) -> wd.Deps:
        def next_counter(_iface: str) -> Optional[wd.IfaceCounters]:
            if len(self.counters_seq) > 1:
                return self.counters_seq.pop(0)
            return self.counters_seq[0]

        def next_probe(_iface: str, _gw: str) -> bool:
            if len(self.probe_seq) > 1:
                return self.probe_seq.pop(0)
            return self.probe_seq[0]

        def do_reset(vid: int, pid: int) -> wd.ResetResult:
            self.reset_calls.append((vid, pid, self.clock.now()))
            return self.reset_result

        return wd.Deps(
            get_usb_state=lambda: self.usb_state,
            find_nic=lambda: self.nic,
            read_counters=next_counter,
            probe_gateway=next_probe,
            reset_usb=do_reset,
            now=self.clock.now,
            sleep=self.clock.sleep,
        )

    def test_healthy_tick_is_silent_and_does_not_write_state(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            res = wd.run_once(self.state_path, self._deps())
        self.assertEqual(res['action'], 'healthy')
        self.assertEqual(buf.getvalue(), '')
        self.assertFalse(self.state_path.exists())
        self.assertEqual(self.reset_calls, [])

    def test_download_and_absent_modes_never_reset(self):
        for mode in ('ABSENT', 'DOWNLOAD', 'GADGET_RNDIS', 'OTHER'):
            self.usb_state = mode
            self.probe_seq = [False]
            res = wd.run_once(self.state_path, self._deps())
            self.assertEqual(res['action'], 'skip_usb_state')
            self.assertEqual(self.reset_calls, [])

    def test_two_consecutive_frozen_failures_trigger_reset_and_verify(self):
        deps = self._deps()
        self.counters_seq = [
            wd.IfaceCounters(ipkts=1393229, oerrs=10),
            wd.IfaceCounters(ipkts=1393229, oerrs=11),
            wd.IfaceCounters(ipkts=1393229, oerrs=15),
            wd.IfaceCounters(ipkts=1393229, oerrs=16),
        ]
        # Tick 1 fail, tick 2 fail, post-reset recovery probe succeeds
        self.probe_seq = [False, False, True]

        buf = io.StringIO()
        with redirect_stdout(buf):
            r1 = wd.run_once(self.state_path, deps)
            self.clock.t += 20.0
            r2 = wd.run_once(self.state_path, deps)

        self.assertEqual(r1['action'], 'pending')
        self.assertEqual(r1['streak'], 1)
        self.assertEqual(r2['action'], 'reset_ok')
        self.assertTrue(r2['recovered'])
        self.assertEqual(len(self.reset_calls), 1)
        self.assertEqual(self.reset_calls[0][:2], (0x19D2, 0x1354))

        saved = wd.load_state(self.state_path)
        self.assertEqual(saved['consecutive_failures'], 0)
        self.assertEqual(saved['total_resets'], 1)
        self.assertEqual(len(saved['reset_timestamps']), 1)

    def test_advancing_ipkts_does_not_trigger_reset(self):
        deps = self._deps()
        self.counters_seq = [
            wd.IfaceCounters(ipkts=100, oerrs=0),
            wd.IfaceCounters(ipkts=100, oerrs=1),
            wd.IfaceCounters(ipkts=105, oerrs=1),
            wd.IfaceCounters(ipkts=105, oerrs=2),
        ]
        self.probe_seq = [False, False]
        with redirect_stdout(io.StringIO()):
            r1 = wd.run_once(self.state_path, deps)
            self.clock.t += 20.0
            r2 = wd.run_once(self.state_path, deps)

        self.assertEqual(r1['action'], 'pending')
        self.assertEqual(r2['action'], 'pending')
        self.assertEqual(r2['reason'], 'rx_active')
        self.assertEqual(r2['streak'], 1)
        self.assertEqual(self.reset_calls, [])

    def test_rx_progress_during_probe_resets_streak_to_zero(self):
        deps = self._deps()
        self.counters_seq = [
            wd.IfaceCounters(ipkts=100, oerrs=0),
            wd.IfaceCounters(ipkts=100, oerrs=1),
            wd.IfaceCounters(ipkts=100, oerrs=1),
            wd.IfaceCounters(ipkts=105, oerrs=2),
            wd.IfaceCounters(ipkts=105, oerrs=2),
            wd.IfaceCounters(ipkts=105, oerrs=3),
        ]
        self.probe_seq = [False, False, False]

        with redirect_stdout(io.StringIO()):
            r1 = wd.run_once(self.state_path, deps)
            self.clock.t += 20.0
            r2 = wd.run_once(self.state_path, deps)
            self.clock.t += 20.0
            r3 = wd.run_once(self.state_path, deps)

        self.assertEqual(r1['action'], 'pending')
        self.assertEqual(r1['streak'], 1)
        self.assertEqual(r2['action'], 'pending')
        self.assertEqual(r2['reason'], 'rx_active')
        self.assertEqual(r2['streak'], 0)
        self.assertEqual(r3['action'], 'pending')
        self.assertEqual(r3['reason'], 'first_failure')
        self.assertEqual(r3['streak'], 1)
        self.assertEqual(self.reset_calls, [])

    def test_threshold_one_with_prior_streak_does_not_reset_when_rx_advances_during_probe(self):
        deps = self._deps()
        self.counters_seq = [
            wd.IfaceCounters(ipkts=100, oerrs=1),
            wd.IfaceCounters(ipkts=103, oerrs=2),
        ]
        self.probe_seq = [False]

        state = wd.default_state()
        state['consecutive_failures'] = 1
        state['last_iface'] = 'en13'
        state['last_ipkts'] = 100
        state['last_oerrs'] = 1
        state['last_failure_ts'] = self.clock.now() - 20.0
        wd.save_state(self.state_path, state)

        with redirect_stdout(io.StringIO()):
            res = wd.run_once(self.state_path, deps, threshold=1)

        self.assertEqual(res['action'], 'pending')
        self.assertEqual(res['reason'], 'rx_active')
        self.assertEqual(res['streak'], 0)
        self.assertEqual(self.reset_calls, [])
        saved = wd.load_state(self.state_path)
        self.assertEqual(saved['consecutive_failures'], 0)
        self.assertIsNone(saved['last_iface'])
        self.assertIsNone(saved['last_ipkts'])
        self.assertIsNone(saved['last_failure_ts'])

    def test_stale_failure_across_sleep_does_not_trigger_reset(self):
        deps = self._deps()
        self.counters_seq = [wd.IfaceCounters(ipkts=500, oerrs=1)]
        self.probe_seq = [False]
        with redirect_stdout(io.StringIO()):
            r1 = wd.run_once(self.state_path, deps, streak_window=120.0)
            self.clock.t += 300.0
            r2 = wd.run_once(self.state_path, deps, streak_window=120.0)

        self.assertEqual(r1['action'], 'pending')
        self.assertEqual(r2['action'], 'pending')
        self.assertEqual(r2['streak'], 1)
        self.assertEqual(self.reset_calls, [])

    def test_cooldown_and_hourly_rate_limit(self):
        deps = self._deps()
        self.counters_seq = [wd.IfaceCounters(ipkts=500, oerrs=1)]
        self.probe_seq = [False, False, False, False]

        # Seed a recent reset 30s ago -> cooldown should skip
        state = wd.default_state()
        state['consecutive_failures'] = 1
        state['last_iface'] = 'en13'
        state['last_ipkts'] = 500
        state['last_oerrs'] = 1
        state['last_failure_ts'] = self.clock.now() - 20.0
        state['last_reset_ts'] = self.clock.now() - 30.0
        state['reset_timestamps'] = [self.clock.now() - 30.0]
        wd.save_state(self.state_path, state)

        with redirect_stdout(io.StringIO()):
            r_cool = wd.run_once(self.state_path, deps, cooldown=120.0, max_resets_per_hour=2)
        self.assertEqual(r_cool['action'], 'cooldown')
        self.assertEqual(self.reset_calls, [])

        # Past cooldown, but 2 resets already in past hour -> rate_limited
        self.clock.t += 100.0
        state = wd.load_state(self.state_path)
        state['last_failure_ts'] = self.clock.now() - 20.0
        state['reset_timestamps'] = [self.clock.now() - 500.0, self.clock.now() - 200.0]
        wd.save_state(self.state_path, state)

        with redirect_stdout(io.StringIO()):
            r_limit = wd.run_once(self.state_path, deps, cooldown=120.0, max_resets_per_hour=2)
        self.assertEqual(r_limit['action'], 'rate_limited')
        self.assertEqual(self.reset_calls, [])

    def test_usb_state_change_before_reset_aborts(self):
        states = ['GADGET_NCM', 'DOWNLOAD']

        def shifting_usb() -> str:
            return states.pop(0) if len(states) > 1 else states[0]

        deps = self._deps()
        deps.get_usb_state = shifting_usb
        self.counters_seq = [wd.IfaceCounters(ipkts=700, oerrs=2)]
        self.probe_seq = [False]

        state = wd.default_state()
        state['consecutive_failures'] = 1
        state['last_iface'] = 'en13'
        state['last_ipkts'] = 700
        state['last_oerrs'] = 2
        state['last_failure_ts'] = self.clock.now() - 20.0
        wd.save_state(self.state_path, state)

        with redirect_stdout(io.StringIO()):
            res = wd.run_once(self.state_path, deps)
        self.assertEqual(res['action'], 'abort_usb_state_changed')
        self.assertEqual(res['usb_state'], 'DOWNLOAD')
        self.assertEqual(self.reset_calls, [])

    def test_dry_run_does_not_reset_or_mutate_state(self):
        deps = self._deps()
        self.counters_seq = [wd.IfaceCounters(ipkts=700, oerrs=2)]
        self.probe_seq = [False]

        state = wd.default_state()
        state['consecutive_failures'] = 1
        state['last_iface'] = 'en13'
        state['last_ipkts'] = 700
        state['last_oerrs'] = 2
        state['last_failure_ts'] = self.clock.now() - 20.0
        wd.save_state(self.state_path, state)
        before_raw = self.state_path.read_text(encoding='utf-8')

        with redirect_stdout(io.StringIO()):
            res = wd.run_once(self.state_path, deps, dry_run=True)
        self.assertEqual(res['action'], 'dry_run_would_reset')
        self.assertEqual(self.reset_calls, [])
        self.assertEqual(self.state_path.read_text(encoding='utf-8'), before_raw)

    def test_corrupt_state_file_recovers_safely(self):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text('{not-valid-json', encoding='utf-8')
        loaded = wd.load_state(self.state_path)
        self.assertEqual(loaded, wd.default_state())

    def test_cli_status_reset_now_and_lock_contention(self):
        deps = self._deps()
        self.counters_seq = [wd.IfaceCounters(ipkts=42, oerrs=0)]
        self.probe_seq = [True]

        out = io.StringIO()
        with redirect_stdout(out):
            rc = wd.main(['--status', '--state-dir', str(self.state_dir)], deps=deps)
        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload['usb_state'], 'GADGET_NCM')
        self.assertTrue(payload['gateway_reachable'])
        self.assertEqual(payload['counters'], {'ipkts': 42, 'oerrs': 0})

        # Lock held -> main exits 0 without touching probe/reset
        lock_fh = wd.acquire_lock(self.state_dir / 'watchdog.lock')
        self.assertIsNotNone(lock_fh)
        try:
            rc_busy = wd.main(['--once', '--state-dir', str(self.state_dir)], deps=deps)
            self.assertEqual(rc_busy, 0)
        finally:
            lock_fh.close()

        # --reset-now refused in DOWNLOAD mode
        self.usb_state = 'DOWNLOAD'
        err = io.StringIO()
        with redirect_stderr(err):
            rc_refuse = wd.main(['--reset-now', '--state-dir', str(self.state_dir)], deps=deps)
        self.assertEqual(rc_refuse, 1)
        self.assertEqual(self.reset_calls, [])

        # --reset-now succeeds in GADGET_NCM
        self.usb_state = 'GADGET_NCM'
        with redirect_stdout(io.StringIO()):
            rc_ok = wd.main(['--reset-now', '--state-dir', str(self.state_dir)], deps=deps)
        self.assertEqual(rc_ok, 0)
        self.assertEqual(len(self.reset_calls), 1)


class FakeLibUsb:
    def __init__(self, init_rc: int = 0, handle: int = 0x1234, reset_rc: int = 0):
        self.init_rc = init_rc
        self.handle = handle
        self.reset_rc = reset_rc
        self.ctx_value = 0x5678
        self.open_args: List[tuple] = []
        self.reset_handles: List[int] = []
        self.closed_handles: List[int] = []
        self.exited_ctxs: List[int] = []

    def libusb_init(self, ctx_ptr) -> int:
        if self.init_rc == 0:
            ctx_ptr._obj.value = self.ctx_value
        return self.init_rc

    def libusb_open_device_with_vid_pid(self, ctx: ctypes.c_void_p, vid: int, pid: int) -> int:
        self.open_args.append((ctx.value, vid, pid))
        return self.handle

    def libusb_reset_device(self, handle: int) -> int:
        self.reset_handles.append(handle)
        return self.reset_rc

    def libusb_strerror(self, rc: int) -> bytes:
        messages = {
            0: b'Success',
            -1: b'Input/Output Error',
            -5: b'Entity not found',
        }
        return messages.get(rc, b'Unknown error')

    def libusb_close(self, handle: int) -> None:
        self.closed_handles.append(handle)

    def libusb_exit(self, ctx: ctypes.c_void_p) -> None:
        self.exited_ctxs.append(ctx.value)


class ResetUsbDeviceTest(unittest.TestCase):
    def test_load_libusb_failure(self):
        with mock.patch.object(wd, '_load_libusb', side_effect=RuntimeError('missing dylib')):
            res = wd.reset_usb_device(0x19D2, 0x1354)
        self.assertFalse(res.ok)
        self.assertIsNone(res.code)
        self.assertIn('missing dylib', res.detail)

    def test_libusb_init_failure_does_not_close_or_exit(self):
        fake = FakeLibUsb(init_rc=-1)
        with mock.patch.object(wd, '_load_libusb', return_value=fake):
            res = wd.reset_usb_device(0x19D2, 0x1354)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, -1)
        self.assertFalse(res.re_enumerated)
        self.assertEqual(fake.open_args, [])
        self.assertEqual(fake.closed_handles, [])
        self.assertEqual(fake.exited_ctxs, [])

    def test_open_returns_null_exits_ctx_without_closing_handle(self):
        fake = FakeLibUsb(init_rc=0, handle=0)
        with mock.patch.object(wd, '_load_libusb', return_value=fake):
            res = wd.reset_usb_device(0x19D2, 0x1354)
        self.assertFalse(res.ok)
        self.assertIsNone(res.code)
        self.assertEqual(fake.open_args, [(fake.ctx_value, 0x19D2, 0x1354)])
        self.assertEqual(fake.reset_handles, [])
        self.assertEqual(fake.closed_handles, [])
        self.assertEqual(fake.exited_ctxs, [fake.ctx_value])

    def test_reset_success_closes_handle_and_exits_ctx(self):
        fake = FakeLibUsb(init_rc=0, handle=0xABCD, reset_rc=0)
        with mock.patch.object(wd, '_load_libusb', return_value=fake):
            res = wd.reset_usb_device(0x19D2, 0x1354)
        self.assertTrue(res.ok)
        self.assertEqual(res.code, 0)
        self.assertFalse(res.re_enumerated)
        self.assertEqual(fake.reset_handles, [0xABCD])
        self.assertEqual(fake.closed_handles, [0xABCD])
        self.assertEqual(fake.exited_ctxs, [fake.ctx_value])

    def test_reset_not_found_marks_re_enumerated_and_releases_resources(self):
        fake = FakeLibUsb(init_rc=0, handle=0xABCD, reset_rc=-5)
        with mock.patch.object(wd, '_load_libusb', return_value=fake):
            res = wd.reset_usb_device(0x19D2, 0x1354)
        self.assertTrue(res.ok)
        self.assertEqual(res.code, -5)
        self.assertTrue(res.re_enumerated)
        self.assertIn('re-enumerated', res.detail)
        self.assertEqual(fake.closed_handles, [0xABCD])
        self.assertEqual(fake.exited_ctxs, [fake.ctx_value])

    def test_reset_error_returns_failure_and_releases_resources(self):
        fake = FakeLibUsb(init_rc=0, handle=0xABCD, reset_rc=-1)
        with mock.patch.object(wd, '_load_libusb', return_value=fake):
            res = wd.reset_usb_device(0x19D2, 0x1354)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, -1)
        self.assertFalse(res.re_enumerated)
        self.assertEqual(fake.closed_handles, [0xABCD])
        self.assertEqual(fake.exited_ctxs, [fake.ctx_value])


class PackagingContractTest(unittest.TestCase):
    def test_script_is_executable(self):
        mode = SCRIPT_PATH.stat().st_mode
        self.assertTrue(bool(mode & stat.S_IXUSR), 'bin/f50-usb-watchdog.py 应有可执行权限')

    def test_plist_valid_and_has_required_keys(self):
        with PLIST_PATH.open('rb') as fh:
            data = plistlib.load(fh)
        self.assertEqual(data['Label'], 'com.joker.f50-usb-watchdog')
        self.assertEqual(data['StartInterval'], 20)
        self.assertTrue(data['RunAtLoad'])
        self.assertEqual(data['ProgramArguments'][0], '/usr/bin/python3')
        self.assertIn('f50-usb-watchdog.py', data['ProgramArguments'][1])
        self.assertEqual(data['ProgramArguments'][2], '--once')
        self.assertIn('/usr/sbin', data['EnvironmentVariables']['PATH'])
        self.assertIn('/sbin', data['EnvironmentVariables']['PATH'])


if __name__ == '__main__':
    unittest.main()
