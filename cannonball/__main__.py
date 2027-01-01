"""cannonball: receive Canon EOS "auto send images to computer" transfers.

The supervisor (this module) never talks PTP itself. It keeps this computer
announced, watches for the camera on the network, and runs each camera
session in a child process (worker.py) that it kills and retries if it stops
making progress.
"""

import argparse
import ipaddress
import json
import logging
import logging.handlers
import math
import multiprocessing as mp
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import config, consts, discovery, lan, systemd, worker
from .status import State, Status

log = logging.getLogger(consts.PACKAGE)

NEVER = -math.inf  # a time long past
PING = "ping"
PING_TIMEOUT_FLAG = "-t" if sys.platform == "darwin" else "-W"  # seconds, on both


def ping(host: str, timeout: float) -> bool:
    args = [PING, "-c", "1", PING_TIMEOUT_FLAG, str(round(timeout)), host]  # config keeps timeout >= 1
    try:
        result = subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout + 1)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _ipv4(host: str) -> bool:
    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        return False
    return True


class Hosts:
    """Camera addresses: the configured ones, and up to REMEMBERED_HOSTS found
    on the network (kept across runs, newest last). The supervisor follows only
    those on the local network at the time."""

    def __init__(self, cfg: config.Config):
        self.path = cfg.state_dir / consts.STATE_HOSTS
        self.configured = [h for h in dict.fromkeys(cfg.hosts) if _ipv4(h)]
        for host in [h for h in dict.fromkeys(cfg.hosts) if h not in self.configured]:
            log.warning("ignoring %r in hosts: not an IPv4 address", host)
        try:
            known = [h for h in json.loads(self.path.read_text()) if isinstance(h, str)]
        except (OSError, ValueError, TypeError, RecursionError):
            known = []
        self._found = [h for h in known if _ipv4(h) and h not in self.configured][-consts.REMEMBERED_HOSTS :]
        self._lock = threading.Lock()

    def add(self, host: str) -> bool:
        """Remember a camera found on the network; True if it is new."""
        with self._lock:
            if host in self.configured or host in self._found:
                return False
            self._found = (self._found + [host])[-consts.REMEMBERED_HOSTS :]
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self._found))
            return True

    def __iter__(self):
        with self._lock:
            return iter(self.configured + self._found)


