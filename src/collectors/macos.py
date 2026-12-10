"""macOS inventory helpers using built-in system utilities."""

from __future__ import annotations

import json
import os
import platform
import plistlib
import re
import shlex
from datetime import datetime
from typing import Any

from ..models.hardware import (
    CPUInfo,
    DeviceAccessLevel,
    GPUInfo,
    MemoryInfo,
    NetworkInterface,
    StorageDevice,
    SystemBoardInfo,
)
from ..models.network import (
    ARPEntry,
    ConnectionState,
    ListeningPort,
    NetworkConnection,
    NetworkInterfaceExtended,
    Protocol,
    Route,
    RouteType,
)
from ..models.software import InstalledPackage, OSInfo, RunningProcess, ServiceState, SystemService
from .base import BaseCollector


async def command(collector: BaseCollector[Any], args: list[str]) -> str | None:
    """Run a native command and expose failures in the report warnings."""
    code, output, error = await collector.run_command(args)
    if code != 0:
        collector.add_warning(f"{args[0]} failed: {error.strip() or f'exit status {code}'}")
        return None
    return output


async def sysctl(collector: BaseCollector[Any], key: str) -> str | None:
    output = await command(collector, ['sysctl', '-n', key])
    return output.strip() if output else None


async def cpu(collector: BaseCollector[Any]) -> CPUInfo | None:
    name = await sysctl(collector, 'machdep.cpu.brand_string')
    physical = await sysctl(collector, 'hw.physicalcpu')
    logical = await sysctl(collector, 'hw.logicalcpu')
    if not name or not physical or not logical:
        return None
    try:
        return CPUInfo(name, 'Apple' if platform.machine() == 'arm64' else '',
                       platform.machine(), int(physical), int(logical),
                       None, None, {}, [], False, False)
    except ValueError as exc:
        collector.add_warning(f"Invalid CPU information from sysctl: {exc}")
        return None


async def memory(collector: BaseCollector[Any]) -> MemoryInfo | None:
    total_text = await sysctl(collector, 'hw.memsize')
    vm = await command(collector, ['vm_stat'])
    swap = await sysctl(collector, 'vm.swapusage')
    if not total_text or not vm or not swap:
        return None
    try:
        total = int(total_text)
        page_match = re.search(r'page size of (\d+) bytes', vm)
        if not page_match:
            raise ValueError('missing page size')
        pages = {name.strip(): int(value) for name, value in
                 re.findall(r'^([^:]+):\s*(\d+)\.', vm, re.MULTILINE)}
        available = min(total, sum(pages.get(key, 0) for key in
                                   ('Pages free', 'Pages inactive', 'Pages speculative'))
                        * int(page_match.group(1)))
    except (ValueError, TypeError) as exc:
        collector.add_warning(f"Invalid memory information: {exc}")
        return None
    # sysctl reports swap values in binary K/M/G units.
    values = {key: int(float(value) * 1024 ** ('KMG'.index(unit) + 1))
              for key, value, unit in re.findall(
                  r'(total|used|free)\s*=\s*([\d.]+)([KMG])', swap)}
    if len(values) != 3:
        collector.add_warning("Invalid swap information from sysctl")
        return None
    used = total - available
    return MemoryInfo(total, available, used, used / total * 100 if total else 0,
                      values['total'], values['used'], values['free'], None, None, None, None)


async def interfaces(collector: BaseCollector[Any]) -> list[NetworkInterfaceExtended]:
    output = await command(collector, ['ifconfig', '-a'])
    if output is None:
        return []
    result = []
    for block in re.split(r'(?m)^(?=\S[^:\n]*: flags=)', output):
        lines = block.splitlines()
        if not lines:
            continue
        header = re.match(r'^(\S+): flags=\d+<([^>]*)>.*?mtu (\d+)', lines[0])
        if not header:
            continue
        name, flags_text, mtu = header.groups()
        flags = flags_text.split(',')
        mac = re.search(r'(?m)^\s+ether\s+(\S+)', block)
        ipv4 = re.findall(r'(?m)^\s+inet\s+(\S+)', block)
        ipv6 = re.findall(r'(?m)^\s+inet6\s+(\S+)', block)
        netmask = re.search(r'(?m)^\s+inet\s+\S+\s+netmask\s+(0x[0-9a-fA-F]+)', block)
        mask = None
        if netmask:
            value = int(netmask.group(1), 16)
            mask = '.'.join(str((value >> shift) & 255) for shift in (24, 16, 8, 0))
        broadcast = re.search(r'\bbroadcast\s+(\S+)', block)
        result.append(NetworkInterfaceExtended(
            name, mac.group(1) if mac else None, ipv4, ipv6, 'UP' in flags,
            'LOOPBACK' in flags, name.startswith(('utun', 'bridge', 'awdl', 'llw')),
            None, int(mtu), None, None, 'RUNNING' in flags, None,
            broadcast.group(1) if broadcast else None, mask, None, []))
    return result


