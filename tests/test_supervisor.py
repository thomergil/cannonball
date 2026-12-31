"""The daemon end to end: real supervisor, real worker processes, fake camera on 127.0.0.1."""

import ipaddress
import threading
import time

import pytest
from conftest import GUID, images
from fakecam import FakeCamera

from cannonball import __main__ as main_module
from cannonball import canon, consts, lan
from cannonball.__main__ import Hosts, Supervisor, setup_logging

pytestmark = pytest.mark.usefixtures("loopback_lan")


def start(cfg, once=True):
    queue, listener = setup_logging(cfg, verbose=False)
    sup = Supervisor(cfg, queue, once=once)
    thread = threading.Thread(target=sup.run, daemon=True)
    thread.start()
    return sup, thread, listener


def stop(sup, thread, listener, timeout=60):
    thread.join(timeout)
    finished = not thread.is_alive()
    sup.stop.set()
    thread.join(10)
    listener.stop()
    return finished


def test_daemon_receives_everything(cfg_for):
    imgs = images(300_000, 5, 70_000)
    with FakeCamera(GUID, imgs) as cam:
        cfg = cfg_for(cam.port, hosts=["127.0.0.1"])
        sup, thread, listener = start(cfg)
        assert stop(sup, thread, listener), "no complete session within 60 s"
    assert cam.acked == [img.handle for img in imgs]
    assert sup.status.snapshot.last_session.count == 3


def test_hung_worker_is_killed_and_retried(cfg_for):
    imgs = images(200_000)
    # The image's own info: the first two are part of setup.
    with FakeCamera(GUID, imgs, hang_on=(canon.OBJECT_INFO, 3)) as cam:
        # The worker itself would wait 30 s; the supervisor must not.
        cfg = cfg_for(cam.port, hosts=["127.0.0.1"], **{"timing.op_timeout": 30, "timing.read_timeout": 1, "timing.stall_timeout": 1.5, "timing.connect_timeout": 1})
        started = time.monotonic()
        sup, thread, listener = start(cfg)
        assert stop(sup, thread, listener)
        assert time.monotonic() - started < 20
    assert cam.sessions == 2
    assert cam.acked == [imgs[0].handle]



def test_session_failures_are_retried(cfg_for):
    imgs = images(150_000, 10)
    with FakeCamera(GUID, imgs, drop_after=100_000) as cam:
        cfg = cfg_for(cam.port, hosts=["127.0.0.1"])
        sup, thread, listener = start(cfg)
        assert stop(sup, thread, listener)
    assert cam.sessions >= 2
    assert cam.acked == [img.handle for img in imgs]


def test_session_errors_reach_the_status(cfg_for):
    with FakeCamera(GUID, images(100), fail_on={0x913D: 0x2002}) as cam:
        cfg = cfg_for(cam.port, hosts=["127.0.0.1"])
        sup, thread, listener = start(cfg, once=False)
        deadline = time.monotonic() + 15
        while not sup.status.snapshot.error and time.monotonic() < deadline:
            time.sleep(0.1)
        stop(sup, thread, listener, timeout=0)
    assert (sup.status.snapshot.error or "").startswith("session failed: setup failed")


def test_remembered_hosts_are_capped_and_configured_ones_kept(cfg_for):
    cfg = cfg_for(hosts=["127.0.0.1"])
    hosts = Hosts(cfg)
    found = [f"127.0.1.{i}" for i in range(consts.REMEMBERED_HOSTS + 3)]
    assert all(hosts.add(h) for h in found)
    assert not hosts.add(found[-1]) and not hosts.add("127.0.0.1")  # known already
    kept = ["127.0.0.1", *found[-consts.REMEMBERED_HOSTS :]]
    assert list(hosts) == kept
    assert list(Hosts(cfg_for(hosts=["127.0.0.1"]))) == kept  # and across runs


def test_remembered_hosts_are_kept_whatever_the_network(cfg_for):
    cfg = cfg_for(hosts=["127.0.0.1", "127.0.0.1"])
    cfg.state_dir.mkdir(parents=True)
    (cfg.state_dir / consts.STATE_HOSTS).write_text('["192.168.1.50", "127.0.1.1", 7]')
    assert list(Hosts(cfg)) == ["127.0.0.1", "192.168.1.50", "127.0.1.1"]


def test_configured_hosts_that_are_not_addresses_are_ignored(cfg_for, caplog):
    cfg = cfg_for(hosts=["camera.local", "::1", "127.0.0.1"])
    cfg.state_dir.mkdir(parents=True)
    (cfg.state_dir / consts.STATE_HOSTS).write_text('["printer.local", "127.0.1.1"]')
    assert list(Hosts(cfg)) == ["127.0.0.1", "127.0.1.1"]
    assert "ignoring 'camera.local' in hosts" in caplog.text and "ignoring '::1' in hosts" in caplog.text


