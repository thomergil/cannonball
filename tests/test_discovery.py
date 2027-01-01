import ipaddress
import os
import shutil
import socket
import subprocess
import sys
import threading
import uuid
from types import SimpleNamespace

import pytest
from conftest import GUID, make_config

from cannonball import consts, discovery, lan


def test_computer_txt():
    txt = discovery.computer_txt("0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d", "desk")
    assert txt[consts.COMPUTER_TXT_GUID] == "0A1B2C3D-4E5F-4A6B-8C7D-9E0F1A2B3C4D"
    assert txt[consts.COMPUTER_TXT_NAME] == "desk"
    assert txt["vever.canon.com"] == "0-1801-0101-01-00-00"


@pytest.fixture
def found(tmp_path):
    seen = []
    d = discovery.ZeroconfDiscovery(make_config(tmp_path), lambda address, txt: seen.append(address))  # not started
    d.lan = lan.Lan({4: "10.8.0.10"}, (ipaddress.IPv4Network("10.8.0.0/23"),))
    return d, seen


def test_only_cameras_paired_with_us(found):
    d, seen = found
    d.found("10.8.0.50", {consts.CAMERA_TXT_PAIRED_GUID: str(GUID).upper()})
    d.found("10.8.0.51", {consts.CAMERA_TXT_PAIRED_GUID: str(uuid.uuid4())})
    d.found("10.8.0.52", {consts.COMPUTER_TXT_GUID: str(GUID)})  # a computer, not a camera
    assert seen == ["10.8.0.50"]


def test_only_cameras_on_the_local_network(found):
    d, seen = found
    paired = {consts.CAMERA_TXT_PAIRED_GUID: str(GUID).lower()}
    d.found("198.51.100.25", paired)
    d.found("10.0.0.5", paired)  # private, but not this computer's network
    d.found("10.8.2.9", paired)  # just outside the /23
    d.found("10.8.1.9", paired)
    assert seen == ["10.8.1.9"]


def test_cameras_on_a_configured_network_too(found):
    d, seen = found
    d.lan = lan.Lan(d.lan.interfaces, d.lan.networks, (ipaddress.IPv4Network("198.51.100.0/24"),))
    paired = {consts.CAMERA_TXT_PAIRED_GUID: str(GUID).upper()}
    d.found("198.51.100.25", paired)
    d.found("198.51.101.25", paired)
    assert seen == ["198.51.100.25"]


def test_linux_announces_through_python_zeroconf_even_with_avahi(tmp_path, monkeypatch):
    """A Canon camera ignores avahi-daemon's answers, so a running avahi-daemon must not be used."""
    monkeypatch.setattr(discovery.sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")  # avahi-utils installed
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0))  # avahi-daemon running
    assert isinstance(discovery.create(make_config(tmp_path), lambda address, txt: None), discovery.ZeroconfDiscovery)


TWO_NETWORKS = lan.Lan({2: "192.0.2.10", 3: "198.51.100.10"},
                       (ipaddress.IPv4Network("192.0.2.0/24"), ipaddress.IPv4Network("198.51.100.0/24")))


class FakeNetwork:
    """Stands in for python-zeroconf on one host. Its instances hear one another, as on Linux, where every
    224.0.0.251 packet reaches every socket bound to port 5353, so a probe conflicts with a name any instance holds."""

    def __init__(self):
        self.instances, self.taken = [], set()  # taken: names other hosts use
        self.failing_interface, self.browser_fails, self.register_fails, self.close_fails = None, False, False, None
        self.replay = None  # (zeroconf, name): a cached record the browser hands over before ServiceBrowser() returns

    def zeroconf(self, interfaces, ip_version):
        if interfaces == [self.failing_interface]:
            raise OSError("cannot join the multicast group")
        self.instances.append(FakeZeroconf(self, interfaces))
        return self.instances[-1]

    def browser(self, zc, type_, handlers):
        import zeroconf

        zeroconf.service_type_name(type_, strict=False)  # what ServiceBrowser() checks first
        if self.browser_fails:
            raise RuntimeError("can't start new thread")
        zc.browser = FakeBrowser(handlers)
        if self.replay:
            zc.browser.fire(*self.replay, zeroconf.ServiceStateChange.Added)
        return zc.browser