class Supervisor:
    def __init__(self, cfg: config.Config, log_queue, once: bool):
        self.cfg = cfg
        self.log_queue = log_queue
        self.once = once
        self.stop = threading.Event()
        self.hosts = Hosts(cfg)
        self.seen = threading.Event()  # set when a camera's record is found
        self.ctx = mp.get_context("spawn")
        self.proc = None
        self.proc_host = ""
        self.heartbeat = self.ctx.Value("d", 0.0)
        self.up: dict[str, bool] = {}
        self.misses: dict[str, int] = {}
        self.off_network: set[str] = set()  # configured hosts already logged as outside the local network and the networks setting
        self.next_try: dict[str, float] = {}
        self.last_announce = NEVER  # announce on the first tick
        self.next_restart = NEVER
        self.discovery: discovery.Discovery | None = None
        self.events = self.ctx.Queue()  # progress events from workers
        self.status = Status()

    def on_camera(self, host: str, txt: dict) -> None:
        if self.hosts.add(host):  # only a new address is worth waking the loop for
            log.info("found %r at %s", txt.get(consts.CAMERA_TXT_MODEL, "camera"), host)  # %r: the record is untrusted
            self.seen.set()

    def announce(self) -> None:
        """Announce this computer. A failure never stops pings and sessions for known hosts;
        discovery restarts after DISCOVERY_RETRY."""
        if self.discovery and self.cfg.advertise:
            log.debug("announcing %r", self.cfg.name)
            try:
                self.discovery.announce()
            except Exception as e:  # noqa: BLE001 - retried with the restart
                log.warning("could not announce this computer: %r", e)
                self.next_restart = time.monotonic() + consts.DISCOVERY_RETRY  # counted from now: announcing can take seconds
            self.last_announce = time.monotonic()

    # -- worker management ----------------------------------------------

    def start_worker(self, host: str) -> None:
        self.heartbeat.value = time.time()
        self.proc = self.ctx.Process(
            target=worker.main,
            args=(self.cfg, host, self.heartbeat, self.log_queue, self.events),
            name=f"{consts.PACKAGE}-worker-{host}",
            daemon=True,
        )
        self.proc.start()
        self.proc_host = host
        log.debug("%s: worker %d started", host, self.proc.pid)

    def kill_worker(self) -> None:
        self.proc.kill()
        self.proc.join(consts.SUBPROCESS_STOP_TIMEOUT)
        self.proc = None

    def check_worker(self) -> bool:
        """Reap or kill the worker. Returns True when a sync completed and --once is set."""
        if self.proc is None:
            return False
        host = self.proc_host
        timing = self.cfg.timing
        if self.proc.is_alive():
            idle = time.time() - self.heartbeat.value
            if idle > timing.stall_timeout:
                log.warning("%s: no progress for %.0fs, killing session", host, idle)
                self.kill_worker()
                self.next_try[host] = time.monotonic() + timing.retry_delay
            return False

        code = self.proc.exitcode
        self.proc.join()
        self.proc = None
        if code == worker.OK:
            self.next_try[host] = time.monotonic() + timing.resync_after
            return self.once
        delay = consts.NO_SPACE_RETRY if code == worker.NO_SPACE else timing.retry_delay
        if code != worker.NO_CAMERA:
            log.info("%s: session ended (exit %s); retrying in %.0fs", host, code, delay)
        self.next_try[host] = time.monotonic() + delay
        return False

    # -- main loop -------------------------------------------------------

    def drain_events(self) -> None:
        while True:
            try:
                self.status.event(self.events.get_nowait())
            except Exception:  # queue.Empty, or a half-written event from a killed worker
                return

    def check_host(self, host: str, local: lan.Lan, busy: bool) -> bool:
        """Follow one camera address; start a session when it is up. Returns busy.
        An address outside the local network and the networks setting is never contacted, and counts as a missed ping."""
        was_up = self.up.get(host, False)
        here = host in local
        if not here and host in self.hosts.configured and host not in self.off_network:
            log.info("%s: not on the local network (%s) or in the networks setting; not contacting it", host, local.describe())
        (self.off_network.discard if here else self.off_network.add)(host)
        if here and ping(host, self.cfg.timing.ping_timeout):
            self.misses[host] = 0
            is_up = True
        else:
            # Camera Wi-Fi drops single pings; only call it gone after a few misses.
            self.misses[host] = self.misses.get(host, 0) + 1
            is_up = was_up and self.misses[host] < self.cfg.ping_misses
        self.up[host] = is_up
        if is_up and not was_up:
            log.info("%s: camera is on the network", host)
            if not busy:
                self.announce()  # make sure the freshly woken camera hears us
        elif was_up and not is_up:
            log.info("%s: camera left the network", host)
        if here and is_up and not busy and time.monotonic() >= self.next_try.get(host, 0):
            self.start_worker(host)
            return True
        return busy

    def check_discovery(self, local: lan.Lan) -> None:
        """Start announcing/browsing, and restart it after a failure or a network change,
        at most every DISCOVERY_RETRY seconds. A failure here never stops pings and sessions for known hosts."""
        if self.discovery.alive(local) or time.monotonic() < self.next_restart:
            return
        self.next_restart = time.monotonic() + consts.DISCOVERY_RETRY
        log.debug("(re)starting mDNS discovery")
        try:
            self.discovery.restart(local)
        except Exception as e:  # noqa: BLE001 - retried after DISCOVERY_RETRY
            log.warning("could not start mDNS discovery: %r", e)
            return
        self.last_announce = NEVER  # and announce again

    def tick(self) -> bool:
        self.drain_events()
        if self.check_worker():
            return True
        self.drain_events()
        local = lan.current(self.cfg.networks)
        self.check_discovery(local)

        busy = self.proc is not None
        if not busy and time.monotonic() - self.last_announce > self.cfg.timing.announce_interval:
            self.announce()
        for host in self.hosts:
            busy = self.check_host(host, local, busy)
        if not busy:
            self.status.set(state=State.CAMERA if any(self.up.values()) else State.WAITING, file=None)
        elif self.status.snapshot.state != State.RECEIVING:
            self.status.set(state=State.CAMERA)
        return False

    def run(self) -> None:
        if not shutil.which(PING):
            log.error("no ping command: cannot see the camera come online (on Linux, install iputils-ping)")
        self.discovery = discovery.create(self.cfg, self.on_camera)  # the first tick starts it
        log.info(  # .github/workflows/docker.yml matches "GUID <guid>,"
            "%s running: GUID %s, saving to %s, known cameras: %s",
            consts.PACKAGE,
            self.cfg.guid,
            self.cfg.download.destination,
            ", ".join(self.hosts) or "none yet",
        )
        try:
            while not self.stop.is_set():
                try:
                    if self.tick():
                        break
                except Exception:  # noqa: BLE001 - the supervisor must never die
                    log.exception("supervisor error; continuing")
                self.seen.wait(self.cfg.timing.poll_interval)
                self.seen.clear()
        finally:
            if self.proc and self.proc.is_alive():
                self.proc.kill()
            self.discovery.close()


