import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from f50pro.net import Nic, find_nic, list_hardware_ports, management_url

SAMPLE = os.linesep.join([
    'Hardware Port: Ethernet Adapter (en4)',
    'Device: en4',
    'Ethernet Address: 02:00:00:00:00:01',
    '',
    'Hardware Port: F50 Pro',
    'Device: en13',
    'Ethernet Address: 02:00:00:00:00:02',
    '',
    'Hardware Port: Wi-Fi',
    'Device: en0',
    'Ethernet Address: 02:00:00:00:00:03',
    '',
    'VLAN Configurations',
    '===================',
])


class ListHardwarePortsTest(unittest.TestCase):
    def test_parses_pairs(self):
        ports = list_hardware_ports(SAMPLE)
        self.assertIn(('F50 Pro', 'en13'), ports)
        self.assertIn(('Wi-Fi', 'en0'), ports)
        self.assertEqual([p[0] for p in ports], ['Ethernet Adapter (en4)', 'F50 Pro', 'Wi-Fi'])

    def test_empty_text(self):
        self.assertEqual(list_hardware_ports(''), [])


class FindNicTest(unittest.TestCase):
    def setUp(self):
        self.ports = list_hardware_ports(SAMPLE)
        self.now = datetime.now()
        self.lease_start = (self.now - timedelta(hours=2)).strftime('%m/%d/%Y %H:%M:%S')
        self.lease_end = (self.now + timedelta(hours=2)).strftime('%m/%d/%Y %H:%M:%S')
        self.outputs = {
            '/sbin/ifconfig': ('en13: flags=8863<UP,BROADCAST,RUNNING> mtu 1500\n'
                               '\tinet 192.168.86.15 netmask 0xffffff00 broadcast 192.168.86.255\n'
                               '\tstatus: active\n'),
            '/usr/sbin/ipconfig': (f'   LeaseStartTime : {self.lease_start}\n'
                                   f'   LeaseExpirationTime : {self.lease_end}\n'
                                   '   Packet : op = BOOTREPLY\n'
                                   'yiaddr = 192.168.86.15\ndhcp_message_type (uint8): ACK 0x5\n'
                                   'subnet_mask (ip): 255.255.255.0\nrouter (ip_mult): {192.168.86.1}\n'),
            '/sbin/route': '\tinterface: en13\n\tflags: <UP,HOST,DONE,LLINFO,IFSCOPE>\n',
        }
        runner = patch('f50pro.net._run', side_effect=lambda command: self.outputs[command[0]])
        self.run = runner.start()
        self.addCleanup(runner.stop)
        index = patch('f50pro.net.socket.if_nametoindex', return_value=13)
        self.index = index.start()
        self.addCleanup(index.stop)

    def test_discovers_migrated_dhcp_gateway_using_scoped_route(self):
        nic = find_nic(ports=self.ports, name='en13')
        self.assertIsNotNone(nic)
        self.assertEqual(nic.name, 'en13')
        self.assertEqual(nic.hardware_port, 'F50 Pro')
        self.assertEqual(nic.index, 13)
        self.assertEqual(management_url(nic), 'http://192.168.86.1')
        self.run.assert_called_with(['/sbin/route', '-n', 'get', '-ifscope', 'en13', '192.168.86.1'])

    def test_no_match_returns_none(self):
        self.assertIsNone(find_nic(patterns=('NOPE',), ports=list_hardware_ports(SAMPLE)))

    def test_ambiguous_or_wrong_interface_cannot_override(self):
        self.assertIsNone(find_nic(ports=self.ports + [('F50 Pro 2', 'en14')], name='en13'))
        self.assertIsNone(find_nic(ports=self.ports, name='en0'))
        self.assertIsNone(find_nic(ports=[('F50 Pro', 'bridge0')]))
        self.run.assert_not_called()

    def test_stale_lease_inactive_link_offlink_gateway_or_other_route_is_rejected(self):
        for command, old, new in (
                ('/usr/sbin/ipconfig', 'yiaddr = 192.168.86.15', 'yiaddr = 192.168.86.16'),
                ('/usr/sbin/ipconfig', self.lease_end, self.lease_start),
                ('/sbin/ifconfig', 'status: active', 'status: inactive'),
                ('/usr/sbin/ipconfig', '255.255.255.0', '255.255.0.0'),
                ('/usr/sbin/ipconfig', '192.168.86.1}', '192.168.85.1}'),
                ('/usr/sbin/ipconfig', '192.168.86.1}', '192.168.86.0}'),
                ('/sbin/route', 'interface: en13', 'interface: en0'),
                ('/sbin/route', 'HOST', 'GATEWAY')):
            with self.subTest(new=new):
                original = self.outputs[command]
                self.outputs[command] = original.replace(old, new)
                self.assertIsNone(management_url(find_nic(ports=self.ports)))
                self.outputs[command] = original

    def test_infinite_dhcp_lease_has_no_expiration(self):
        self.outputs['/usr/sbin/ipconfig'] = self.outputs['/usr/sbin/ipconfig'].replace(
            f'LeaseExpirationTime : {self.lease_end}', 'LeaseIsInfinite : TRUE')
        self.assertEqual(management_url(find_nic(ports=self.ports)), 'http://192.168.86.1')

    def test_renumbered_interface_invalidates_sample(self):
        self.index.side_effect = [13, 17]
        self.assertIsNone(management_url(find_nic(ports=self.ports)))

    def test_missing_or_unverified_interface_has_no_url(self):
        self.assertIsNone(management_url(None))
        self.assertIsNone(management_url(Nic('en13', 'F50 Pro', gateway='10.0.0.1')))


if __name__ == '__main__':
    unittest.main()