class FakeZeroconf:
    def __init__(self, network, interfaces):
        self.network, self.interfaces, self.held, self.closed = network, interfaces, {}, False

    def register_service(self, info, allow_name_change=False, cooperating_responders=False):
        if self.network.register_fails:
            raise RuntimeError("event loop blocked")
        if info.key in self.held:
            raise RuntimeError("ServiceNameAlreadyRegistered")
        n = 2
        while not cooperating_responders and (info.get_name() in self.network.taken
                                              or any(info.key in z.held for z in self.network.instances)):
            if not allow_name_change:
                raise RuntimeError("NonUniqueNameException")
            info.name, n = f"testhost-{n}.{info.type}", n + 1
        self.held[info.key] = info

    def unregister_service(self, info):
        self.held.pop(info.key, None)

    def close(self):
        if self.interfaces == [self.network.close_fails]:
            raise RuntimeError("event loop blocked")
        self.held, self.closed = {}, True


class FakeBrowser:
    def __init__(self, handlers):
        [self.handler] = handlers
        self.waiting, self.alive, self.cancelled = 0, True, False  # waiting: records queued behind the one handled
        self.on_cancel = lambda: None  # what happens while cancel() waits for the browser thread
        self.queue = SimpleNamespace(qsize=lambda: self.waiting)

    def fire(self, zc, name, state_change):
        """Hand a record to the handler as ServiceBrowser does: by keyword."""
        self.handler(zeroconf=zc, service_type=discovery.ZEROCONF_TYPE, name=name, state_change=state_change)

    def is_alive(self):
        return self.alive

    def cancel(self):
        self.cancelled = True
        self.on_cancel()


@pytest.fixture
def network(monkeypatch):
    """python-zeroconf replaced by a FakeNetwork on this host; returns the network."""
    import zeroconf

    net = FakeNetwork()
    monkeypatch.setattr(zeroconf, "Zeroconf", net.zeroconf)
    monkeypatch.setattr(zeroconf, "ServiceBrowser", net.browser)
    return net


def names(network):
    return [[info.get_name() for info in z.held.values()] for z in network.instances]


def test_each_interface_announces_only_its_own_address(tmp_path, network):
    """RFC 6762 section 6.2: never announce an address on an interface where it is not valid."""
    d = discovery.ZeroconfDiscovery(make_config(tmp_path), lambda address, txt: None)
    d.start(TWO_NETWORKS)
    d.announce()
    assert [z.interfaces for z in network.instances] == [["192.0.2.10"], ["198.51.100.10"]]
    assert [[info.parsed_addresses() for info in z.held.values()] for z in network.instances] == [[["192.0.2.10"]], [["198.51.100.10"]]]


def test_the_name_holds_across_announcements(tmp_path, network):
    d = discovery.ZeroconfDiscovery(make_config(tmp_path), lambda address, txt: None)
    d.start(TWO_NETWORKS)
    for _ in range(3):
        d.announce()
        assert names(network) == [["testhost"], ["testhost"]]


def test_a_name_in_use_is_replaced_on_every_interface(tmp_path, network):
    """The first instance probes and takes another name; the others publish that name as cooperating responders."""
    network.taken = {"testhost"}
    d = discovery.ZeroconfDiscovery(make_config(tmp_path), lambda address, txt: None)
    d.start(TWO_NETWORKS)
    d.announce()
    d.announce()
    assert names(network) == [["testhost-2"], ["testhost-2"]]


def test_a_failed_start_is_retried_and_closes_what_started(tmp_path, network):
    network.failing_interface = "198.51.100.10"
    d = discovery.ZeroconfDiscovery(make_config(tmp_path), lambda address, txt: None)
    with pytest.raises(OSError):
        d.restart(TWO_NETWORKS)
    assert not d.alive(TWO_NETWORKS)
    d.announce()  # the supervisor keeps announcing between retries
    network.failing_interface = None
    d.restart(TWO_NETWORKS)
    assert d.alive(TWO_NETWORKS) and network.instances[0].closed and len(network.instances) == 3


