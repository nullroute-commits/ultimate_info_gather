"""
Tests for macOS (Darwin) collection paths.

Native command output is faked so the tests run on any host platform.
"""

import plistlib
from unittest.mock import patch

import pytest

from src.collectors import (
    EnvironmentCollector,
    HardwareCollector,
    NetworkCollector,
    PermissionsCollector,
    SoftwareCollector,
    macos,
)
from src.models.environment import PlatformType
from src.models.network import ConnectionState, RouteType
from src.models.software import ServiceState

IFCONFIG = """lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> mtu 16384
\tinet 127.0.0.1 netmask 0xff000000
\tinet6 ::1 prefixlen 128
en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tether aa:bb:cc:dd:ee:ff
\tinet6 fe80::1%en0 prefixlen 64 scopeid 0x6
\tinet 192.168.1.20 netmask 0xffffff00 broadcast 192.168.1.255
utun0: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1380
"""

NETSTAT_V4 = """Routing tables

Internet:
Destination        Gateway            Flags               Netif Expire
default            192.168.1.1        UGScg                 en0
127                127.0.0.1          UCS                   lo0
192.168.1.0/24     link#6             UCS                   en0
"""

VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                               1000.
Pages inactive:                           2000.
Pages speculative:                         500.
"""

PS = """    1 root             Ss    0.1  0.2  10240 /sbin/launchd
  501 alice            S     1.5  3.0  2048 /Applications/My App.app/Contents/MacOS/app --flag