def test_one_network_snapshot_per_tick(cfg_for, monkeypatch):
    snapshots = []

    def current(camera_networks=()):
        snapshots.append(lan.Lan({len(snapshots): "127.0.0.1"}, (ipaddress.IPv4Network("127.0.0.0/8"),), tuple(camera_networks)))
        return snapshots[-1]

    monkeypatch.setattr(lan, "current", current)
    monkeypatch.setattr(main_module, "ping", lambda host, timeout: False)
    seen = []

    class Spy:
        def alive(self, local):
            seen.append(local)
            return False

        def restart(self, local):
            seen.append(local)

        def announce(self):
            pass

    sup = Supervisor(cfg_for(hosts=["127.0.0.1"]), None, once=False)
    check_host = sup.check_host
    monkeypatch.setattr(sup, "check_host", lambda host, local, busy: seen.append(local) or check_host(host, local, busy))
    sup.discovery = Spy()
    sup.tick()
    assert len(snapshots) == 1 and len(seen) == 3 and all(local is snapshots[0] for local in seen)


def test_a_failed_announce_does_not_stop_sessions(cfg_for, monkeypatch, caplog):
    started = []
    monkeypatch.setattr(main_module, "ping", lambda host, timeout: True)

    class Failing:
        def alive(self, local):
            return True

        def announce(self):
            time.sleep(0.05)  # announcing takes time; the next restart counts from its end
            raise RuntimeError("event loop blocked")

    sup = Supervisor(cfg_for(hosts=["127.0.0.1"], advertise=True), None, once=False)
    monkeypatch.setattr(sup, "start_worker", started.append)
    sup.discovery = Failing()
    before = time.monotonic()
    sup.tick()
    assert started == ["127.0.0.1"]
    assert "could not announce this computer: RuntimeError('event loop blocked')" in caplog.text
    assert sup.next_restart >= before + 0.05 + consts.DISCOVERY_RETRY


def test_addresses_off_the_local_network_are_not_contacted(cfg_for, monkeypatch, loopback_lan):
    pinged = []
    monkeypatch.setattr(main_module, "ping", lambda host, timeout: pinged.append(host) or True)
    sup = Supervisor(cfg_for(hosts=["127.0.0.1", "192.168.1.50"]), None, once=False)
    sup.up["192.168.1.50"] = True  # it was up on the previous network
    for host in sup.hosts:
        sup.check_host(host, loopback_lan, busy=True)
    assert pinged == ["127.0.0.1"]
    assert sup.up == {"127.0.0.1": True, "192.168.1.50": True}  # one miss: it may still come back
    for _ in range(sup.cfg.ping_misses):
        sup.check_host("192.168.1.50", loopback_lan, busy=True)
    assert not sup.up["192.168.1.50"]


def test_an_allowed_routed_camera_can_be_contacted(cfg_for, monkeypatch, loopback_lan):
    pinged, started = [], []
    monkeypatch.setattr(main_module, "ping", lambda host, timeout: pinged.append(host) or True)
    sup = Supervisor(cfg_for(hosts=["192.168.1.50"], camera_networks=["192.168.1.0/24"]), None, once=False)
    monkeypatch.setattr(sup, "start_worker", started.append)
    scoped = lan.current(sup.cfg.camera_networks)
    assert sup.check_host("192.168.1.50", scoped, busy=False)
    assert pinged == ["192.168.1.50"]
    assert started == ["192.168.1.50"]


def test_no_session_with_a_camera_off_the_local_network(cfg_for, monkeypatch, loopback_lan, caplog):
    started = []
    monkeypatch.setattr(main_module, "ping", lambda host, timeout: True)
    sup = Supervisor(cfg_for(hosts=["192.168.1.50"]), None, once=False)
    monkeypatch.setattr(sup, "start_worker", started.append)
    sup.up["192.168.1.50"] = True  # it was up on the previous network, and still counts as up for a few misses
    assert not sup.check_host("192.168.1.50", loopback_lan, busy=False)
    assert not sup.check_host("192.168.1.50", loopback_lan, busy=False)
    assert started == []
    assert caplog.text.count("192.168.1.50: outside local and allowed camera networks (127.0.0.0/8); not contacting it") == 1
    home = lan.Lan({1: "192.168.1.2"}, (ipaddress.IPv4Network("192.168.1.0/24"),))
    assert sup.check_host("192.168.1.50", home, busy=False) and started == ["192.168.1.50"]
    sup.check_host("192.168.1.50", loopback_lan, busy=True)
    assert caplog.text.count("outside local and allowed camera networks") == 2  # told again after it was back
