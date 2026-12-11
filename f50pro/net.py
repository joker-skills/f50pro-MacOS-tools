'''macOS 网卡与网关发现。

F50 Pro 直连 Mac 时以 USB NCM 网卡出现，硬件端口名由设备自报（F50 Pro）。
本模块只读 networksetup / ifconfig / ipconfig / route，不改变任何网络配置。
'''
from __future__ import annotations

import datetime
import ipaddress
import re
import socket
import subprocess
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

DEFAULT_PORT_PATTERNS = ('F50',)


@dataclass
class Nic:
    '''一块候选 USB 网卡。'''

    name: str
    hardware_port: str
    ip: Optional[str] = None
    gateway: Optional[str] = None
    index: Optional[int] = None


def _run(cmd: Sequence[str], timeout: float = 5.0) -> str:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return ''
    return proc.stdout if proc.returncode == 0 else ''


def list_hardware_ports(text: Optional[str] = None) -> List[Tuple[str, str]]:
    '''解析 networksetup -listallhardwareports，返回 (硬件端口名, 设备名) 列表。'''
    if text is None:
        text = _run(['/usr/sbin/networksetup', '-listallhardwareports'])
    ports: List[Tuple[str, str]] = []
    current: Optional[str] = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith('Hardware Port:'):
            current = line.split(':', 1)[1].strip()
        elif line.startswith('Device:') and current is not None:
            ports.append((current, line.split(':', 1)[1].strip()))
            current = None
    return ports


def interface_ip(name: str) -> Optional[str]:
    '''取接口当前 IPv4（ifconfig 解析）。'''
    out = _run(['/sbin/ifconfig', name])
    match = re.search(r'inet (\d+\.\d+\.\d+\.\d+)', out)
    return match.group(1) if match else None


def gateway_of(name: str) -> Optional[str]:
    '''取接口 DHCP 下发的网关（ipconfig getoption）。'''
    out = _run(['/usr/sbin/ipconfig', 'getoption', name, 'router']).strip()
    return out or None


def _lease_current(summary: str) -> bool:
    def timestamp(key):
        values = re.findall(rf'^[ \t]*{key} *: *(\S[^\n]*)$', summary, re.M)
        if len(values) != 1:
            raise ValueError('missing or ambiguous lease timestamp')
        try:
            return datetime.datetime.strptime(values[0], '%m/%d/%Y %H:%M:%S').timestamp()
        except ValueError:
            return datetime.datetime.strptime(values[0], '%Y-%m-%d %H:%M:%S %z').timestamp()

    now = datetime.datetime.now().timestamp()
    if timestamp('LeaseStartTime') > now:
        return False
    if re.findall(r'^[ \t]*LeaseIsInfinite *: *(\S+)$', summary, re.M) == ['TRUE']:
        return True
    return now < timestamp('LeaseExpirationTime')


def _dhcp_gateway(device: str, ip: ipaddress.IPv4Address, mask: str) -> Optional[str]:
    summary = _run(['/usr/sbin/ipconfig', 'getsummary', device])
    if (re.findall(r'^[ \t]*yiaddr = (\S+)$', summary, re.M) != [str(ip)] or
            re.findall(r'^[ \t]*dhcp_message_type \(uint8\): (.+)$', summary, re.M) != ['ACK 0x5'] or
            not _lease_current(summary)):
        return None
    masks = re.findall(r'^[ \t]*subnet_mask \(ip\): (\S+)$', summary, re.M)
    routers = re.findall(r'^[ \t]*router \(ip_mult\): \{([^}]+)\}$', summary, re.M)
    if len(routers) != 1 or masks != [str(ipaddress.IPv4Address(int(mask, 16)))]:
        return None
    network = ipaddress.IPv4Network((ip, masks[0]), strict=False)
    gateway = ipaddress.IPv4Address(routers[0])
    if ip == gateway or gateway not in network:
        return None
    for address in (ip, gateway):
        if (address in (network.network_address, network.broadcast_address) or
                address.is_multicast or address.is_loopback or address.is_link_local or
                address.is_unspecified or address.is_reserved):
            return None
    return str(gateway)


def find_nic(patterns: Sequence[str] = DEFAULT_PORT_PATTERNS,
             ports: Optional[List[Tuple[str, str]]] = None, *,
             name: Optional[str] = None) -> Optional[Nic]:
    '''每轮识别唯一的 F50 网卡。只有当前 DHCP 和接口路由一致时才填入网关。'''
    if ports is None:
        ports = list_hardware_ports()
    lowered = tuple(p.lower() for p in patterns)
    candidates = [(port, device) for port, device in ports if re.fullmatch(r'en[0-9]+', device)
                  and (re.fullmatch(r'F50(?: Pro)?(?: [0-9]+)?', port, re.IGNORECASE)
                       if lowered == ('f50',) else any(p in port.lower() for p in lowered))]
    if len(candidates) != 1:
        return None
    port, device = candidates[0]
    if name is not None and name != device:
        return None
    nic = Nic(name=device, hardware_port=port)
    try:
        index = socket.if_nametoindex(device)
        current = _run(['/sbin/ifconfig', device])
        addresses = re.findall(r'^\s+inet (\S+) netmask (0x[0-9a-fA-F]{8})\b', current, re.M)
        if len(addresses) != 1:
            return nic
        address, mask = addresses[0]
        ip = ipaddress.IPv4Address(address)
        nic.ip = str(ip)
        if not (re.search(r'^\s*status: active\s*$', current, re.M) and
                re.search(r'^[^\n]+flags=[0-9a-fA-F]+<[^>]*\bUP\b', current)):
            return nic
        gateway = _dhcp_gateway(device, ip, mask)
        if gateway is None:
            return nic
        route = _run(['/sbin/route', '-n', 'get', '-ifscope', device, gateway])
        flags = re.findall(r'^\s*flags: <([^>]+)>$', route, re.M)
        if re.findall(r'^\s*interface: (\S+)$', route, re.M) != [device] or len(flags) != 1:
            return nic
        route_flags = set(flags[0].split(','))
        if ('UP' not in route_flags or route_flags & {'GATEWAY', 'REJECT', 'BLACKHOLE'} or
                socket.if_nametoindex(device) != index):
            return nic
        nic.gateway, nic.index = gateway, index
    except (OSError, OverflowError, ValueError):
        pass
    return nic


def management_url(nic: Optional[Nic]) -> Optional[str]:
    '''返回已核验的管理页地址。访问时仍须将连接绑定到该网卡。'''
    if nic is not None and nic.index and nic.ip and nic.gateway:
        return 'http://' + nic.gateway
    return None