def setup_logging(cfg: config.Config, verbose: bool):
    """Log to stderr and a rotating file; workers log through a queue to here."""
    fmt = logging.Formatter(consts.LOG_FORMAT)
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if cfg.log_file:
        cfg.log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            logging.handlers.RotatingFileHandler(cfg.log_file, maxBytes=consts.LOG_MAX_BYTES, backupCount=consts.LOG_BACKUPS)
        )
    for h in handlers:
        h.setFormatter(fmt)
    level = logging.DEBUG if verbose else cfg.log_level
    root = logging.getLogger()
    root.handlers[:] = handlers
    root.setLevel(level)
    logging.getLogger("zeroconf").setLevel(logging.WARNING)
    cfg.log_level = logging.getLevelName(level)

    queue = mp.get_context("spawn").Queue()
    listener = logging.handlers.QueueListener(queue, *handlers, respect_handler_level=True)
    listener.start()
    return queue, listener


def arguments(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog=consts.PACKAGE, description="Receive Canon EOS Wi-Fi auto-send transfers.")
    ap.add_argument("-c", "--config", type=Path, help=f"config file (default {config.DEFAULT_PATH})")
    ap.add_argument("--once", action="store_true", help="exit after the first completed sync")
    ap.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    ap.add_argument("--install-service", action="store_true", help="run Cannonball now and at login (Linux, systemd)")
    args, _ = ap.parse_known_args(argv)  # Finder may add its own arguments
    return args


def keep_guid(cfg: config.Config) -> None:
    """Store the pairing GUID once logging works, so a stored GUID that is replaced is logged."""
    try:
        replaced = config.store_guid(cfg)
    except OSError as e:
        raise config.guid_error(cfg.state_dir, e) from e
    if replaced:
        log.warning(
            "pairing GUID changed from %s to Canon Image Transfer Utility 2's; a camera paired with the old one must be paired again",
            replaced,
        )


def supervisor(args: argparse.Namespace) -> tuple[Supervisor, logging.handlers.QueueListener]:
    cfg = config.load(args.config)
    try:
        queue, listener = setup_logging(cfg, args.verbose)
    except OSError as e:
        raise config.ConfigError(f"{cfg.path or config.DEFAULT_PATH}: log_file {cfg.log_file}: {e.strerror}") from e
    log.debug("config: %s", cfg)
    for key in cfg.retired:
        log.warning("%s: ignoring the %s setting: %s; you can delete it", cfg.path, key, config.RETIRED[key])
    try:
        keep_guid(cfg)
    except BaseException:
        listener.stop()
        raise
    return Supervisor(cfg, queue, args.once), listener


def main() -> None:
    args = arguments()
    if args.install_service:
        systemd.install()
        return
    sup, listener = supervisor(args)
    signal.signal(signal.SIGTERM, lambda *_: sup.stop.set())
    try:
        sup.run()
    except KeyboardInterrupt:
        pass
    finally:
        listener.stop()


if __name__ == "__main__":
    main()
