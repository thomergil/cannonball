"""Configuration: defaults.toml, overridden key by key by the user's file."""

import ipaddress
import logging
import math
import os
import plistlib
import socket
import sys
import tomllib
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePath

from . import canon, consts, disk, lan, ptpip

DEFAULTS = Path(__file__).with_name("defaults.toml")
DEFAULT_PATH = Path(consts.CONFIG_PATH).expanduser()


class ConfigError(SystemExit):
    pass


@dataclass(frozen=True)
class Download:
    destination: Path
    subfolder: str
    chunk_size_mb: float
    reserve_mb: float
    include_extensions: frozenset[str]  # lower case, with the dot; empty: every file

    @property
    def chunk_size(self) -> int:
        return int(self.chunk_size_mb * consts.MIB)

    @property
    def reserve(self) -> int:
        """Bytes to leave free on the disk."""
        return int(self.reserve_mb * consts.MIB)

    def folder(self, when: datetime) -> Path:
        """The folder for an image taken at `when`: destination/subfolder. The
        subfolder must be a relative path without '..' (it may be a symlink).
        Raises ValueError for an unusable pattern."""
        try:
            sub = PurePath(self.subfolder.format(date=when))
        except (KeyError, IndexError, ValueError, AttributeError, TypeError) as e:
            raise ValueError(f"download.subfolder {self.subfolder!r} is not a valid pattern ({e})") from e
        if sub.is_absolute() or ".." in sub.parts or "\0" in str(sub):
            raise ValueError(f"download.subfolder {self.subfolder!r} must name a folder inside {self.destination}")
        return self.destination / sub

    def wants(self, name: str) -> bool:
        """Return True if Cannonball should download the file named `name` (a
        canon.file_name). A name without a canon.MEDIA_EXTENSIONS suffix
        (canon.FALLBACK_NAME) is always downloaded: its real type may be one
        include_extensions lists, and a skipped file is never sent again."""
        suffix = PurePath(name).suffix.lower()
        return not self.include_extensions or suffix in self.include_extensions or suffix not in canon.MEDIA_EXTENSIONS


@dataclass(frozen=True)
class Timing:
    poll_interval: float
    announce_interval: float
    connect_window: float
    connect_timeout: float
    connect_retry: float
    op_timeout: float
    read_timeout: float
    event_poll: float
    idle_timeout: float
    offer_wait: float
    stall_timeout: float
    keepalive_idle: int
    keepalive_interval: int
    retry_delay: float
    resync_after: float
    ping_timeout: float


@dataclass
class Config:
    download: Download
    hosts: list[str]
    networks: tuple[ipaddress.IPv4Network, ...]  # where cameras can be besides the local network
    name: str
    guid: uuid.UUID
    advertise: bool
    port: int
    announce_port: int
    state_dir: Path
    log_file: Path | None
    log_level: str
    timing: Timing
    ping_misses: int
    keepalive_misses: int
    path: Path | None = None  # the user's file, if there is one
    retired: tuple[str, ...] = ()  # settings in the user's file that Cannonball no longer uses
    guid_configured: bool = False  # guid comes from the config file, so it is not stored


def _path(value) -> Path:
    return Path(os.path.expandvars(str(value))).expanduser()


def _itu2_guid() -> uuid.UUID | None:
    """The GUID Canon Image Transfer Utility 2 paired the camera with, if any."""
    try:
        with _path(consts.ITU2_PREFS).open("rb") as f:
            value = plistlib.load(f)[consts.ITU2_GUID_KEY]
    except Exception:  # noqa: BLE001 - another app's file: plistlib raises many errors for a damaged one
        return None
    return uuid.UUID(bytes=value) if isinstance(value, bytes) and len(value) == 16 else None


def _stored_guid(state_dir: Path) -> uuid.UUID | None:
    """The GUID kept in state_dir, or None if there is none or the file is damaged.

    Any other read error is a ConfigError, so an unreadable GUID is never replaced.
    """
    try:
        return uuid.UUID((state_dir / consts.STATE_GUID).read_text().strip())
    except (FileNotFoundError, ValueError):
        return None
    except OSError as e:
        raise guid_error(state_dir, e) from e


def guid_error(state_dir: Path, e: OSError) -> ConfigError:
    """The error for a pairing GUID that cannot be read or kept."""
    return ConfigError(f"{state_dir / consts.STATE_GUID}: cannot read or keep the pairing GUID: {e.strerror}")


