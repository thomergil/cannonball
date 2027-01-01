"""Bonjour/mDNS side of Canon "auto send images to computer".

Both sides publish SERVICE_TYPE:

* The computer publishes a record whose sid.canon.com TXT entry is its
  pairing GUID. The camera opens its PTP/IP port only after it hears this
  record announced, and turns Wi-Fi off within seconds if it does not.
* The camera may publish a record whose tid.canon.com entry is the GUID of
  the computer it is paired with. It does not always do so once it has found
  the computer, so this is one source of camera addresses among others.

On macOS, Cannonball announces and browses through mDNSResponder, because the
camera ignores answers from a second responder on the same Mac. On Linux,
Cannonball uses python-zeroconf's own responder, even where avahi-daemon runs.
The camera accepts an answer only if its SRV, TXT and address records are in
the additional section, with an IPv4 address first; avahi-daemon puts every
record in the answer section and the IPv6 address first. This computer is
announced only on the local network, and cameras are accepted only there and on
the configured networks (lan.py).
"""

import contextlib
import logging
import re
import socket
import sys
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable

from . import consts, lan
from .config import Config

log = logging.getLogger(__name__)

OnCamera = Callable[[str, dict[str, str]], None]
ZEROCONF_TYPE = f"{consts.SERVICE_TYPE}.{consts.SERVICE_DOMAIN}"  # the fully qualified type python-zeroconf takes


def computer_txt(guid: str, name: str) -> dict[str, str]:
    """The TXT record Canon Image Transfer Utility 2 publishes for the computer."""
    return {consts.COMPUTER_TXT_GUID: guid.upper(), consts.COMPUTER_TXT_NAME: name, **consts.COMPUTER_TXT}


class Discovery(ABC):
    """Announce this computer on the local network and report paired cameras there and on the configured networks."""

    RESPONDER: str  # what announces and browses, for the log

    def __init__(self, cfg: Config, on_camera: OnCamera):
        self.cfg = cfg
        self.guid = str(cfg.guid).upper()
        self.txt = computer_txt(str(cfg.guid), cfg.name)
        self._on_camera = on_camera
        self.lan = lan.Lan({}, ())  # the local network at the last start()

    def found(self, address: str, txt: dict[str, str]) -> None:
        """Pass on a record if it is a camera paired with us, on the local or a configured network."""
        log.debug("mDNS record from %s: %r", address, txt)  # %r: the record is untrusted
        if txt.get(consts.CAMERA_TXT_PAIRED_GUID, "").upper() != self.guid:
            return  # another computer's record, or a camera paired elsewhere
        if address not in self.lan:
            log.warning("ignoring camera at %r: not on the local network (%s) or in the networks setting", address, self.lan.describe())
            return
        self._on_camera(address, txt)

    def start(self, local: lan.Lan) -> None:
        """Start looking for cameras on *local*, which holds the local network now and the configured networks."""
        self.lan = local
        # .github/workflows/docker.yml matches "mDNS through python-zeroconf" and "local network: ".
        log.info("mDNS through %s", self.RESPONDER)
        if self.lan.networks:
            log.info("local network: %s, on %s", self.lan.describe(),
                     ", ".join(f"{_interface_name(index)} {ip}" for index, ip in sorted(self.lan.interfaces.items())))
        else:
            log.warning("%s yet", self.lan.describe())
        if beyond := self.lan.beyond():
            # Before 0.1.6, a networks line limited Cannonball to those networks; now it adds camera networks.
            log.warning("the networks setting lets Cannonball find and contact cameras on %s, outside the local network; remove any of these with no camera on it",
                        lan.listed(beyond))
        self._start()

    def alive(self, local: lan.Lan) -> bool:
        """False when announcing or browsing has failed or the local network is no longer *local*; the caller then calls restart()."""
        return self.lan == local and self._healthy()

    @abstractmethod
    def _start(self) -> None:
        """Start browsing on self.lan; announcing starts with announce()."""

    @abstractmethod
    def _healthy(self) -> bool:
        """False when announcing or browsing has failed."""

    @abstractmethod
    def announce(self) -> None:
        """(Re)publish this computer's record; the camera reacts to announcements."""

    @abstractmethod
    def close(self) -> None:
        """Stop everything."""

    def restart(self, local: lan.Lan) -> None:
        """Start over on *local* after a failure or a network change; announcing resumes with the next announce()."""
        self.close()
        self.start(local)

    def denied(self) -> bool:
        """True while the system refuses this program Local Network access."""
        return False