async def hardware_interfaces(collector: BaseCollector[Any]) -> list[NetworkInterface]:
    items = await interfaces(collector)
    return [NetworkInterface(i.name, i.mac_address, i.ipv4_addresses, i.ipv6_addresses,
                             i.is_up, i.is_loopback, i.is_virtual, i.speed_mbps, i.mtu,
                             i.driver, DeviceAccessLevel.SHARED) for i in items]


async def system_profile(
    collector: BaseCollector[Any],
) -> tuple[SystemBoardInfo | None, str | None, list[GPUInfo]]:
    output = await command(collector, [
        'system_profiler', '-json', 'SPHardwareDataType', 'SPDisplaysDataType',
    ])
    if output is None:
        return None, None, []
    try:
        profile = json.loads(output)
        hardware = profile.get('SPHardwareDataType', [])
        board_data = hardware[0] if hardware else {}
        board = SystemBoardInfo(
            'Apple', board_data.get('machine_model') or board_data.get('machine_name'),
            None, board_data.get('serial_number'), None,
            board_data.get('boot_rom_version'), None,
        ) if board_data else None
        gpus = [
            GPUInfo(
                item.get('sppci_model') or item.get('_name', ''),
                item.get('spdisplays_vendor', ''), None, None, None, None,
                item.get('spdisplays_slot'), False, None, DeviceAccessLevel.SHARED,
            )
            for item in profile.get('SPDisplaysDataType', [])
        ]
        return board, board_data.get('platform_UUID'), gpus
    except (ValueError, TypeError, AttributeError, IndexError) as exc:
        collector.add_warning(f"Invalid system_profiler output: {exc}")
        return None, None, []


async def storage(collector: BaseCollector[Any]) -> list[StorageDevice]:
    output = await command(collector, ['diskutil', 'list', '-plist'])
    if output is None:
        return []
    try:
        disks = plistlib.loads(output.encode())['AllDisksAndPartitions']
    except (ValueError, KeyError, TypeError) as exc:
        collector.add_warning(f"Invalid diskutil list output: {exc}")
        return []
    result = []
    for disk in disks:
        identifier = disk.get('DeviceIdentifier')
        if not identifier:
            continue
        info_output = await command(collector, ['diskutil', 'info', '-plist', identifier])
        if info_output is None:
            continue
        try:
            info = plistlib.loads(info_output.encode())
        except (ValueError, TypeError) as exc:
            collector.add_warning(f"Invalid diskutil information for {identifier}: {exc}")
            continue
        partitions = [
            {key: part[key] for key in ('DeviceIdentifier', 'Size', 'MountPoint', 'Content')
             if key in part}
            for part in disk.get('Partitions', [])
        ]
        mounts = [part['MountPoint'] for part in partitions if part.get('MountPoint')]
        path = f'/dev/{identifier}'
        access = (DeviceAccessLevel.READ_WRITE if os.access(path, os.R_OK | os.W_OK)
                  else DeviceAccessLevel.READ_ONLY if os.access(path, os.R_OK)
                  else DeviceAccessLevel.NONE)
        result.append(StorageDevice(
            path, identifier, info.get('MediaName'), None, info.get('TotalSize', 0),
            'SSD' if info.get('SolidState') is True else 'unknown',
            bool(info.get('RemovableMedia')), partitions, mounts, None, access,
            '/' in mounts, info.get('SMARTStatus')))
    return result


async def routes(collector: BaseCollector[Any]) -> list[Route]:
    result = []
    for family, default in [('inet', '0.0.0.0'), ('inet6', '::')]:
        output = await command(collector, ['netstat', '-rn', '-f', family])
        if output is None:
            continue
        columns: list[str] = []
        for line in output.splitlines():
            parts = line.split()
            if parts and parts[0] == 'Destination':
                columns = parts
                continue
            if not columns or 'Netif' not in columns or len(parts) <= columns.index('Netif'):
                continue
            row = dict(zip(columns, parts, strict=False))
            destination = row['Destination']
            flags = row.get('Flags', '')
            is_default = destination == 'default'
            address, _, prefix = (default if is_default else destination).partition('/')
            result.append(Route(address, row.get('Gateway') if 'G' in flags else None,
                                prefix or ('0' if is_default else ('128' if family == 'inet6' else '32')),
                                row.get('Netif', ''), 0,
                                RouteType.DEFAULT if is_default else RouteType.CONNECTED,
                                list(flags)))
    return result