def test_a_failed_browser_does_not_leak_its_zeroconf(tmp_path, network):
    network.browser_fails = True
    d = discovery.ZeroconfDiscovery(make_config(tmp_path), lambda address, txt: None)
    with pytest.raises(RuntimeError):
        d.start(TWO_NETWORKS)
    d.close()
    assert [z.closed for z in network.instances] == [True]


@pytest.mark.parametrize("failing", ["192.0.2.10", "198.51.100.10"])
def test_close_stops_every_browser_and_instance_even_if_one_fails(tmp_path, network, failing):
    network.close_fails = failing
    d = discovery.ZeroconfDiscovery(make_config(tmp_path), lambda address, txt: None)
    d.start(TWO_NETWORKS)
    d.announce()
    with pytest.raises(RuntimeError):
        d.close()
    assert [z.browser.cancelled for z in network.instances] == [True, True]
    assert [z.closed for z in network.instances if z.interfaces != [failing]] == [True]


def test_a_browser_that_fails_to_stop_still_closes_its_instance(tmp_path, network):
    d = discovery.ZeroconfDiscovery(make_config(tmp_path), lambda address, txt: None)
    d.start(TWO_NETWORKS)
    network.instances[0].browser.on_cancel = lambda: (_ for _ in ()).throw(RuntimeError("cannot join the thread"))
    with pytest.raises(RuntimeError):
        d.close()
    assert [z.closed for z in network.instances] == [True, True]


def test_a_stopped_browser_restarts_discovery(tmp_path, network):
    d = discovery.ZeroconfDiscovery(make_config(tmp_path), lambda address, txt: None)
    d.start(TWO_NETWORKS)
    assert d.alive(TWO_NETWORKS)
    network.instances[1].browser.alive = False
    assert not d.alive(TWO_NETWORKS)


CAMERA = f"EOS90D_000001.{discovery.ZEROCONF_TYPE}"


@pytest.fixture
def camera_record():
    """A python-zeroconf stand-in with a paired camera's record cached, the record having an IPv6 and an IPv4
    address, and the list of timeouts its get_service_info() was called with."""
    import zeroconf
    from zeroconf._cache import DNSCache

    info = zeroconf.ServiceInfo(discovery.ZEROCONF_TYPE, CAMERA, port=15740, server="EOS90D_000001.local.",
                                addresses=[socket.inet_pton(socket.AF_INET6, "2001:db8::50"), socket.inet_aton("198.51.100.50")],
                                properties={consts.CAMERA_TXT_PAIRED_GUID: str(GUID).lower(), "flag": None})
    cache = DNSCache()
    cache.async_add_records([info.dns_pointer(), info.dns_service(), info.dns_text(), *info.dns_addresses()])
    asked = []  # timeouts of the questions sent to the network

    def get_service_info(type_, name, timeout=3000, question_type=None):
        zeroconf.ServiceInfo(type_, name)  # raises for a name not of the type, as the real one does
        asked.append(timeout)
        return info if name == CAMERA else None

    return SimpleNamespace(cache=cache, get_service_info=get_service_info), asked


def test_the_browser_reports_a_paired_camera(tmp_path, network, camera_record, caplog):
    from zeroconf import BadTypeInNameException, ServiceStateChange

    seen = []
    d = discovery.ZeroconfDiscovery(make_config(tmp_path), lambda address, txt: seen.append((address, txt)))
    d.start(TWO_NETWORKS)
    browser = network.instances[1].browser
    zc, asked = camera_record

    def malformed(*args, **kwargs):
        raise BadTypeInNameException("any host can send one")

    browser.fire(zc, CAMERA, ServiceStateChange.Added)
    browser.fire(zc, CAMERA, ServiceStateChange.Removed)
    browser.fire(zc, f"gone.{discovery.ZEROCONF_TYPE}", ServiceStateChange.Updated)
    browser.fire(SimpleNamespace(get_service_info=malformed), CAMERA, ServiceStateChange.Added)
    assert seen == [("198.51.100.50", {consts.CAMERA_TXT_PAIRED_GUID: str(GUID).lower(), "flag": ""})]
    assert asked == [consts.RESOLVE_TIMEOUT * 1000] * 2  # milliseconds
    assert "not on the local network" not in caplog.text  # only the IPv4 address reaches found()