class MacDiscovery(Discovery):
    """Through mDNSResponder's DNS-SD API."""

    RESPONDER = "mDNSResponder"

    def __init__(self, cfg: Config, on_camera: OnCamera):
        super().__init__(cfg, on_camera)
        from . import dnssd

        self.dnssd = dnssd
        self.service = None
        self.registration = None
        # The last Local Network refusal, kept across restarts: a restarted browse
        # is refused again only after a moment, and until then access is still missing.
        self.refused_at: float | None = None
        self.browse_started = 0.0

    def _denied(self) -> None:
        self.refused_at = time.monotonic()

    def denied(self) -> bool:
        """True from a refusal until a browse started after it has run LOCAL_NETWORK_RECHECK seconds unrefused."""
        if self.refused_at is None:
            return False
        return self.refused_at >= self.browse_started or time.monotonic() - self.browse_started < consts.LOCAL_NETWORK_RECHECK

    def _start(self) -> None:
        interfaces = sorted(self.lan.interfaces)
        self.browse_started = time.monotonic()
        self.service = self.dnssd.Service(self._denied)
        self.registration = self.dnssd.Registration(self.service, self.cfg.name, self.cfg.announce_port, self.txt, interfaces)
        self.dnssd.Browser(self.service, interfaces, self.found).start()

    def announce(self) -> None:
        self.registration.stop()
        self.registration.start()

    def _healthy(self) -> bool:
        """False after a failure, and LOCAL_NETWORK_RECHECK seconds after this browse was refused
        Local Network access, so that the caller restarts and the new browse checks access again."""
        if self.service is None or self.service.failed.is_set():
            return False
        refused = self.refused_at is not None and self.refused_at >= self.browse_started
        return not (refused and time.monotonic() - self.refused_at >= consts.LOCAL_NETWORK_RECHECK)

    def close(self) -> None:
        service, self.service, self.registration = self.service, None, None
        if service:
            service.close()


class ZeroconfDiscovery(Discovery):
    """python-zeroconf's own responder, one instance per local-network interface.

    RFC 6762 section 6.2 allows an answer to carry only addresses valid on the
    interface it leaves by. python-zeroconf 0.154.0 multicasts each answer on
    every interface an instance is bound to, with every address of the record,
    so each interface gets its own instance whose record holds only that
    interface's address. On Linux each instance still hears every interface's
    queries (IP_MULTICAST_ALL is on by default). A question with the
    unicast-response (QU) bit, or one sent from a port other than 5353, gets a
    unicast reply that can carry another interface's address. The EOS 90D asks
    from port 5353 without the QU bit, so it is answered by multicast.

    The first instance probes for the name and takes another if a host on its
    network already uses it. The others publish the name the first instance
    ended with, without probing, as cooperating responders: the instances hear
    one another, so an instance that probed would hear the first instance's
    record and take another name.
    """

    RESPONDER = "python-zeroconf"

    def __init__(self, cfg: Config, on_camera: OnCamera):
        super().__init__(cfg, on_camera)
        self.responders: list[_Responder] = []

    def _start(self) -> None:
        for index in sorted(self.lan.interfaces):
            # Appended as each one starts, so that close() stops them if a later one fails.
            self.responders.append(_Responder(self.lan.interfaces[index], self.cfg, self.txt, self.found))

    def announce(self) -> None:
        if not self.responders:
            return  # no interface yet
        try:
            for responder in self.responders:
                responder.withdraw()  # every record first, or the lead's probe hears the others' and takes another name
            lead, *others = self.responders
            name = lead.claim(self.cfg.name)
            for responder in others:
                responder.join(name)
        except BaseException:
            self.close()  # alive() is then False, and the supervisor starts every instance again
            raise

    def _healthy(self) -> bool:
        return len(self.responders) == len(self.lan.interfaces) and all(r.browsing() for r in self.responders)

    def close(self) -> None:
        """Close every responder, even if closing one fails; then raise the last failure, with any earlier one chained to it."""
        responders, self.responders = self.responders, []
        for responder in responders:
            responder.closing.set()  # first, so that none starts another resolve while the others close
        with contextlib.ExitStack() as stack:
            for responder in responders:
                stack.callback(responder.close)


