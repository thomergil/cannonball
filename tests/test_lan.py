import ipaddress
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from cannonball import lan

REAL_HARDWARE = lan._hardware


def adapter(name, index, *addresses):
    ips = []
    for a in addresses:
        ip, _, prefix = a.partition("/")
        ips.append(SimpleNamespace(ip=ip if "." in ip else (ip, 0, 0), network_prefix=int(prefix)))
    return SimpleNamespace(name=name, index=index, ips=ips)


@pytest.fixture(autouse=True)
def fresh_lan(monkeypatch):
    """Each test starts with no network read yet and nothing warned."""
    monkeypatch.setattr(lan, "_last", lan.Lan({}, ()))
    monkeypatch.setattr(lan, "_warned", set())


@pytest.fixture
def adapters(monkeypatch):
    """Fake interfaces; those named "en*" or "eth*" are hardware."""
    now = []
    monkeypatch.setattr(lan.ifaddr, "get_adapters", lambda: list(now))
    monkeypatch.setattr(lan, "_hardware", lambda names: frozenset(n for n in names if n.startswith(("en", "eth"))))
    return now


def test_any_prefix_on_a_hardware_interface(adapters):
    adapters += [
        adapter("en0", 4, "100.64.12.7/10", "fe80::1/64"),  # carrier-grade NAT range; IPv6 is ignored
        adapter("eth1", 5, "203.0.113.7/24"),  # public addresses
        adapter("en2", 6, "10.8.0.10/23", "10.8.0.11/23"),  # two on one subnet
        adapter("en3", 9, "10.0.0.1/4"),  # a netmask no LAN has
        adapter("en4", 10, "10.9.0.5/32", "10.9.0.6/31", "10.9.0.20/24"),  # a failover address first
    ]
    local = lan.current()
    assert local.interfaces == {4: "100.64.12.7", 5: "203.0.113.7", 6: "10.8.0.10", 10: "10.9.0.20"}
    assert local.networks == tuple(map(ipaddress.IPv4Network, ["100.64.0.0/10", "203.0.113.0/24", "10.8.0.0/23", "10.9.0.0/24"]))
    assert "100.127.0.1" in local and "10.8.1.200" in local and "203.0.113.250" in local
    assert "10.8.2.1" not in local and "10.0.0.1" not in local and "not an address" not in local
    assert "10.8.0.0" not in local and "10.8.1.255" not in local  # the subnet's network and broadcast addresses


def test_configured_networks_add_camera_addresses_not_interfaces(adapters):
    adapters.append(adapter("en0", 4, "192.0.2.10/24"))
    local = lan.current((ipaddress.IPv4Network("198.51.100.0/24"),))
    assert local.interfaces == {4: "192.0.2.10"}
    assert local.networks == (ipaddress.IPv4Network("192.0.2.0/24"),)
    assert "198.51.100.25" in local and "192.0.2.25" in local
    assert "198.51.101.25" not in local
    assert "198.51.100.0" not in local and "198.51.100.255" not in local  # the network and broadcast addresses
    assert local.describe() == "192.0.2.0/24"


def test_a_configured_network_can_be_one_camera_or_a_link(adapters):
    local = lan.current((ipaddress.IPv4Network("198.51.100.25/32"), ipaddress.IPv4Network("203.0.113.0/31")))
    assert "198.51.100.25" in local and "203.0.113.0" in local and "203.0.113.1" in local
    assert "198.51.100.26" not in local and "203.0.113.2" not in local


def test_a_configured_slash_30_keeps_out_its_network_and_broadcast_addresses(adapters):
    local = lan.current((ipaddress.IPv4Network("203.0.113.4/30"),))
    assert "203.0.113.5" in local and "203.0.113.6" in local
    assert "203.0.113.4" not in local and "203.0.113.7" not in local


def test_a_wide_configured_network_admits_no_address_a_camera_cannot_have(adapters):
    adapters.append(adapter("en0", 4, "192.168.1.10/24"))
    configured = ["192.168.0.0/16", "127.0.0.0/8", "224.0.0.0/8", "240.0.0.0/8", "169.254.0.0/16", "0.0.0.0/8",
                  "0.0.0.0/32", "255.255.255.255/32"]  # config accepts each of these
    local = lan.current(tuple(map(ipaddress.IPv4Network, configured)))
    assert "192.168.2.50" in local
    for address in ("192.168.1.0", "192.168.1.255", "127.0.0.1", "224.0.0.251", "240.1.2.3", "255.255.255.255",
                    "169.254.1.1", "0.0.0.0", "0.1.2.3", "0.255.255.254"):
        assert address not in local, address


def test_an_unreadable_network_keeps_the_configured_networks(adapters, monkeypatch):
    adapters.append(adapter("en0", 4, "192.0.2.10/24"))
    extra = (ipaddress.IPv4Network("198.51.100.0/24"),)
    known = lan.current(extra)

    def fail():
        raise OSError("no answer")

    monkeypatch.setattr(lan.ifaddr, "get_adapters", fail)
    assert lan.current(extra) == known and "198.51.100.25" in lan.current(extra)