def test_records_that_wait_come_from_the_cache_only(tmp_path, network, camera_record):
    """Records that never resolve must not hold up the camera's, so while other records wait in the browser's
    queue, each one is read from the cache and no question is sent."""
    from zeroconf import ServiceStateChange

    seen = []
    d = discovery.ZeroconfDiscovery(make_config(tmp_path), lambda address, txt: seen.append(address))
    d.start(TWO_NETWORKS)
    browser = network.instances[0].browser
    browser.waiting = 1
    zc, asked = camera_record
    browser.fire(zc, f"never-resolves.{discovery.ZEROCONF_TYPE}", ServiceStateChange.Added)
    browser.fire(zc, CAMERA, ServiceStateChange.Added)
    assert seen == ["198.51.100.50"] and asked == []


def test_records_before_the_browser_is_ready_come_from_the_cache(tmp_path, network, camera_record):
    seen = []
    zc, asked = camera_record
    network.replay = (zc, CAMERA)
    d = discovery.ZeroconfDiscovery(make_config(tmp_path), lambda address, txt: seen.append(address))
    d.start(TWO_NETWORKS)
    assert seen == ["198.51.100.50"] * 2 and asked == []


def test_closing_stops_resolving(tmp_path, network, camera_record):
    from zeroconf import ServiceStateChange

    seen = []
    d = discovery.ZeroconfDiscovery(make_config(tmp_path), lambda address, txt: seen.append(address))
    d.start(TWO_NETWORKS)
    browser = network.instances[0].browser
    d.close()
    zc, asked = camera_record
    for waiting in (0, 1):  # queued before the browser stopped: cancel() joins after them
        browser.waiting = waiting
        browser.fire(zc, CAMERA, ServiceStateChange.Added)
    assert asked == [] and seen == []


def test_closing_stops_resolving_on_every_interface_first(tmp_path, network, camera_record):
    """While close() waits for one browser, the others must already have stopped resolving."""
    from zeroconf import ServiceStateChange

    seen = []
    d = discovery.ZeroconfDiscovery(make_config(tmp_path), lambda address, txt: seen.append(address))
    d.start(TWO_NETWORKS)
    zc, asked = camera_record
    first, second = (z.browser for z in network.instances)
    second.on_cancel = first.on_cancel = lambda: [b.fire(zc, CAMERA, ServiceStateChange.Added) for b in (first, second)]
    d.close()
    assert asked == [] and seen == []


def test_a_malformed_record_does_not_stop_browsing(tmp_path, network, camera_record):
    """Any host can send a PTR record whose name is not of the browsed type; python-zeroconf's
    ServiceInfo() then raises BadTypeInNameException, on the cache path as well as the network one."""
    from zeroconf import ServiceStateChange

    seen = []
    d = discovery.ZeroconfDiscovery(make_config(tmp_path), lambda address, txt: seen.append(address))
    d.start(TWO_NETWORKS)
    browser = network.instances[0].browser
    zc, asked = camera_record
    for waiting in (0, 1):
        browser.waiting = waiting
        browser.fire(zc, "printer._ipp._tcp.local.", ServiceStateChange.Added)
    browser.waiting = 0
    browser.fire(zc, CAMERA, ServiceStateChange.Added)
    assert seen == ["198.51.100.50"]