def host_name(name: str) -> str:
    """The host name in this computer's python-zeroconf record: *name* in letters, digits and hyphens,
    then "-cannonball". The computer's own host name belongs to its system responder, such as
    avahi-daemon; the record's single IPv4 address, and the goodbye sent each time the record is
    withdrawn, would contradict that responder's records for it."""
    suffix = f"-{consts.PACKAGE}"
    label = re.sub(r"[^A-Za-z0-9-]+", "-", name).strip("-")[: 63 - len(suffix)]  # a DNS label holds 63 bytes
    return f"{label}{suffix}.{consts.SERVICE_DOMAIN}" if label else f"{consts.PACKAGE}.{consts.SERVICE_DOMAIN}"


class _Responder:
    """One python-zeroconf instance on one interface: browses there, and publishes a record with only that interface's address."""

    def __init__(self, address: str, cfg: Config, txt: dict[str, str], on_found: OnCamera):
        from zeroconf import IPVersion, ServiceBrowser, Zeroconf

        self.address, self.cfg, self.txt, self.on_found = address, cfg, txt, on_found
        self.info = None
        self.browser = None  # the browser can hand over cached records before ServiceBrowser() returns
        self.closing = threading.Event()
        self.zc = Zeroconf(interfaces=[address], ip_version=IPVersion.V4Only)
        try:
            self.browser = ServiceBrowser(self.zc, ZEROCONF_TYPE, handlers=[self._changed])
        except BaseException:
            self.zc.close()
            raise

    def _changed(self, zeroconf, service_type, name, state_change) -> None:
        """Resolve a record the browser saw, on the browser's thread, and pass on each IPv4 address."""
        from zeroconf import IPVersion, ServiceStateChange

        if state_change == ServiceStateChange.Removed or self.closing.is_set():
            return  # nothing to resolve, or closing: close() waits for this thread
        try:
            info = self._resolve(zeroconf, service_type, name)
        except Exception as e:  # noqa: BLE001 - any host can send a malformed record; it must not stop browsing
            log.debug("cannot resolve %r: %r", name, e)
            return
        if not info:
            return
        txt = {k.decode(errors="replace"): (v or b"").decode(errors="replace") for k, v in info.properties.items()}
        for address in info.parsed_addresses(IPVersion.V4Only):
            self.on_found(address, txt)

    def _resolve(self, zeroconf, service_type, name):
        """The record's ServiceInfo, or None.

        Asks the network only while no other record waits, so a record that never
        resolves holds up the next one, perhaps the camera's, for one RESOLVE_TIMEOUT
        at most. While others wait, a record not yet complete in the cache is
        skipped; the browser hands it over again when more of it arrives.
        """
        from zeroconf import ServiceInfo

        if self.browser is None or self.browser.queue.qsize():
            info = ServiceInfo(service_type, name)
            return info if info.load_from_cache(zeroconf) else None
        return zeroconf.get_service_info(service_type, name, timeout=int(consts.RESOLVE_TIMEOUT * 1000))

    def browsing(self) -> bool:
        return self.browser.is_alive()

    def claim(self, name: str) -> str:
        """Probe for *name*, take another if a host on this network answers for it, publish it, and return the name published."""
        self.info = self._service_info(name)
        self.zc.register_service(self.info, allow_name_change=True)
        return self.info.get_name()

    def join(self, name: str) -> None:
        """Publish *name* without probing, as one of several cooperating responders."""
        self.info = self._service_info(name)
        self.zc.register_service(self.info, cooperating_responders=True)

    def _service_info(self, name: str):
        from zeroconf import ServiceInfo

        return ServiceInfo(
            ZEROCONF_TYPE,
            f"{name}.{ZEROCONF_TYPE}",
            port=self.cfg.announce_port,
            server=host_name(self.cfg.name),
            parsed_addresses=[self.address],
            properties=self.txt,
        )

    def withdraw(self) -> None:
        if self.info:
            self.zc.unregister_service(self.info)
        self.info = None

    def close(self) -> None:
        """Stop browsing and withdraw the record; in python-zeroconf 0.154.0, Zeroconf.close() does not
        cancel a browser created by calling ServiceBrowser()."""
        self.closing.set()
        self.info = None  # Zeroconf.close() withdraws it
        try:
            self.browser.cancel()
        finally:
            self.zc.close()


def _interface_name(index: int) -> str:
    """The interface's name, such as eth0, or its index as text if the interface is gone."""
    try:
        return socket.if_indextoname(index)
    except OSError:
        return str(index)


def create(cfg: Config, on_camera: OnCamera) -> Discovery:
    if sys.platform == "darwin":
        return MacDiscovery(cfg, on_camera)
    return ZeroconfDiscovery(cfg, on_camera)