"""


def fake_commands(outputs):
    async def run_command(_self, cmd, *_args, **_kwargs):
        key = ' '.join(cmd)
        matches = [p for p in outputs if key == p] or [p for p in outputs if key.startswith(p)]
        if matches:
            result = outputs[matches[0]]
            return result if isinstance(result, tuple) else (0, result, '')
        return (-1, '', f'Command not found: {cmd[0]}')

    return patch('src.collectors.base.BaseCollector.run_command', run_command)


@pytest.fixture
def darwin():
    with patch('platform.system', return_value='Darwin'):
        yield


@pytest.mark.usefixtures('darwin')
def test_platform_detected_as_macos():
    assert EnvironmentCollector()._determine_platform_type() == PlatformType.MACOS


@pytest.mark.asyncio
async def test_interfaces_parse_ifconfig():
    with fake_commands({'ifconfig': IFCONFIG}):
        interfaces = {i.name: i for i in await macos.interfaces(NetworkCollector())}

    assert interfaces['lo0'].is_loopback
    en0 = interfaces['en0']
    assert en0.mac_address == 'aa:bb:cc:dd:ee:ff'
    assert en0.ipv4_addresses == ['192.168.1.20']
    assert en0.netmask == '255.255.255.0'
    assert en0.broadcast_address == '192.168.1.255'
    assert en0.mtu == 1500 and en0.is_up and not en0.is_virtual
    assert interfaces['utun0'].is_virtual


@pytest.mark.asyncio
async def test_routes_parse_netstat():
    with fake_commands({'netstat -rn -f inet': NETSTAT_V4, 'netstat -rn -f inet6': (-1, '', 'x')}):
        routes = await macos.routes(NetworkCollector())

    default = next(r for r in routes if r.route_type == RouteType.DEFAULT)
    assert (default.gateway, default.interface, default.netmask) == ('192.168.1.1', 'en0', '0')
    connected = next(r for r in routes if r.destination == '192.168.1.0')
    assert connected.gateway is None and connected.netmask == '24'


@pytest.mark.asyncio
async def test_memory_from_vm_stat_and_swap():
    swap = 'total = 2048.00M  used = 1024.00M  free = 1024.00M  (encrypted)'
    with fake_commands({'sysctl -n hw.memsize': '17179869184\n', 'vm_stat': VM_STAT,
                        'sysctl -n vm.swapusage': swap}):
        mem = await macos.memory(HardwareCollector())

    assert mem.total_bytes == 17179869184
    assert mem.available_bytes == 3500 * 16384
    assert mem.used_bytes == mem.total_bytes - mem.available_bytes
    assert mem.swap_total_bytes == 2048 * 1024 ** 2
    assert mem.swap_used_bytes == 1024 * 1024 ** 2


@pytest.mark.asyncio
async def test_storage_parses_diskutil_plists():
    listing = plistlib.dumps({'AllDisksAndPartitions': [{
        'DeviceIdentifier': 'disk0',
        'Partitions': [{'DeviceIdentifier': 'disk0s1', 'Size': 5, 'MountPoint': '/'}],
    }]}).decode()
    info = plistlib.dumps({'MediaName': 'APPLE SSD', 'TotalSize': 500,
                           'SolidState': True, 'RemovableMedia': False}).decode()
    with fake_commands({'diskutil list': listing, 'diskutil info': info}):
        (disk,) = await macos.storage(HardwareCollector())

    assert disk.name == 'disk0' and disk.model == 'APPLE SSD'
    assert disk.size_bytes == 500 and disk.type == 'SSD'
    assert disk.mount_points == ['/'] and disk.is_system_disk


@pytest.mark.asyncio
async def test_connections_parse_netstat():
    tcp = ('Active Internet connections (including servers)\n'
           'Proto Recv-Q Send-Q  Local Address          Foreign Address        (state)\n'
           'tcp4       0      0  192.168.1.20.50000     93.184.216.34.443      ESTABLISHED\n'
           'tcp6       0      0  *.8080                 *.*                    LISTEN\n')
    with fake_commands({'netstat -an -p tcp': tcp, 'netstat -an -p udp': ''}):
        conns, listening = await macos.connections(NetworkCollector())

    established = next(c for c in conns if c.local_port == 50000)
    assert established.state == ConnectionState.ESTABLISHED
    assert (established.remote_address, established.remote_port) == ('93.184.216.34', 443)
    assert [(p.port, p.address) for p in listening] == [(8080, '*')]


@pytest.mark.asyncio
async def test_processes_and_services():
    launchctl = 'PID\tStatus\tLabel\n123\t0\tcom.apple.Finder\n-\t0\tcom.example.idle\n'
    with fake_commands({'ps': PS, 'launchctl': launchctl}):
        procs = await macos.processes(SoftwareCollector())
        services = await macos.services(SoftwareCollector())

    assert [p.pid for p in procs] == [1, 501]
    assert procs[1].user == 'alice' and procs[1].memory_bytes == 2048 * 1024
    assert procs[1].cmdline[-1] == '--flag'
    states = {s.name: s.state for s in services}
    assert states == {'com.apple.Finder': ServiceState.RUNNING,
                      'com.example.idle': ServiceState.STOPPED}


@pytest.mark.asyncio
async def test_failed_command_is_reported_not_fatal():
    collector = SoftwareCollector()
    with fake_commands({}):
        assert await macos.processes(collector) == []
    assert any('ps failed' in w for w in collector._warnings)


@pytest.mark.asyncio
@pytest.mark.usefixtures('darwin')
async def test_darwin_collectors_do_not_touch_linux_paths():
    reads = []

    async def read_file(_self, path, *_args, **_kwargs):
        reads.append(path)

    outputs = {'sysctl -n machdep.cpu.brand_string': 'Apple M1\n', 'sysctl -n hw.physicalcpu': '8\n',
               'sysctl -n hw.logicalcpu': '8\n', 'ifconfig': IFCONFIG}
    with fake_commands(outputs), \
            patch('src.collectors.base.BaseCollector.read_file_async', read_file):
        hw = await HardwareCollector().collect()
        sw = await SoftwareCollector().collect()
        perms = await PermissionsCollector().collect()
        env = await EnvironmentCollector().collect()

    assert hw.cpu is not None and hw.cpu.model_name == 'Apple M1'
    assert [i.name for i in hw.network_interfaces] == ['lo0', 'en0', 'utun0']
    assert sw.init_system == 'launchd'
    assert perms.capabilities == []
    assert env.is_container is False and env.is_wsl is False
    assert not [p for p in reads if p.startswith(('/proc', '/sys'))]