def test_a_failed_announce_restarts_every_instance(tmp_path, network):
    d = discovery.ZeroconfDiscovery(make_config(tmp_path), lambda address, txt: None)
    d.start(TWO_NETWORKS)
    network.register_fails = True
    with pytest.raises(RuntimeError):
        d.announce()
    assert not d.alive(TWO_NETWORKS) and all(z.closed for z in network.instances)
    network.register_fails = False
    d.restart(TWO_NETWORKS)
    d.announce()
    assert names(network)[2:] == [["testhost"], ["testhost"]]


# Query bytes captured from an EOS 90D looking for its computer: ID 0, flags 0, one QM question
# (RFC 6762 section 5.4) for PTR _autosendimages._tcp.local.
CAMERA_QUERY = bytes.fromhex("0000000000010000000000000f5f6175746f73656e64696d61676573045f746370056c6f63616c00000c0001")


def test_answer_the_camera_accepts(tmp_path, network):
    """python-zeroconf's own answer to the camera's query, built from what announce() publishes.

    An EOS 90D reads the SRV, TXT and address records only from the additional
    section and uses the first address, which must be IPv4. It ignores
    avahi-daemon's answer, which puts every record in the answer section and the
    IPv6 address first. The test calls python-zeroconf's private answer code,
    which a new release can change: after upgrading python-zeroconf, run it and
    check that a camera still finds this computer.
    """
    import zeroconf
    from zeroconf._cache import DNSCache
    from zeroconf._handlers.answers import construct_outgoing_multicast_answers
    from zeroconf._handlers.query_handler import QueryHandler
    from zeroconf._history import QuestionHistory
    from zeroconf._services.registry import ServiceRegistry

    cfg = make_config(tmp_path)
    d = discovery.ZeroconfDiscovery(cfg, lambda address, txt: None)
    d.start(lan.Lan({2: "192.0.2.10"}, (ipaddress.IPv4Network("192.0.2.0/24"),)))
    d.announce()
    [info] = network.instances[0].held.values()

    registry = ServiceRegistry()
    registry.async_add(info)
    responder = QueryHandler(SimpleNamespace(registry=registry, cache=DNSCache(), question_history=QuestionHistory(),
                                             out_queue=None, out_delay_queue=None))
    answers = responder.async_response([zeroconf.DNSIncoming(CAMERA_QUERY)], False)
    assert not answers.ucast  # the camera asks from port 5353, so the answer is multicast (RFC 6762 section 6.7)
    sent = {**answers.mcast_now, **answers.mcast_aggregate, **answers.mcast_aggregate_last_second}
    [packet] = construct_outgoing_multicast_answers(sent).packets()
    reply = zeroconf.DNSIncoming(packet)
    records = reply.answers()
    answer, additional = records[:reply.num_answers], records[reply.num_answers:]

    assert [(type(r), r.alias) for r in answer] == [(zeroconf.DNSPointer, info.name)]
    services = [r for r in additional if isinstance(r, zeroconf.DNSService)]
    texts = [r for r in additional if isinstance(r, zeroconf.DNSText)]
    addresses = [r for r in additional if isinstance(r, zeroconf.DNSAddress)]
    assert [(r.port, r.server) for r in services] == [(cfg.announce_port, "testhost-cannonball.local.")]
    assert [zeroconf.ServiceInfo(info.type, info.name, properties=r.text).decoded_properties for r in texts] == [d.txt]
    assert [str(ipaddress.ip_address(r.address)) for r in addresses] == ["192.0.2.10"]  # IPv4 only, so IPv4 comes first


