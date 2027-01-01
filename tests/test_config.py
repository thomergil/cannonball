import errno
import ipaddress
import logging
import os
import plistlib
import re
import stat
import tomllib
import uuid

import pytest
import tomli_w

from cannonball import canon, config, disk, lan


@pytest.fixture(autouse=True)
def no_itu2(monkeypatch):
    monkeypatch.setattr(config, "_itu2_guid", lambda: None)


@pytest.fixture
def fresh_logging(monkeypatch):
    """Undo supervisor()'s logging setup afterwards. Calling the returned function
    clears the root handlers, as at the start of a new process."""
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", root.level)
    return lambda: setattr(root, "handlers", [])


def load(tmp_path, raw):
    path = tmp_path / "config.toml"
    path.write_text(tomli_w.dumps({"state_dir": str(tmp_path / "state"), **raw}))
    return config.load(path)


def defaults():
    return tomllib.loads(config.DEFAULTS.read_text())


def test_defaults(tmp_path):
    cfg = load(tmp_path, {})
    assert cfg.download.chunk_size == defaults()["download"]["chunk_size_mb"] * 1024 * 1024
    assert cfg.download.include_extensions == frozenset()
    assert cfg.port == defaults()["port"]
    assert cfg.timing.op_timeout == defaults()["timing"]["op_timeout"]


def test_networks_are_parsed_without_repeats(tmp_path):
    cfg = load(tmp_path, {"networks": ["192.0.2.0/24", "198.51.100.17/32", "192.0.2.0/24", "203.0.113.5"]})
    assert cfg.networks == tuple(map(ipaddress.IPv4Network, ["192.0.2.0/24", "198.51.100.17/32", "203.0.113.5/32"]))
    assert load(tmp_path, {}).networks == ()


def test_an_address_in_networks_gets_the_network_it_is_on_suggested(tmp_path):
    with pytest.raises(config.ConfigError, match=r"not '192.168.1.50/24'; did you mean \"192.168.1.0/24\"\?"):
        load(tmp_path, {"networks": ["192.168.1.50/24"]})


def test_no_network_too_wide_to_load_is_suggested(tmp_path):
    with pytest.raises(config.ConfigError) as e:
        load(tmp_path, {"networks": ["10.1.2.3/4"]})
    assert "did you mean" not in str(e.value)


def test_an_address_in_the_widest_network_gets_it_suggested(tmp_path):
    with pytest.raises(config.ConfigError, match=rf"did you mean \"10.0.0.0/{lan.MIN_PREFIX}\"\?"):
        load(tmp_path, {"networks": [f"10.1.2.3/{lan.MIN_PREFIX}"]})


def test_networks_may_be_as_wide_as_min_prefix_and_no_wider(tmp_path):
    widest = f"10.0.0.0/{lan.MIN_PREFIX}"
    assert load(tmp_path, {"networks": [widest]}).networks == (ipaddress.IPv4Network(widest),)
    with pytest.raises(config.ConfigError, match=rf"no wider than /{lan.MIN_PREFIX}, not '10.0.0.0/{lan.MIN_PREFIX - 1}'"):
        load(tmp_path, {"networks": [f"10.0.0.0/{lan.MIN_PREFIX - 1}"]})


def test_a_networks_line_from_0_1_5_loads(tmp_path):
    """The 0.1.5 README's example line; 0.1.6 to 0.3.1 ignored it."""
    cfg = load(tmp_path, {"networks": ["192.168.1.0/24"]})
    assert cfg.networks == (ipaddress.IPv4Network("192.168.1.0/24"),) and cfg.retired == ()