def test_a_configured_network_inside_the_local_one_does_not_widen_it(adapters):
    adapters.append(adapter("en0", 4, "192.0.2.10/24"))
    assert lan.current(tuple(map(ipaddress.IPv4Network, ["192.0.2.128/25", "192.0.2.50/32"]))).beyond() == ()


def test_a_configured_network_inside_the_local_one_keeps_every_local_address(adapters):
    adapters.append(adapter("en0", 4, "192.0.2.10/24"))
    local = lan.current((ipaddress.IPv4Network("192.0.2.0/25"),))
    assert "192.0.2.127" in local and "192.0.2.128" in local  # the /25's edges, but hosts on the local /24


def test_only_configured_networks_outside_the_local_one_widen_it(adapters):
    adapters.append(adapter("en0", 4, "192.168.1.10/24"))
    inside, wider, elsewhere = map(ipaddress.IPv4Network, ["192.168.1.0/24", "192.168.0.0/16", "198.51.100.0/24"])
    assert lan.current((inside, wider, elsewhere)).beyond() == (wider, elsewhere)
    assert lan.current((inside,)).beyond() == ()
    adapters.clear()
    assert lan.current((inside,)).beyond() == (inside,)  # no network yet: every configured one is outside


def test_tunnels_containers_loopback_and_link_local_are_left_out(adapters):
    adapters += [
        adapter("lo0", 1, "127.0.0.1/8"),
        adapter("utun3", 7, "100.100.1.2/32"),  # a VPN
        adapter("docker0", 8, "172.17.0.1/16"),
        adapter("en0", 4, "169.254.20.30/16"),  # self-assigned: no DHCP answer
    ]
    local = lan.current()
    assert local == lan.Lan({}, ())
    assert local.describe() == "no Wi-Fi or Ethernet network"
    assert "172.17.0.2" not in local and "127.0.0.1" not in local


def sysfs(root, devices=(), lower=()):
    """A /sys/class/net with interfaces backed by a device, and lower_* links (upper, lower)."""
    for name in devices:
        (root / name / "device").mkdir(parents=True)
    for upper, low in lower:
        (root / upper).mkdir(parents=True, exist_ok=True)
        (root / low).mkdir(parents=True, exist_ok=True)
        (root / upper / f"lower_{low}").symlink_to(root / low)


def test_linux_hardware(tmp_path, monkeypatch):
    monkeypatch.setattr(lan.sys, "platform", "linux")
    monkeypatch.setattr(lan, "SYS_NET", tmp_path)
    sysfs(tmp_path, devices=["eth0", "eth1", "wlan0"],
          lower=[("br0", "eth0"), ("eth1.10", "eth1"), ("bond0", "eth1"), ("docker0", "veth1"), ("a", "b"), ("b", "a")])
    (tmp_path / "wg0").mkdir()
    names = frozenset(["eth0", "eth1", "wlan0", "br0", "eth1.10", "bond0", "docker0", "veth1", "wg0", "a", "b", "lo"])
    assert lan._hardware(names) == {"eth0", "eth1", "wlan0", "br0", "eth1.10", "bond0"}


def test_linux_address_label_counts_as_its_interface(tmp_path, monkeypatch):
    monkeypatch.setattr(lan.sys, "platform", "linux")
    monkeypatch.setattr(lan, "SYS_NET", tmp_path)
    sysfs(tmp_path, devices=["eth0"])
    (tmp_path / "wg0").mkdir()
    assert lan._hardware(frozenset(["eth0", "eth0:1", "wg0"])) == {"eth0", "eth0:1"}


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any directory")
def test_linux_unreadable_sysfs_is_a_failure_not_every_interface(tmp_path, monkeypatch, adapters):
    monkeypatch.setattr(lan.sys, "platform", "linux")
    monkeypatch.setattr(lan, "SYS_NET", tmp_path)
    monkeypatch.setattr(lan, "_hardware", REAL_HARDWARE)  # the adapters fixture fakes it
    sysfs(tmp_path, devices=["eth0"])
    (tmp_path / "wg0").mkdir()
    adapters += [adapter("eth0", 2, "10.1.2.3/24"), adapter("wg0", 3, "10.9.9.1/24")]
    known = lan.current()
    assert known.interfaces == {2: "10.1.2.3"}
    tmp_path.chmod(0o000)  # a denied read, as under AppArmor
    try:
        assert lan.current() == known
    finally:
        tmp_path.chmod(0o755)


def test_linux_in_a_container_uses_every_interface(tmp_path, monkeypatch):
    """A container's own network namespace shows no device behind its interfaces."""
    monkeypatch.setattr(lan.sys, "platform", "linux")
    monkeypatch.setattr(lan, "SYS_NET", tmp_path)
    for name in ["eth0", "lo"]:
        (tmp_path / name).mkdir()
    assert lan._hardware(frozenset(["eth0", "lo"])) == {"eth0", "lo"}