def store_guid(cfg: "Config") -> uuid.UUID | None:
    """Keep cfg.guid in state_dir, so the camera stays paired after ITU2 or its
    preferences are removed, and return the stored GUID it replaces, if any.

    A guid from the config file is not stored. Raises ConfigError if the stored GUID
    cannot be read, and OSError if the GUID cannot be written.
    """
    if cfg.guid_configured:
        return None
    stored = _stored_guid(cfg.state_dir)
    if stored == cfg.guid:
        return None
    disk.replace_text(cfg.state_dir / consts.STATE_GUID, f"{cfg.guid}\n")
    return stored


# Top-level settings Cannonball no longer uses -> why. Ignored, so an old config file still works.
RETIRED: dict[str, str] = {}


def _merge(base: dict, override: dict, where: str = "") -> dict:
    """Override the defaults; each value must have its default's type (the defaults are the schema)."""
    out = dict(base)
    for key, value in override.items():
        if key not in base:
            raise ValueError(f"unknown setting {where}{key}")
        out[key] = _checked(base[key], value, f"{where}{key}")
    return out


def _checked(default, value, name: str):
    if isinstance(default, dict) and isinstance(value, dict):
        return _merge(default, value, f"{name}.")
    if isinstance(default, list) and isinstance(value, list) and all(isinstance(v, str) for v in value):
        return value
    if isinstance(default, float) and isinstance(value, int | float) and not isinstance(value, bool):
        try:
            number = float(value)
        except OverflowError:
            number = math.inf
        if not math.isfinite(number):
            raise ValueError(f"{name} must be a finite number, not {value!r}")
        return number
    if type(value) is type(default) and not isinstance(default, dict | list):
        return value
    expected = "a list of strings" if isinstance(default, list) else f"a {type(default).__name__}"
    raise ValueError(f"{name} must be {expected}, not {value!r}")


def _include_extensions(values: list[str]) -> frozenset[str]:
    """Return download.include_extensions in lower case with the dot, adding the other
    spellings of each one's type (.jpeg for .jpg). Only canon.MEDIA_EXTENSIONS are
    accepted: a misspelled extension would leave out the images it was meant to name,
    and the camera would count them as sent without Cannonball saving them."""
    extensions = set()
    for value in values:
        extension = "." + value.removeprefix(".").lower()
        if extension not in canon.MEDIA_EXTENSIONS:
            raise ValueError(f"download.include_extensions must list only {', '.join(sorted(canon.MEDIA_EXTENSIONS))}, not {value!r}")
        extensions |= canon.SAME_TYPE[extension]
    return frozenset(extensions)


def _networks(values: list[str]) -> tuple[ipaddress.IPv4Network, ...]:
    """The networks setting without repeats. Host bits must be 0, as 0.1.5 required, so every
    line 0.1.5 accepted still loads unless its prefix is shorter than lan.MIN_PREFIX."""
    networks: dict[ipaddress.IPv4Network, None] = {}
    for value in values:
        try:
            network = ipaddress.IPv4Network(value)
        except ValueError:
            raise ValueError(f"networks must list IPv4 networks such as \"198.51.100.0/24\", not {value!r}{_network_hint(value)}") from None
        if network.prefixlen < lan.MIN_PREFIX:
            raise ValueError(f"networks must list networks no wider than /{lan.MIN_PREFIX}, not {value!r}")
        networks[network] = None
    return tuple(networks)


def _network_hint(value: str) -> str:
    """For an address with a prefix, such as 192.168.1.50/24, a suggestion of the network it is
    on, if that network is allowed; otherwise empty."""
    try:
        network = ipaddress.IPv4Network(value, strict=False)
    except ValueError:
        return ""
    return f"; did you mean \"{network}\"?" if network.prefixlen >= lan.MIN_PREFIX else ""


# Every timing.* value must be at least 0, and these more than 0 (at 0,
# Cannonball would spin or every operation would fail at once).
POSITIVE_TIMINGS = ("poll_interval", "event_poll", "connect_window", "connect_timeout", "connect_retry", "op_timeout", "read_timeout", "stall_timeout")
# The worker reports progress at least this often, so each must be shorter than
# stall_timeout or the supervisor kills a healthy session.
SHORTER_THAN_STALL = ("event_poll", "connect_timeout", "read_timeout")
MIN_CHUNK_MB = 1 / 64
MAX_NAME_BYTES = 63  # a DNS-SD instance name label (RFC 6763)

