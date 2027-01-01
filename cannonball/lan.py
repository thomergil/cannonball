"""This computer's local network: the subnets of its Wi-Fi and Ethernet interfaces.

Cannonball announces itself and browses only there, and talks to cameras there
and on the networks the user configured (`networks` in defaults.toml). An
interface counts if the system reports it as hardware (macOS) or as backed by a
device (Linux), directly or through a bridge, bond, or VLAN on top of one. VPN
tunnels, Docker and VM networks, and loopback are left out, whatever their
addresses. Self-assigned link-local addresses (169.254.0.0/16) are left out too,
and so are /31 and /32 addresses.

Where hardware cannot be told apart (no sysfs, or a container with its own
network namespace, where sysfs shows no device at all), every interface counts.
If the system cannot be asked, the last answer stands, or there is no network.
"""

import ctypes
import ctypes.util
import functools
import ipaddress
import logging
import sys
from dataclasses import dataclass
from pathlib import Path

import ifaddr

log = logging.getLogger(__name__)

SYS_NET = Path("/sys/class/net")  # Linux: one directory per interface (sysfs-class-net)
# The kernel links each interface to those below it as lower_<name>
# (netdev_adjacent_sysfs_add, net/core/dev.c).
LOWER_PREFIX = "lower_"
# A sysfs file that is not there. Any other error, such as a denied read, raises:
# guessing "not hardware" would make every interface count.
ABSENT = (FileNotFoundError, NotADirectoryError)
# No LAN is wider than this; a shorter netmask is a misconfiguration (or a hostile
# DHCP server) that would put every address, loopback included, "on the network".
MIN_PREFIX = 8
# A /31 or /32 address (a point-to-point link or a failover address) has no room for a
# camera beside this computer, and announcing it would hide the interface's real address.
MAX_PREFIX = 30
THIS_NETWORK = ipaddress.IPv4Network("0.0.0.0/8")  # "this network" (RFC 1122 3.2.1.3): no host has these addresses
CF_STRING_ENCODING_UTF8 = 0x08000100  # kCFStringEncodingUTF8 (CFString.h)
BSD_NAME_BYTES = 64  # room for an interface's BSD name; IFNAMSIZ is 16 (<net/if.h>)


@dataclass
class Lan:
    """A snapshot of the local network and the configured networks; compared by value to notice a change."""

    interfaces: dict[int, str]  # interface index -> an IPv4 address on it, to announce
    networks: tuple[ipaddress.IPv4Network, ...]  # those interfaces' subnets: where cameras are
    configured: tuple[ipaddress.IPv4Network, ...] = ()  # the networks setting: further networks where cameras are

    def __contains__(self, address: str) -> bool:
        """True if a camera can be at *address*: on a local subnet except its network and broadcast
        addresses, or on a configured network except its network and broadcast addresses and any
        address _no_camera rules out. The local subnets decide first: their hosts always count,
        and their network and broadcast addresses never do, even inside a configured network."""
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        if any(_edge(ip, n) for n in self.networks):
            return False
        if any(ip in n for n in self.networks):
            return True
        return not _no_camera(ip) and any(ip in n and not _edge(ip, n) for n in self.configured)

    def beyond(self) -> tuple[ipaddress.IPv4Network, ...]:
        """The configured networks not inside the local network: the ones that widen where cameras can be."""
        return tuple(c for c in self.configured if not any(c.subnet_of(n) for n in self.networks))

    def describe(self) -> str:
        """For the log: each subnet, or a note that there is none."""
        return listed(self.networks) or "no Wi-Fi or Ethernet network"


def listed(networks: tuple[ipaddress.IPv4Network, ...]) -> str:
    """The networks as one comma-separated string for the log; empty when there are none."""
    return ", ".join(str(n) for n in networks)


def _edge(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, net: ipaddress.IPv4Network) -> bool:
    """Whether *ip* is *net*'s network or broadcast address; a /31 or /32 has neither (it names a link or one camera)."""
    return net.num_addresses > 2 and ip in (net.network_address, net.broadcast_address)


