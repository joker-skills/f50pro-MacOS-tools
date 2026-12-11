import io
import json
import os
import socket
import sys
import unittest
from urllib.error import HTTPError
from unittest.mock import Mock, call, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from f50pro.net import Nic
from f50pro.state import collect
from f50pro.ufi import UfiClient, UfiError, flatten, usb_opener


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeOpener:
    def __init__(self, payload, captured):
        self._payload = payload
        self._captured = captured

    def open(self, request, timeout=None):
        self._captured['url'] = request.full_url
        self._captured['referer'] = request.headers.get('Referer')
        self._captured['timeout'] = timeout
        return _FakeResponse(self._payload)


class GetCmdsTest(unittest.TestCase):
    def test_builds_url_and_referer(self):
        captured = {}
        payload = json.dumps({'network_type': '5G'}).encode('utf-8')
        client = UfiClient('http://192.168.0.1', opener=_FakeOpener(payload, captured))
        data = client.get_cmds(['network_type', 'signalbar'])
        self.assertEqual(data['network_type'], '5G')
        self.assertIn('cmd=network_type,signalbar', captured['url'])
        self.assertIn('multi_data=1', captured['url'])
        self.assertIn('isTest=false', captured['url'])
        self.assertEqual(captured['referer'], 'http://192.168.0.1/index.html')

    def test_non_json_raises(self):
        client = UfiClient('http://192.168.0.1', opener=_FakeOpener(b'<html>', {}))
        with self.assertRaises(UfiError):
            client.get_cmds(['network_type'])

    def test_error_payload_raises(self):
        payload = json.dumps({'Error': 'boom'}).encode('utf-8')
        client = UfiClient('http://192.168.0.1', opener=_FakeOpener(payload, {}))
        with self.assertRaises(UfiError):
            client.get_cmds(['network_type'])


class FlattenTest(unittest.TestCase):
    def test_dict_dump_is_merged(self):
        merged = flatten({'network_information': {'nr_rsrp': '-86'}, 'signalbar': '5'})
        self.assertEqual(merged['nr_rsrp'], '-86')
        self.assertEqual(merged['signalbar'], '5')
        self.assertNotIn('network_information', merged)

    def test_string_dump_is_parsed(self):
        merged = flatten({'network_information': '{"Nr_bands": "41"}'})
        self.assertEqual(merged['Nr_bands'], '41')

    def test_top_level_wins(self):
        merged = flatten({'nr_rsrp': '-90', 'network_information': {'nr_rsrp': '-86'}})
        self.assertEqual(merged['nr_rsrp'], '-90')


class USBAutomaticRequestTest(unittest.TestCase):
    def setUp(self):
        self.nic = Nic('en13', 'F50 Pro', '192.168.86.15', '192.168.86.1', 13)
        self.socket_factory = socket.socket
        self.sock = Mock()
        self.sock.makefile.side_effect = lambda mode: io.BytesIO(
            b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}')
        patches = {'f50pro.state.find_nic': {'return_value': self.nic},
                   'f50pro.ufi.socket.socket': {'return_value': self.sock},
                   'f50pro.ufi.socket.if_nametoindex': {'return_value': 13},
                   'f50pro.ufi.sys.platform': {'new': 'darwin'}}
        self.mocks = {}
        for target, kwargs in patches.items():
            context = patch(target, **kwargs)
            self.mocks[target] = context.start()
            self.addCleanup(context.stop)

    def test_bound_to_f50_even_with_proxy_and_overlapping_wifi_route(self):
        with patch.dict(os.environ, {'http_proxy': 'http://localhost:9000', 'no_proxy': ''}):
            state = collect()
        self.assertTrue(state['online'], state['error'])
        self.assertEqual(state['interface'], {'name': 'en13', 'ip': '192.168.86.15',
                         'gateway': '192.168.86.1', 'management_url': 'http://192.168.86.1'})
        self.assertEqual(self.sock.mock_calls[:4], [call.settimeout(6.0), call.setsockopt(0, 25, 13),
                                                   call.bind(('192.168.86.15', 0)),
                                                   call.connect(('192.168.86.1', 80))])
        self.assertIn(b'GET /goform/', self.sock.sendall.call_args.args[0])

    def test_no_management_request_without_fresh_discovery(self):
        discovery = self.mocks['f50pro.state.find_nic']
        discovery.return_value = None
        self.assertFalse(collect(nic=self.nic)['online'])
        discovery.assert_called_once_with(name='en13')
        self.mocks['f50pro.ufi.socket.socket'].assert_not_called()

    def test_bind_failure_and_index_reuse_fail_closed(self):
        self.sock.setsockopt.side_effect = OSError('fixture binding failure')
        state = collect()
        self.assertFalse(state['online'])
        self.assertIsNone(state['interface']['management_url'])
        self.sock.connect.assert_not_called()
        self.sock.close.assert_called()
        self.mocks['f50pro.ufi.socket.if_nametoindex'].return_value = 17
        self.mocks['f50pro.ufi.socket.socket'].reset_mock()
        self.assertFalse(collect()['online'])
        self.mocks['f50pro.ufi.socket.socket'].assert_not_called()

    def test_web_request_uses_same_socket_and_never_follows_cross_endpoint_redirect(self):
        self.sock.makefile.side_effect = lambda mode: io.BytesIO(
            b'HTTP/1.1 302 Found\r\nLocation: http://192.168.86.2/\r\nContent-Length: 0\r\n\r\n')
        with self.assertRaisesRegex(HTTPError, '302') as error:
            usb_opener(self.nic).open('http://192.168.86.1/index.html', timeout=2)
        error.exception.close()
        self.sock.connect.assert_called_once_with(('192.168.86.1', 80))
        with self.assertRaises(UfiError):
            usb_opener(self.nic).open('https://192.168.86.1/')
        self.assertEqual(self.sock.connect.call_count, 1)

    def test_web_request_preserves_default_and_explicit_socket_timeouts(self):
        url = 'http://192.168.86.1/index.html'
        with self.socket_factory(socket.AF_INET, socket.SOCK_STREAM) as timeout_socket:
            # Exercise the real timeout type check without connecting to a device.
            self.sock.settimeout.side_effect = timeout_socket.settimeout
            for kwargs, expected in (({}, 9.0), ({'timeout': 2.0}, 2.0), ({'timeout': None}, None)):
                with self.subTest(kwargs=kwargs):
                    timeout_socket.settimeout(9.0)
                    self.sock.reset_mock()
                    with usb_opener(self.nic).open(url, **kwargs) as response:
                        self.assertEqual(response.read(), b'{}')
                    self.assertEqual(timeout_socket.gettimeout(), expected)
                    calls = [call.settimeout(expected)] if kwargs else []
                    calls.extend([call.setsockopt(socket.IPPROTO_IP, 25, 13),
                                  call.bind(('192.168.86.15', 0)), call.connect(('192.168.86.1', 80))])
                    self.assertEqual(self.sock.mock_calls[:len(calls)], calls)

    def test_manual_host_remains_an_explicit_override(self):
        self.mocks['f50pro.state.find_nic'].return_value = None
        with patch('f50pro.state.UfiClient') as factory:
            factory.return_value.status.return_value = {}
            state = collect(base_url='http://manual.local:8080', interface='en42')
        factory.assert_called_once_with('http://manual.local:8080', timeout=6.0, opener=None)
        self.assertTrue(state['online'])
        self.assertIsNone(state['interface']['management_url'])


if __name__ == '__main__':
    unittest.main()