# Inclusive bounds of numeric settings, by dotted name; None is unbounded.
RANGES = {
    "port": (1, 65535),
    "announce_port": (1, 65535),
    "ping_misses": (1, None),
    "download.chunk_size_mb": (MIN_CHUNK_MB, ptpip.MAX_DATA / consts.MIB),
    "download.reserve_mb": (0, None),
    "timing.ping_timeout": (1, None),
    "keepalive_misses": (1, ptpip.KEEPALIVE_MAX_MISSES),
    "timing.keepalive_idle": (1, ptpip.KEEPALIVE_MAX),
    "timing.keepalive_interval": (1, ptpip.KEEPALIVE_MAX),
}


def _check_ranges(raw: dict) -> None:
    for name, (low, high) in RANGES.items():
        value = raw
        for key in name.split("."):
            value = value[key]
        if value < low or (high is not None and value > high):
            limits = f"from {low:g} to {high:g}" if high is not None else f"at least {low:g}"
            raise ValueError(f"{name} must be {limits}, not {value!r}")
    for key, value in raw["timing"].items():
        if value < 0 or (value == 0 and key in POSITIVE_TIMINGS):
            raise ValueError(f"timing.{key} must be {'more than' if key in POSITIVE_TIMINGS else 'at least'} 0, not {value!r}")
    timing = raw["timing"]
    for key in SHORTER_THAN_STALL:
        if timing[key] >= timing["stall_timeout"]:
            raise ValueError(f"timing.stall_timeout must be more than timing.{key} ({timing[key]:g})")
    if len(raw["name"].encode()) > MAX_NAME_BYTES:
        raise ValueError(f"name must be at most {MAX_NAME_BYTES} bytes, not {raw['name']!r}")


def macos_log() -> Path:
    """The default macOS log file; the app also writes here when it cannot read its config."""
    return _path(consts.MACOS_LOG_DIR) / consts.LOG_NAME


def _log_file(value: str, state_dir: Path) -> Path | None:
    if not value:
        return None
    if value == consts.LOG_FILE_AUTO:
        return macos_log() if sys.platform == "darwin" else state_dir / consts.LOG_NAME
    return _path(value)


def load(path: Path | None = None) -> Config:
    path = path or DEFAULT_PATH
    try:
        user = tomllib.loads(path.read_text()) if path.exists() else {}
        retired = tuple(key for key in RETIRED if user.pop(key, None) is not None)
        raw = _merge(tomllib.loads(DEFAULTS.read_text()), user)
        networks = _networks(raw["networks"])
        _check_ranges(raw)
        download = Download(**{
            **raw["download"],
            "destination": _path(raw["download"]["destination"]),
            "include_extensions": _include_extensions(raw["download"]["include_extensions"]),
        })
        if not download.destination.is_absolute():
            raise ValueError(f"download.destination must be an absolute path or start with ~, not {raw['download']['destination']!r}")
        download.folder(datetime.now())
        state_dir = _path(raw["state_dir"])
        # ITU2's GUID while its preferences exist, so a pairing made with ITU2 works as is.
        guid = uuid.UUID(raw["guid"]) if raw["guid"] else _itu2_guid() or _stored_guid(state_dir) or uuid.uuid4()
        log_level = raw["log_level"].upper()
        if log_level not in logging.getLevelNamesMapping():
            raise ValueError(f"log_level must be one of {', '.join(logging.getLevelNamesMapping())}, not {raw['log_level']!r}")
    except (OSError, ValueError) as e:  # including tomllib.TOMLDecodeError
        raise ConfigError(f"{path}: {e}") from e
    return Config(
        download=download,
        hosts=raw["hosts"],
        networks=networks,
        name=raw["name"] or socket.gethostname().split(".")[0],
        guid=guid,
        guid_configured=bool(raw["guid"]),
        advertise=raw["advertise"],
        port=raw["port"],
        announce_port=raw["announce_port"],
        state_dir=state_dir,
        log_file=_log_file(raw["log_file"], state_dir),
        log_level=log_level,
        timing=Timing(**raw["timing"]),
        ping_misses=raw["ping_misses"],
        keepalive_misses=raw["keepalive_misses"],
        path=path if path.exists() else None,
        retired=retired,
    )