@pytest.mark.skipif(sys.platform != "darwin", reason="mDNSResponder")
@pytest.mark.skipif(bool(os.environ.get("CI")), reason="needs mDNS on a private network; CI runners do not reliably have it")
def test_mac_round_trip(tmp_path):
    """Publish a camera-like record through mDNSResponder and find it again."""
    from cannonball import dnssd

    cfg = make_config(tmp_path)
    interfaces = sorted(lan.current().interfaces)
    if not interfaces:
        pytest.skip("no Wi-Fi or Ethernet network")
    seen = threading.Event()
    addresses = []

    def on_camera(address, txt):
        addresses.append(address)
        seen.set()

    finder = discovery.MacDiscovery(cfg, on_camera)
    finder.start(lan.current())
    service = dnssd.Service()
    camera = dnssd.Registration(service, f"cannonball-test-{uuid.uuid4().hex[:8]}", 15740,
                                {consts.CAMERA_TXT_PAIRED_GUID: str(GUID).upper()}, interfaces)
    camera.start()
    try:
        assert seen.wait(10), "record not found"
        assert all(a in finder.lan for a in addresses)
        assert finder.alive(lan.current())
    finally:
        camera.stop()
        service.close()
        finder.close()


class FakeDnssd:
    """dnssd for MacDiscovery without mDNSResponder; refuse() is a Local Network refusal of the current browse."""

    def __init__(self):
        self.services = []

    def Service(self, on_denied):
        service = SimpleNamespace(on_denied=on_denied, failed=threading.Event(), close=lambda: None)
        self.services.append(service)
        return service

    def Registration(self, *args):
        return SimpleNamespace(start=lambda: None, stop=lambda: None)

    def Browser(self, *args):
        return SimpleNamespace(start=lambda: None)

    def refuse(self):
        self.services[-1].on_denied()