def test_without_a_file(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DEFAULT_PATH", tmp_path / "missing.toml")
    assert config.load().path is None


def test_override_keeps_other_keys(tmp_path):
    cfg = load(tmp_path, {"timing": {"op_timeout": 3}, "download": {"destination": str(tmp_path)}})
    assert cfg.timing.op_timeout == 3
    assert cfg.timing.idle_timeout == defaults()["timing"]["idle_timeout"] == 10.0  # owner, 2026-12-31
    assert defaults()["timing"]["offer_wait"] == 5.0 < cfg.timing.idle_timeout  # an EOS R shot comes before the session ends
    assert cfg.download.destination == tmp_path
    assert cfg.download.subfolder == defaults()["download"]["subfolder"]


def test_include_extensions_ignore_case_and_the_leading_dot(tmp_path):
    cfg = load(tmp_path, {"download": {"include_extensions": [".CR3", "CRM", ".cr3"]}})
    assert cfg.download.include_extensions == {".cr3", ".crm"}


@pytest.mark.parametrize("spelling, written", [(".jpeg", "IMG_0001.JPG"), (".jpg", "IMG_0001.JPEG"), ("heic", "IMG_0001.HIF"), (".heif", "IMG_0001.HIF"),
                                              (".hif", "IMG_0001.HEIF"), (".TIFF", "IMG_0001.TIF"), (".tif", "IMG_0001.TIFF")])
def test_any_spelling_of_a_type_selects_it(tmp_path, spelling, written):
    download = load(tmp_path, {"download": {"include_extensions": [spelling]}}).download
    assert download.wants(written) and not download.wants("IMG_0001.CR3")


def test_an_extension_cannonball_never_saves_is_an_error_naming_the_ones_it_does(tmp_path):
    with pytest.raises(config.ConfigError, match=r"\.cr3.*\.jpg.*, not '\.JGP'"):
        load(tmp_path, {"download": {"include_extensions": [".JGP"]}})


@pytest.mark.parametrize(
    "extensions, name, wanted",
    [
        ([], "IMG_0001.CR3", True),
        ([".jpg"], "IMG_0001.JPG", True),
        ([".jpg"], "IMG_0001.CR3", False),
        ([".jpg"], canon.FALLBACK_NAME.format(handle=1), True),  # no MEDIA_EXTENSIONS suffix: always downloaded
    ],
)
def test_wants(tmp_path, extensions, name, wanted):
    assert load(tmp_path, {"download": {"include_extensions": extensions}}).download.wants(name) is wanted


@pytest.mark.parametrize("raw", [{"hots": []}, {"timing": {"op_timeot": 3}}])
def test_unknown_setting_is_an_error(tmp_path, raw):
    with pytest.raises(config.ConfigError, match="unknown setting"):
        load(tmp_path, raw)


@pytest.mark.parametrize(
    "raw",
    [
        {"hosts": "192.168.1.50"},
        {"hosts": [5]},
        {"networks": "192.168.1.0/24"},
        {"networks": [5]},
        {"networks": ["not-a-subnet"]},
        {"networks": ["2001:db8::/64"]},  # Canon cameras use IPv4
        {"networks": ["0.0.0.0/0"]},  # wider than lan.MIN_PREFIX
        {"timing": {"op_timeout": "soon"}},
        {"timing": {"op_timeout": True}},
        {"timing": 3},
        {"download": 3},
        {"guid": "nope"},
        {"port": "x"},
        {"port": 1.5},
        {"advertise": "false"},
        {"log_level": "loud"},
        {"port": True},
        {"port": 0},
        {"port": 65536},
        {"announce_port": 0},
        {"announce_port": 65536},
        {"ping_misses": 0},
        {"timing": {"op_timeout": -1}},
        {"timing": {"poll_interval": 0}},
        {"timing": {"event_poll": 0}},
        {"timing": {"retry_delay": -1}},
        {"timing": {"ping_timeout": 0.5}},
        {"timing": {"keepalive_idle": 0}},
        {"timing": {"keepalive_idle": 4.5}},
        {"timing": {"keepalive_idle": 32768}},
        {"timing": {"keepalive_interval": 0}},
        {"timing": {"keepalive_interval": 32768}},
        {"keepalive_misses": 0},
        {"keepalive_misses": 128},
        {"keepalive_misses": 5.5},
        {"download": {"chunk_size_mb": 0.0}},
        {"download": {"chunk_size_mb": 1 / 128}},
        {"download": {"chunk_size_mb": float("nan")}},
        {"timing": {"stall_timeout": float("inf")}},
        {"download": {"reserve_mb": 10**400}},
        {"download": {"chunk_size_mb": 17}},
        {"download": {"reserve_mb": -1}},
        {"download": {"subfolder": "{dat}"}},
        {"download": {"subfolder": "{date:%Y"}},
        {"download": {"subfolder": "{date[0]}"}},
        {"download": {"subfolder": "../{date:%Y}"}},
        {"download": {"subfolder": "/Volumes/X/{date:%Y}"}},
        {"download": {"subfolder": "{date:%Y}\0"}},
        {"download": {"subfolder": "{date:%Y}/../.."}},
        {"download": {"destination": "Pictures"}},
        {"download": {"include_extensions": [""]}},
        {"download": {"include_extensions": ["."]}},
        {"download": {"include_extensions": [".CR3/"]}},
        {"download": {"include_extensions": ["*.jpg"]}},
        {"download": {"include_extensions": ".jpg"}},
        {"download": {"include_extensions": [1]}},
        {"name": "x" * 64},
        {"timing": {"connect_timeout": 180.0}},  # not less than stall_timeout
        {"timing": {"read_timeout": 180.0}},  # a read reports progress only when it ends
        {"timing": {"event_poll": 180.0}},
        *({"timing": {key: 0}} for key in ["poll_interval", "event_poll", "connect_window", "connect_timeout", "connect_retry", "op_timeout", "read_timeout", "stall_timeout"]),
    ],
)
def test_bad_value_is_an_error(tmp_path, raw):
    with pytest.raises(config.ConfigError, match=str(tmp_path)):
        load(tmp_path, raw)


def test_whole_numbers_are_accepted_for_seconds(tmp_path):
    assert load(tmp_path, {"timing": {"op_timeout": 3}}).timing.op_timeout == 3.0


def test_a_retired_setting_is_ignored(tmp_path, retired_setting):
    assert load(tmp_path, {retired_setting: ["192.0.2.0/24"]}).retired == (retired_setting,)
    assert load(tmp_path, {}).retired == ()


def test_retired_setting_is_logged(tmp_path, fresh_logging, retired_setting):
    from cannonball.__main__ import arguments, supervisor

    log = tmp_path / "cannonball.log"
    start(tmp_path, {"log_file": str(log), retired_setting: ["192.0.2.0/24"]})
    sup, listener = supervisor(arguments(["-c", str(tmp_path / "config.toml")]))
    listener.stop()
    assert "ignoring the legacy setting: it is gone; you can delete it" in log.read_text()


def start(tmp_path, raw):
    """Load the config and keep its GUID, as Cannonball does at start: (config, replaced GUID)."""
    cfg = load(tmp_path, raw)
    return cfg, config.store_guid(cfg)


def stored_file(tmp_path):
    return tmp_path / "state" / config.consts.STATE_GUID


def test_guid_from_config_wins(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "_itu2_guid", lambda: uuid.UUID(int=1))
    guid = uuid.uuid4()
    assert load(tmp_path, {"guid": str(guid)}).guid == guid


def test_config_guid_is_not_stored(tmp_path):
    assert start(tmp_path, {"guid": str(uuid.uuid4())})[1] is None
    assert not stored_file(tmp_path).exists()


def test_guid_from_itu2(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "_itu2_guid", lambda: uuid.UUID(int=1))
    assert load(tmp_path, {}).guid == uuid.UUID(int=1)


def test_loading_stores_nothing(tmp_path):
    load(tmp_path, {})
    assert not stored_file(tmp_path).exists()


def test_generated_guid_is_kept(tmp_path):
    first, replaced = start(tmp_path, {})
    assert replaced is None
    assert load(tmp_path, {}).guid == first.guid
    assert stored_file(tmp_path).read_text().strip() == str(first.guid)


def test_itu2_guid_is_kept_after_itu2_is_removed(tmp_path, monkeypatch):
    """The camera stays paired with the GUID announced while ITU2 was installed."""
    monkeypatch.setattr(config, "_itu2_guid", lambda: uuid.UUID(int=1))
    start(tmp_path, {})
    monkeypatch.setattr(config, "_itu2_guid", lambda: None)  # ITU2 or its preferences removed
    assert load(tmp_path, {}).guid == uuid.UUID(int=1)
    assert [p.name for p in (tmp_path / "state").iterdir()] == [config.consts.STATE_GUID]  # no temporary file left


def test_itu2_guid_replaces_a_generated_one(tmp_path, monkeypatch):
    """If ITU2 is installed after a GUID was generated, Cannonball announces and stores ITU2's GUID."""
    generated = start(tmp_path, {})[0].guid
    monkeypatch.setattr(config, "_itu2_guid", lambda: uuid.UUID(int=1))
    cfg, replaced = start(tmp_path, {})
    assert (cfg.guid, replaced) == (uuid.UUID(int=1), generated)
    assert start(tmp_path, {})[1] is None
    monkeypatch.setattr(config, "_itu2_guid", lambda: None)
    assert load(tmp_path, {}).guid == uuid.UUID(int=1)


@pytest.mark.parametrize("damaged", [b"", b"not a guid\n", b"\xff\xfe\x00"])
def test_damaged_stored_guid_is_replaced(tmp_path, damaged):
    stored = stored_file(tmp_path)
    stored.parent.mkdir(parents=True)
    stored.write_bytes(damaged)
    cfg, replaced = start(tmp_path, {})
    assert replaced is None
    assert stored.read_text().strip() == str(cfg.guid)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_unreadable_stored_guid_is_not_replaced(tmp_path):
    paired = start(tmp_path, {})[0].guid
    stored = stored_file(tmp_path)
    stored.chmod(0)
    try:
        with pytest.raises(config.ConfigError, match="Permission denied"):
            load(tmp_path, {})
    finally:
        stored.chmod(0o644)
    assert stored.read_text().strip() == str(paired)


def test_interrupted_write_keeps_the_stored_guid(tmp_path, monkeypatch):
    generated = start(tmp_path, {})[0].guid
    with monkeypatch.context() as m:
        m.setattr(config, "_itu2_guid", lambda: uuid.UUID(int=1))
        cfg = load(tmp_path, {})
        m.setattr(disk, "flush_to_disk", lambda fd: (_ for _ in ()).throw(OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))))
        with pytest.raises(OSError):
            config.store_guid(cfg)
    assert load(tmp_path, {}).guid == generated
    assert [p.name for p in (tmp_path / "state").iterdir()] == [config.consts.STATE_GUID]