async def arp(collector: BaseCollector[Any]) -> list[ARPEntry]:
    output = await command(collector, ['arp', '-an'])
    if output is None:
        return []
    result = []
    for line in output.splitlines():
        match = re.search(r'\(([^)]+)\) at (\S+) on (\S+)(.*)', line)
        if match:
            result.append(ARPEntry(match.group(1), match.group(2), match.group(3),
                                   match.group(4).strip(), 'ethernet'))
    return result


async def connections(
    collector: BaseCollector[Any],
) -> tuple[list[NetworkConnection], list[ListeningPort]]:
    output = await command(collector, ['netstat', '-an', '-p', 'tcp'])
    udp = await command(collector, ['netstat', '-an', '-p', 'udp'])
    result: list[NetworkConnection] = []
    listening: list[ListeningPort] = []
    for line in ((output or '') + '\n' + (udp or '')).splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0] not in ('tcp4', 'tcp6', 'udp4', 'udp6'):
            continue
        proto = {'tcp4': Protocol.TCP, 'tcp6': Protocol.TCP6,
                 'udp4': Protocol.UDP, 'udp6': Protocol.UDP6}[parts[0]]
        local_address, _, local_port = parts[3].rpartition('.')
        remote_address, _, remote_port = parts[4].rpartition('.')
        if not local_address or not (local_port.isdigit() or local_port == '*'):
            continue
        state_text = parts[5] if len(parts) > 5 else ''
        state = ConnectionState.__members__.get(state_text.replace('-', '_'), ConnectionState.UNKNOWN)
        local = int(local_port) if local_port.isdigit() else 0
        remote = int(remote_port) if remote_port.isdigit() else None
        result.append(NetworkConnection(proto, local_address, local, remote_address or None,
                                        remote, state, None, None))
        if state == ConnectionState.LISTEN or (parts[0].startswith('udp') and remote_port == '*'):
            listening.append(ListeningPort(proto, local_address, local, None, None, None))
    return result, listening


async def os_info(collector: BaseCollector[Any]) -> OSInfo | None:
    version = platform.mac_ver()[0]
    boot = await sysctl(collector, 'kern.boottime')
    match = re.search(r'sec\s*=\s*(\d+)', boot or '')
    boot_time = datetime.fromtimestamp(int(match.group(1))) if match else None
    if not match:
        collector.add_warning('Could not parse macOS boot time')
    uname = platform.uname()
    return OSInfo('macOS', version, uname.release, None, uname.release, uname.machine,
                  boot_time, max(0.0, (datetime.now() - boot_time).total_seconds()) if boot_time else 0.0)


async def packages(collector: BaseCollector[Any]) -> list[InstalledPackage]:
    result = []
    for kind in ('formula', 'cask'):
        output = await command(collector, ['brew', 'list', f'--{kind}', '--versions'])
        if output is None:
            continue
        for line in output.splitlines():
            parts = line.split()
            if len(parts) >= 2:
                result.append(InstalledPackage(parts[0], ' '.join(parts[1:]), None, None,
                                               None, f'brew-{kind}', None, False))
    return result


async def services(collector: BaseCollector[Any]) -> list[SystemService]:
    output = await command(collector, ['launchctl', 'list'])
    if output is None:
        return []
    collector.add_warning('launchctl list reports loaded jobs, not their enabled state')
    result = []
    for line in output.splitlines()[1:]:
        parts = line.split(None, 2)
        if len(parts) != 3:
            continue
        pid, _, name = parts
        result.append(SystemService(name, None, None,
                                    ServiceState.RUNNING if pid.isdigit() else ServiceState.STOPPED,
                                    False, int(pid) if pid.isdigit() else None,
                                    None, None, None, None, 'launchd', False))
    return result


async def processes(collector: BaseCollector[Any]) -> list[RunningProcess]:
    output = await command(collector, ['ps', '-axo', 'pid=,user=,state=,pcpu=,pmem=,rss=,command='])
    if output is None:
        return []
    result = []
    for line in output.splitlines():
        parts = line.strip().split(None, 6)
        if len(parts) != 7:
            continue
        try:
            pid, user, state, cpu_percent, mem_percent, rss, cmd = parts
            try:
                args = shlex.split(cmd)
            except ValueError:
                args = [cmd]
            result.append(RunningProcess(int(pid), args[0] if args else '', args, user, state,
                                         float(cpu_percent), float(mem_percent), int(rss) * 1024,
                                         0, None, None))
        except ValueError:
            collector.add_warning(f"Could not parse process entry: {line}")
    return sorted(result, key=lambda p: p.pid)[:100]
