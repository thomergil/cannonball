import importlib.util
import ipaddress
import random
import sys
from types import SimpleNamespace
import uuid
from pathlib import Path

import pytest
import tomli_w

sys.path.insert(0, str(Path(__file__).parent))

from cannonball import config, lan  # noqa: E402
from fakecam import Image  # noqa: E402

GUID = uuid.UUID("00000000-0000-4000-8000-00000000c0de")
CHUNK = 64 * 1024  # small chunks keep the tests fast but exercise the loop


def make_config(tmp_path: Path, port: int | None = None, **overrides) -> config.Config:
    """port: the fake camera's; None keeps the default, for tests without a camera."""
    raw = {
        "guid": str(GUID),
        "name": "testhost",
        "advertise": False,
        "hosts": [],
        "download": {"destination": str(tmp_path / "Pictures"), "chunk_size_mb": CHUNK / 1024 / 1024},
        "timing": {"connect_window": 3, "op_timeout": 2, "idle_timeout": 0, "retry_delay": 0.2, "resync_after": 0.2},
        "state_dir": str(tmp_path / "state"),
        "log_file": "",
    }
    if port is not None:
        raw["port"] = port
    for key, value in overrides.items():
        section, _, sub = key.partition(".")
        if sub:
            raw.setdefault(section, {})[sub] = value
        else:
            raw[key] = value
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "config.toml"
    path.write_text(tomli_w.dumps(raw))
    return config.load(path)


def images(*sizes: int, seed: int = 1) -> list[Image]:
    rng = random.Random(seed)
    return [
        Image(f"B:/DCIM/100CANON/IMG_{9000 + i:04d}.JPG", rng.randbytes(size), time1=f"2026070{1 + i % 9}T09103{i % 10}.0")
        for i, size in enumerate(sizes)
    ]


@pytest.fixture(autouse=True)
def nothing_on_screen(monkeypatch):
    """Fail any test that would show the About window or an alert, or bring the app to the front.

    A test that needs one of these replaces it with its own stand-in.
    """
    if sys.platform != "darwin" or importlib.util.find_spec("AppKit") is None:
        yield
        return
    import objc
    from AppKit import NSApplication

    from cannonball import about, menubar

    def refuse(what):
        pytest.fail(f"a test tried to {what}; build the window without showing it, or replace it", pytrace=False)

    class App:
        def __init__(self, app):
            self._app = app

        def activateIgnoringOtherApps_(self, _flag):
            refuse("bring Cannonball to the front")

        def __getattr__(self, name):
            return getattr(self._app, name)

    monkeypatch.setattr(about.AboutPanel, "show", objc.python_method(lambda self: refuse("show the About window")))
    monkeypatch.setattr(menubar, "NSAlert", SimpleNamespace(alloc=lambda: refuse("show an alert")))
    monkeypatch.setattr(menubar, "NSApplication", SimpleNamespace(
        sharedApplication=lambda: App(NSApplication.sharedApplication())))
    yield
    shown = [str(w.title()) for w in NSApplication.sharedApplication().windows() if w.isVisible()]
    assert not shown, f"a test left windows on screen: {shown}"


@pytest.fixture
def loopback_lan(monkeypatch):
    """Make loopback the local network: the fake camera listens there."""
    local = lan.Lan({1: "127.0.0.1"}, (ipaddress.IPv4Network("127.0.0.0/8"),))
    monkeypatch.setattr(lan, "_read", lambda: local)
    monkeypatch.setattr(lan, "_last", lan.Lan({}, ()))  # current() falls back to _last when a read fails; clear the value an earlier test left there
    monkeypatch.setattr(lan, "_warned", set())
    return local


@pytest.fixture
def retired_setting(monkeypatch):
    """The key of a made-up retired setting; Cannonball retires none now."""
    monkeypatch.setitem(config.RETIRED, "legacy", "it is gone")
    return "legacy"


@pytest.fixture
def cfg_for(tmp_path):
    def make(port=None, **overrides):
        return make_config(tmp_path, port, **overrides)

    return make