def _no_camera(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Whether no camera can have *ip*: loopback, 0.0.0.0/8, multicast, reserved (255.255.255.255
    included) or link-local. A wide configured network can contain these addresses; this check
    keeps Cannonball from contacting loopback or an address no camera has."""
    return ip.is_loopback or ip in THIS_NETWORK or ip.is_multicast or ip.is_reserved or ip.is_link_local


_last = Lan({}, ())  # the last network read, kept while the system cannot be asked
_warned: set[str] = set()  # kinds of error already logged


def current(configured: tuple[ipaddress.IPv4Network, ...] = ()) -> Lan:
    """The local network now, with *configured*, the networks setting."""
    global _last
    try:
        _last = _read()
    except Exception as e:  # noqa: BLE001 - a system call failing must not stop the supervisor
        _warn_unreadable(type(e).__name__, str(e))
    return Lan(_last.interfaces, _last.networks, configured)


def _warn_unreadable(kind: str, message: str) -> None:
    """Warn once per kind of error; the message can differ on every call (it may hold an object address)."""
    if kind not in _warned:
        _warned.add(kind)
        log.warning("cannot read this computer's network interfaces (%s: %s)", kind, message)


def _read() -> Lan:
    adapters = ifaddr.get_adapters()  # only interfaces with an address
    hardware = _hardware(frozenset(a.name for a in adapters))
    interfaces: dict[int, str] = {}
    networks: list[ipaddress.IPv4Network] = []
    for a in adapters:
        if a.name not in hardware:
            continue
        for ip in a.ips:
            if not isinstance(ip.ip, str):
                continue  # IPv6: cameras use IPv4
            address = ipaddress.IPv4Interface(f"{ip.ip}/{ip.network_prefix}")
            if address.ip.is_loopback or address.ip.is_link_local or not MIN_PREFIX <= address.network.prefixlen <= MAX_PREFIX:
                continue
            interfaces.setdefault(a.index, ip.ip)
            if address.network not in networks:
                networks.append(address.network)
    return Lan(interfaces, tuple(networks))


def _hardware(names: frozenset[str]) -> frozenset[str]:
    """The hardware interfaces among *names*: on Linux all of them where sysfs cannot tell
    them apart. Raises if the system cannot be asked (an unreadable sysfs included)."""
    if sys.platform == "darwin":
        return names & _mac_hardware(names)
    if not _exists(SYS_NET):
        return names
    hardware = frozenset(n for n in names if _linux_hardware(n.partition(":")[0]))  # "eth0:1" is an address label on eth0
    if hardware or any(_linux_hardware(n) for n in _entries(SYS_NET)):
        return hardware  # possibly none: Wi-Fi or Ethernet is there but has no address
    return names  # a container's own network namespace: sysfs shows no device at all


def _linux_hardware(name: str, seen: frozenset[str] = frozenset()) -> bool:
    """True if interface *name* is backed by a device, or one below it is (a bridge's
    ports, a VLAN's or bond's links); *seen* stops at a cycle of lower_* links."""
    path = SYS_NET / name
    if _exists(path / "device"):
        return True
    lower = [n.removeprefix(LOWER_PREFIX) for n in _entries(path) if n.startswith(LOWER_PREFIX)]
    return any(n not in seen and _linux_hardware(n, seen | {name}) for n in lower)


def _exists(path: Path) -> bool:
    try:
        path.stat()  # follows the link: device -> ../../..
    except ABSENT:
        return False
    return True


def _entries(path: Path) -> list[str]:
    try:
        return [p.name for p in path.iterdir()]
    except ABSENT:
        return []


# Asking takes milliseconds and the answer changes only when an interface comes or
# goes, so it is asked again only when the interface names change. A failure raises,
# and is not cached.
@functools.lru_cache(maxsize=1)
def _mac_hardware(names: frozenset[str]) -> frozenset[str]:
    """BSD names of the hardware interfaces SystemConfiguration knows (SCNetworkInterfaceCopyAll)."""
    cf, sc = _frameworks()
    interfaces = sc.SCNetworkInterfaceCopyAll()
    if not interfaces:
        raise OSError("SCNetworkInterfaceCopyAll failed")
    found = set()
    try:
        for i in range(cf.CFArrayGetCount(interfaces)):
            name = sc.SCNetworkInterfaceGetBSDName(cf.CFArrayGetValueAtIndex(interfaces, i))  # Get rule: not ours to release
            buf = ctypes.create_string_buffer(BSD_NAME_BYTES)
            if name and cf.CFStringGetCString(name, buf, len(buf), CF_STRING_ENCODING_UTF8):
                found.add(buf.value.decode())
    finally:
        cf.CFRelease(interfaces)  # Copy rule: ours
    return frozenset(found)


@functools.cache
def _frameworks() -> tuple[ctypes.CDLL, ctypes.CDLL]:
    """CoreFoundation and SystemConfiguration, with the signatures used here."""
    cf = ctypes.CDLL(ctypes.util.find_library("CoreFoundation"))
    sc = ctypes.CDLL(ctypes.util.find_library("SystemConfiguration"))
    sc.SCNetworkInterfaceCopyAll.restype = ctypes.c_void_p
    sc.SCNetworkInterfaceGetBSDName.restype = ctypes.c_void_p
    sc.SCNetworkInterfaceGetBSDName.argtypes = [ctypes.c_void_p]
    cf.CFArrayGetCount.restype = ctypes.c_long
    cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
    cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
    cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
    cf.CFStringGetCString.restype = ctypes.c_bool
    cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    cf.CFRelease.restype = None
    return cf, sc