def test_stored_guid_is_flushed_before_it_is_used(tmp_path, monkeypatch):
    flushed = []
    real = disk.flush_to_disk

    def recording(fd):  # what was on disk: the file's size and its folder's names, or a folder's names
        st = os.fstat(fd)
        names = set(os.listdir(tmp_path / "state"))
        flushed.append((st.st_size, names) if stat.S_ISREG(st.st_mode) else names)
        real(fd)

    monkeypatch.setattr(disk, "flush_to_disk", recording)
    guid = start(tmp_path, {})[0].guid
    temporary = config.consts.PARTIAL_NAME.format(name=config.consts.STATE_GUID)
    assert flushed == [(len(f"{guid}\n"), {temporary}), {config.consts.STATE_GUID}]  # data before the rename


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_unchanged_guid_is_not_rewritten(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "_itu2_guid", lambda: uuid.UUID(int=1))
    start(tmp_path, {})
    state = tmp_path / "state"
    state.chmod(0o555)
    try:
        assert start(tmp_path, {})[1] is None
    finally:
        state.chmod(0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_unreadable_stored_guid_is_kept_when_itu2_is_present(tmp_path, monkeypatch):
    from cannonball.__main__ import keep_guid

    paired = start(tmp_path, {})[0].guid
    monkeypatch.setattr(config, "_itu2_guid", lambda: uuid.UUID(int=1))
    cfg = load(tmp_path, {})
    stored = stored_file(tmp_path)
    stored.chmod(0)
    try:
        with pytest.raises(config.ConfigError, match="cannot read or keep the pairing GUID: Permission denied"):
            keep_guid(cfg)
    finally:
        stored.chmod(0o644)
    assert stored.read_text().strip() == str(paired)


@pytest.mark.parametrize(
    "content",
    [
        *(plistlib.dumps({config.consts.ITU2_GUID_KEY: value}) for value in ("a string", 16, b"short")),
        plistlib.dumps(["not a dict"]),
        b"not a plist",
        b"<?xml version='1.0'?><plist><dict><key>a</key>",  # cut short
        b"<plist><key>a</key></plist>",
        None,  # no file
    ],
)
def test_unusable_itu2_prefs_are_ignored(tmp_path, monkeypatch, content):
    prefs = tmp_path / "itu2.plist"
    if content is not None:
        prefs.write_bytes(content)
    monkeypatch.undo()  # the real _itu2_guid
    monkeypatch.setattr(config.consts, "ITU2_PREFS", str(prefs))
    assert config._itu2_guid() is None


def test_itu2_guid_is_read(tmp_path, monkeypatch):
    prefs = tmp_path / "itu2.plist"
    prefs.write_bytes(plistlib.dumps({config.consts.ITU2_GUID_KEY: uuid.UUID(int=1).bytes}))
    monkeypatch.undo()
    monkeypatch.setattr(config.consts, "ITU2_PREFS", str(prefs))
    assert config._itu2_guid() == uuid.UUID(int=1)


def test_replaced_guid_is_logged(tmp_path, monkeypatch, fresh_logging):
    from cannonball.__main__ import arguments, supervisor

    log = tmp_path / "cannonball.log"
    generated = start(tmp_path, {"log_file": str(log)})[0].guid
    sup, listener = supervisor(arguments(["-c", str(tmp_path / "config.toml")]))
    listener.stop()
    assert "pairing GUID changed" not in log.read_text()
    fresh_logging()
    monkeypatch.setattr(config, "_itu2_guid", lambda: uuid.UUID(int=1))
    sup, listener = supervisor(arguments(["-c", str(tmp_path / "config.toml")]))
    listener.stop()
    assert f"pairing GUID changed from {generated}" in log.read_text()
    assert stored_file(tmp_path).read_text().strip() == str(uuid.UUID(int=1))


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_guid_that_cannot_be_kept_is_a_config_error(tmp_path, fresh_logging):
    from cannonball.__main__ import arguments, supervisor

    load(tmp_path, {"log_file": ""})
    state = tmp_path / "state"
    state.mkdir()
    state.chmod(0o555)
    try:
        with pytest.raises(config.ConfigError, match=re.escape(f"{state / config.consts.STATE_GUID}: cannot read or keep the pairing GUID")):
            supervisor(arguments(["-c", str(tmp_path / "config.toml")]))
    finally:
        state.chmod(0o755)


def test_log_file(tmp_path):
    assert load(tmp_path, {"log_file": ""}).log_file is None
    assert load(tmp_path, {"log_file": str(tmp_path / "x.log")}).log_file == tmp_path / "x.log"
    assert load(tmp_path, {}).log_file.name == config.consts.LOG_NAME


def test_malformed_file_is_an_error(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("hosts = [\n")
    with pytest.raises(config.ConfigError, match=str(path)):
        config.load(path)


def test_readme_example_loads(tmp_path):
    readme = (config.Path(__file__).parent.parent / "README.md").read_text()
    example = re.search(r"```toml\n(.*?)```", readme, re.S).group(1)
    path = tmp_path / "config.toml"
    path.write_text(tomli_w.dumps({"state_dir": str(tmp_path)}) + example)
    assert config.load(path).download.destination == config.Path("~/Pictures").expanduser()


@pytest.mark.parametrize(
    "raw",
    [
        {"port": 1},
        {"port": 65535},
        {"announce_port": 1},
        {"announce_port": 65535},
        {"ping_misses": 1},
        {"download": {"chunk_size_mb": 1 / 64}},
        {"download": {"chunk_size_mb": 16}},
        {"download": {"reserve_mb": 0}},
        {"download": {"subfolder": ""}},
        {"download": {"subfolder": "Camera/{date:%Y}"}},
        {"name": "x" * 63},
        {"timing": {"ping_timeout": 1}},
        {"timing": {"idle_timeout": 0}},
        {"timing": {"keepalive_idle": 1, "keepalive_interval": 32767}},
        {"timing": {"keepalive_idle": 32767, "keepalive_interval": 1}},
        {"keepalive_misses": 1},
        {"keepalive_misses": 127},
    ],
)
def test_values_at_the_limits_are_accepted(tmp_path, raw):
    load(tmp_path, raw)


def test_unreadable_file_is_a_config_error(tmp_path):
    (tmp_path / "config.toml").mkdir()
    with pytest.raises(config.ConfigError, match=str(tmp_path)):
        config.load(tmp_path / "config.toml")


def test_unusable_log_file_is_a_config_error(tmp_path):
    from cannonball.__main__ import arguments, supervisor

    path = tmp_path / "config.toml"
    load(tmp_path, {"log_file": str(tmp_path)})  # a folder
    with pytest.raises(config.ConfigError, match="log_file"):
        supervisor(arguments(["-c", str(path)]))


def test_homepage_matches_the_package_metadata():
    from cannonball import consts

    pyproject = tomllib.loads((config.Path(__file__).parent.parent / "pyproject.toml").read_text())
    assert pyproject["project"]["urls"]["Homepage"] == consts.HOMEPAGE  # About panel, update feed and PyPI agree