def test_linux_without_sysfs_uses_every_interface_but_loopback(tmp_path, monkeypatch):
    monkeypatch.setattr(lan.sys, "platform", "linux")
    monkeypatch.setattr(lan, "SYS_NET", tmp_path / "missing")
    monkeypatch.setattr(lan.ifaddr, "get_adapters", lambda: [adapter("lo", 1, "127.0.0.1/8"), adapter("wg0", 2, "10.1.2.3/24")])
    local = lan.current()
    assert local == lan.Lan({2: "10.1.2.3"}, (ipaddress.IPv4Network("10.1.2.0/24"),))
    assert "127.0.0.1" not in local


def test_linux_host_with_its_hardware_down_leaves_out_docker(tmp_path, monkeypatch):
    monkeypatch.setattr(lan.sys, "platform", "linux")
    monkeypatch.setattr(lan, "SYS_NET", tmp_path)
    sysfs(tmp_path, devices=["eth0", "wlan0"])  # there, but with no address: ifaddr leaves them out
    for name in ["lo", "docker0"]:
        (tmp_path / name).mkdir()
    assert lan._hardware(frozenset(["lo", "docker0"])) == frozenset()


@pytest.mark.parametrize("where", ["_hardware", "get_adapters"])
@pytest.mark.parametrize("error", [OSError("no answer"), AttributeError("SCNetworkInterfaceCopyAll")])
def test_an_unreadable_network_keeps_the_last_one(adapters, monkeypatch, caplog, where, error):
    adapters.append(adapter("en0", 4, "10.8.0.10/24"))
    known = lan.current()
    assert known.interfaces == {4: "10.8.0.10"}
    adapters.append(adapter("utun0", 7, "100.100.1.2/24"))  # a VPN comes up: using every interface would take it
    target = (lan, "_hardware") if where == "_hardware" else (lan.ifaddr, "get_adapters")
    working = getattr(*target)

    def fail(*args):
        raise type(error)(f"{error} at {object()}")  # a different message each time

    monkeypatch.setattr(*target, fail)
    assert lan.current() == known and lan.current() == known
    assert caplog.text.count("cannot read this computer's network interfaces") == 1
    monkeypatch.setattr(*target, working)
    adapters.append(adapter("en1", 5, "10.0.0.2/24"))
    assert lan.current().interfaces == {4: "10.8.0.10", 5: "10.0.0.2"}  # read again once it works


def test_a_slash_8_is_a_lan_and_wider_is_not(adapters):
    adapters += [adapter("en0", 4, "10.1.2.3/8"), adapter("en1", 5, "12.0.0.1/7")]
    local = lan.current()
    assert local.networks == (ipaddress.IPv4Network("10.0.0.0/8"),)
    assert "10.200.0.1" in local and "12.0.0.9" not in local


def test_mac_failure_is_asked_again(monkeypatch):
    """A NULL from SystemConfiguration is not kept: the next call asks again."""
    answers = [0, 1]  # NULL, then an array of one interface
    released = []
    sc = SimpleNamespace(SCNetworkInterfaceCopyAll=lambda: answers.pop(0), SCNetworkInterfaceGetBSDName=lambda i: 1)

    def get_c_string(string, buf, size, encoding):
        buf.value = b"en0"
        return True

    cf = SimpleNamespace(CFArrayGetCount=lambda a: 1, CFArrayGetValueAtIndex=lambda a, i: 1,
                         CFStringGetCString=get_c_string, CFRelease=released.append)
    monkeypatch.setattr(lan, "_frameworks", lambda: (cf, sc))
    lan._mac_hardware.cache_clear()
    names = frozenset(["en0", "utun0"])
    try:
        with pytest.raises(OSError):
            lan._mac_hardware(names)
        assert lan._mac_hardware(names) == {"en0"}
        assert released == [1]  # Copy rule: the array is ours to release
    finally:
        lan._mac_hardware.cache_clear()


@pytest.mark.skipif(sys.platform != "darwin", reason="SystemConfiguration")
def test_mac_hardware_leaves_out_loopback_and_tunnels():
    import ifaddr

    names = frozenset(a.name for a in ifaddr.get_adapters())
    hardware = lan._hardware(names)
    assert hardware and hardware <= names
    assert not any(n.startswith(("lo", "utun", "feth", "bridge1", "awdl", "llw", "nan")) for n in hardware)


@pytest.mark.skipif(sys.platform != "darwin", reason="SystemConfiguration")
def test_mac_default_route_interface_is_hardware():
    out = subprocess.run(["route", "-n", "get", "default"], capture_output=True, text=True).stdout
    names = [line.split(":", 1)[1].strip() for line in out.splitlines() if line.strip().startswith("interface:")]
    if not names or names[0].startswith("utun"):
        pytest.skip("no default route over Wi-Fi or Ethernet")
    import ifaddr

    assert names[0] in lan._hardware(frozenset(a.name for a in ifaddr.get_adapters()))
    assert lan.current().interfaces