def test_a_refusal_is_kept_while_the_browse_restarts(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(discovery.time, "monotonic", lambda: clock[0])
    finder = discovery.MacDiscovery(make_config(tmp_path), lambda address, txt: None)
    finder.dnssd = dnssd = FakeDnssd()
    local = lan.Lan({4: "10.8.0.61"}, (ipaddress.IPv4Network("10.8.0.0/24"),))
    finder.start(local)
    assert not finder.denied()
    dnssd.refuse()
    assert finder.denied() and finder.alive(local)
    clock[0] += consts.LOCAL_NETWORK_RECHECK
    assert finder.denied() and not finder.alive(local)  # time to ask again
    finder.restart(local)
    assert finder.denied() and finder.alive(local)  # the new browse has not answered yet
    clock[0] += 1
    dnssd.refuse()
    clock[0] += consts.LOCAL_NETWORK_RECHECK - 1
    assert finder.denied()
    finder.restart(local)
    clock[0] += consts.LOCAL_NETWORK_RECHECK  # the user allowed access: no refusal this time
    assert not finder.denied() and finder.alive(local)


class Recorder(discovery.Discovery):
    """A backend that only counts starts; healthy unless told otherwise."""

    RESPONDER = "the recorder"

    def __init__(self, cfg):
        super().__init__(cfg, lambda address, txt: None)
        self.calls, self.healthy = [], True

    def _start(self):
        self.calls.append("start")

    def _healthy(self):
        return self.healthy

    def announce(self):
        pass

    def close(self):
        self.calls.append("close")


def test_restarts_when_the_local_network_changes(tmp_path):
    d = Recorder(make_config(tmp_path))
    offline = lan.Lan({}, ())
    d.start(offline)  # before Wi-Fi is up
    assert d.alive(offline)
    joined = lan.Lan({4: "10.9.1.20"}, (ipaddress.IPv4Network("10.9.1.0/24"),))
    assert not d.alive(joined)
    d.restart(joined)
    assert d.alive(joined) and d.calls == ["start", "close", "start"] and d.lan == joined
    readdressed = lan.Lan({4: "10.9.1.21"}, joined.networks)  # a new address on the same interface
    assert not d.alive(readdressed)
    widened = lan.Lan(joined.interfaces, (ipaddress.IPv4Network("10.9.0.0/23"),))  # same address, wider subnet
    assert not d.alive(widened)
    d.restart(widened)
    assert "10.9.0.9" in d.lan
    d.healthy = False
    assert not d.alive(widened)


def test_start_logs_the_responder_and_interfaces(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(discovery.socket, "if_indextoname", lambda index: {7: "eth0"}[index])
    caplog.set_level("INFO", logger=discovery.__name__)
    Recorder(make_config(tmp_path)).start(lan.Lan({7: "10.8.0.61"}, (ipaddress.IPv4Network("10.8.0.0/24"),)))
    assert "mDNS through the recorder" in caplog.text
    assert "local network: 10.8.0.0/24, on eth0 10.8.0.61" in caplog.text


def test_start_warns_about_configured_networks_outside_the_local_one(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(discovery.socket, "if_indextoname", lambda index: {7: "eth0"}[index])
    local = ipaddress.IPv4Network("10.8.0.0/24")
    Recorder(make_config(tmp_path)).start(lan.Lan({7: "10.8.0.61"}, (local,), (local,)))
    assert [r for r in caplog.records if r.levelname == "WARNING"] == []  # a networks line naming the local network
    Recorder(make_config(tmp_path)).start(lan.Lan({7: "10.8.0.61"}, (local,), (local, ipaddress.IPv4Network("198.51.100.0/24"))))
    assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == [
        "the networks setting lets Cannonball find and contact cameras on 198.51.100.0/24, outside the local network;"
        " remove any of these with no camera on it"]


def test_start_without_an_interface_names_the_responder(tmp_path, caplog):
    caplog.set_level("INFO", logger=discovery.__name__)
    Recorder(make_config(tmp_path)).start(lan.Lan({}, ()))
    assert "mDNS through the recorder" in caplog.text and "no Wi-Fi or Ethernet network yet" in caplog.text


def test_interface_gone_is_logged_by_index(monkeypatch):
    def gone(index):
        raise OSError("no such device")

    monkeypatch.setattr(discovery.socket, "if_indextoname", gone)
    assert discovery._interface_name(7) == "7"


def test_every_record_is_logged(found, caplog):
    d, seen = found
    caplog.set_level("DEBUG", logger=discovery.__name__)
    d.found("10.8.0.60", {consts.CAMERA_TXT_PAIRED_GUID: "someone else", "vever.canon.com": "1-0000-0000-00-00-00"})
    assert seen == []
    assert "mDNS record from 10.8.0.60" in caplog.text and "1-0000-0000-00-00-00" in caplog.text


@pytest.mark.parametrize("name, host", [
    ("desk", "desk-cannonball.local."),
    ("Studio Mac (2)", "Studio-Mac-2-cannonball.local."),
    ("café", "caf-cannonball.local."),
    ("日本", "cannonball.local."),
    ("x" * 63, "x" * 52 + "-cannonball.local."),
])
def test_the_record_has_a_host_name_of_its_own(name, host):
    """Never the computer's own host name, which avahi-daemon answers for; always one valid DNS label."""
    assert discovery.host_name(name) == host


def test_zeroconf_waits_quietly_for_an_interface(tmp_path, caplog):
    cfg = make_config(tmp_path)
    offline = lan.Lan({}, ())
    d = discovery.ZeroconfDiscovery(cfg, lambda address, txt: None)
    d.start(offline)
    assert d.alive(offline)  # nothing to restart until an interface appears
    d.announce()
    assert caplog.text.count("no Wi-Fi or Ethernet network") == 1


@pytest.mark.skipif(sys.platform != "darwin", reason="mDNSResponder")
def test_dnssd_service_closes_after_its_thread_failed():
    from cannonball import dnssd

    service = dnssd.Service()
    wake = (service._wake_r, service._wake_w)
    released = []
    service.lib = SimpleNamespace(DNSServiceRefDeallocate=released.append)
    held_r, held_w = os.pipe()  # stands in for an operation's socket

    def fail():
        raise RuntimeError("boom")

    service.call(lambda: service._ops.__setitem__(held_r, dnssd._Op("ref", None)))
    service.call(fail)
    assert service.failed.wait(1)
    service._thread.join(1)
    service.close()  # must not touch closed or reused descriptors
    for fd in wake:
        with pytest.raises(OSError):
            os.fstat(fd)
    assert released == ["ref"]  # the operation the dead thread held
    os.close(held_r)
    os.close(held_w)
