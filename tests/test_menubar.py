import sys
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("AppKit")
if sys.platform != "darwin":
    pytest.skip("macOS menu bar", allow_module_level=True)

import objc  # noqa: E402
from AppKit import NSAlert, NSAlertFirstButtonReturn, NSControlStateValueOff, NSControlStateValueOn, NSStatusBar  # noqa: E402
from Foundation import NSObject  # noqa: E402

from cannonball import config, consts  # noqa: E402
from cannonball.menubar import TEXT, Icon, describe, icon  # noqa: E402
from cannonball.status import LastSession, Snapshot, State  # noqa: E402


@pytest.mark.parametrize(
    "state, reduce_motion, expected",
    [
        (State.RECEIVING, False, Icon.SHIMMER),  # only an actual transfer animates
        (State.RECEIVING, True, Icon.STILL),
        (State.CAMERA, False, Icon.STILL),  # connecting, nothing arriving yet: hold still
        (State.CAMERA, True, Icon.STILL),
        (State.WAITING, False, Icon.IDLE),
        (State.WAITING, True, Icon.IDLE),  # Reduce Motion replaces only the animation
        (State.DOWN, False, Icon.DOWN),
        (State.DOWN, True, Icon.DOWN),
    ],
)
def test_icon_shimmers_only_while_receiving(state, reduce_motion, expected):
    assert icon(state, reduce_motion) == expected


def test_show_runs_the_timer_only_for_the_shimmer_and_sets_each_icon_once():
    from cannonball.menubar import MenuBar

    images = []
    button = SimpleNamespace(setImage_=images.append)
    bar = MenuBar.alloc().init()  # NSObject init: no supervisor, no real status item
    bar.item = SimpleNamespace(button=lambda: button)
    bar.images = {Icon.IDLE: "idle", Icon.STILL: "still", Icon.DOWN: "down"}
    bar.frames, bar.frame, bar.animation, bar.shown = ["f0", "f1"], 0, None, None

    bar.show(Icon.IDLE)
    bar.show(Icon.IDLE)  # the refresh timer repeats the same icon
    assert images == ["idle"] and bar.animation is None

    bar.show(Icon.SHIMMER)
    timer = bar.animation
    assert timer is not None and timer.isValid()
    timer.fire()  # reaches nextFrame_
    assert images == ["idle", "f0"]
    bar.show(Icon.SHIMMER)
    assert bar.animation is timer  # not restarted

    bar.show(Icon.STILL)
    assert not timer.isValid() and bar.animation is None
    assert images == ["idle", "f0", "still"]


class FakeUpdater(NSObject):
    """Stands in for SPUStandardUpdaterController: counts checks; checkable unless a check is under way."""

    def init(self):
        self = objc.super(FakeUpdater, self).init()
        self.checks, self.busy = 0, False
        return self

    def updater(self):
        return self

    def canCheckForUpdates(self):
        return not self.busy

    def checkForUpdates_(self, _sender):
        self.checks += 1


def test_check_for_updates_needs_sparkle():
    from cannonball import updates

    assert not updates.can_check(None)


def test_check_for_updates_in_the_menu_and_the_about_window(monkeypatch, tmp_path):
    from AppKit import NSApplication

    from cannonball import about, menubar

    sparkle = FakeUpdater.alloc().init()
    monkeypatch.setattr(menubar.updates, "updater", lambda: sparkle)
    monkeypatch.setattr(menubar.services, "open_at_login", lambda: None)
    sup = SimpleNamespace(status=SimpleNamespace(snapshot=Snapshot()), discovery=None, hosts=[], run=lambda: None,
                          cfg=SimpleNamespace(state_dir=tmp_path))
    bar = menubar.MenuBar.alloc().initWithSupervisor_listener_(sup, None)
    try:
        bar.about_panel = about.AboutPanel.alloc().initWithApplication_updater_(
            NSApplication.sharedApplication(), sparkle)  # built, never shown
        bar.refresh_(None)
        line, button = bar.updates_line, bar.about_panel.check
        assert line.title() == button.title() == "Check for updates…"  # wording as in the owner's other menu bar app
        assert line.isEnabled() and button.isEnabled()
        line.menu().performActionForItemAtIndex_(line.menu().indexOfItem_(line))
        button.performClick_(None)
        assert sparkle.checks == 2
        sparkle.busy = True  # Sparkle is checking already
        bar.refresh_(None)
        assert not line.isEnabled() and not button.isEnabled()
    finally:
        bar.about_panel.window.close()
        NSStatusBar.systemStatusBar().removeStatusItem_(bar.item)


def test_about_shows_the_version_and_exact_coffee_image(monkeypatch):
    from AppKit import NSApplication, NSImageOnly

    from cannonball import __version__, about, consts

    app = NSApplication.sharedApplication()
    panel = about.AboutPanel.alloc().initWithApplication_updater_(app, None)
    window = panel.window
    try:
        window.contentView().layoutSubtreeIfNeeded()
        icon_view, title, version, author, check, website, coffee = window.contentView().arrangedSubviews()
        assert window.title() == f"About {consts.APP_NAME}"
        assert icon_view.image() == app.applicationIconImage()
        assert title.stringValue() == consts.APP_NAME
        assert title.font().pointSize() == 17 and title.font().fontDescriptor().symbolicTraits() & 2  # bold
        assert version.stringValue() == f"Version {__version__}"
        assert author.stringValue() == "Thomer Gil"
        assert check.title() == "Check for updates…"
        assert website.title() == "Cannonball website" and not website.isBordered()
        assert coffee.accessibilityLabel() == "Buy me a coffee"
        assert coffee.imagePosition() == NSImageOnly
        assert not coffee.isBordered()
        size = coffee.image().size()
        assert size.width == 171
        assert size.height == pytest.approx(171 * 153 / 545)
        assert coffee.image().representations()[0].pixelsWide() == 545
        assert coffee.image().representations()[0].pixelsHigh() == 153
        bounds = window.contentView().bounds()
        assert all(view.frame().size.height > 0 for view in window.contentView().arrangedSubviews())
        assert bounds.size.width >= 304
        assert coffee.frame().origin.y >= 28

        opened = []
        workspace = SimpleNamespace(openURL_=lambda url: opened.append(str(url.absoluteString())))
        monkeypatch.setattr(about, "NSWorkspace", SimpleNamespace(sharedWorkspace=lambda: workspace))
        website.performClick_(None)
        coffee.performClick_(None)
        assert opened == [consts.HOMEPAGE, "https://www.buymeacoffee.com/thomer"]
    finally:
        window.close()


def test_no_updater_outside_the_app(monkeypatch):
    from cannonball import updates

    monkeypatch.setattr(updates.objc, "loadBundle", lambda *a, **k: pytest.fail("loaded Sparkle outside the app"))
    assert updates.updater() is None  # a checkout has no Sparkle; Check for updates is greyed out


def test_no_updater_when_the_app_lacks_sparkle(monkeypatch, tmp_path, caplog):
    from cannonball import services, updates

    monkeypatch.setattr(services, "in_bundle", lambda: True)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "MacOS" / "Cannonball"))
    assert updates.updater() is None  # the menu is still built, Check for updates greyed out
    assert "Sparkle.framework" in caplog.text


def test_no_updater_when_sparkle_lacks_its_controller(monkeypatch, tmp_path, caplog):
    import objc

    from cannonball import services, updates

    monkeypatch.setattr(services, "in_bundle", lambda: True)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "MacOS" / "Cannonball"))
    monkeypatch.setattr(updates.objc, "loadBundle", lambda *a, **k: None)
    monkeypatch.setattr(updates.objc, "lookUpClass", lambda name: (_ for _ in ()).throw(objc.nosuchclass_error(name)))
    assert updates.updater() is None  # the app still starts
    assert "Sparkle.framework" in caplog.text


def test_updater_starts_sparkle_from_the_apps_frameworks(monkeypatch, tmp_path):
    from cannonball import services, updates

    contents = tmp_path / "Cannonball.app" / "Contents"
    monkeypatch.setattr(services, "in_bundle", lambda: True)
    monkeypatch.setattr(sys, "executable", str(contents / "MacOS" / "Cannonball"))
    loaded, started = [], []
    monkeypatch.setattr(updates.objc, "loadBundle", lambda name, scope, bundle_path: loaded.append(bundle_path))
    controller = SimpleNamespace(alloc=lambda: SimpleNamespace(
        initWithStartingUpdater_updaterDelegate_userDriverDelegate_=lambda *a: started.append(a) or "controller"))
    monkeypatch.setattr(updates.objc, "lookUpClass", {"SPUStandardUpdaterController": controller}.__getitem__)
    assert updates.updater() == "controller"
    assert loaded == [str((contents / "Frameworks" / "Sparkle.framework").resolve())]  # beside MacOS, not in it
    assert started == [(True, None, None)]  # checks on its own schedule from launch


def test_about_reopens_one_panel_and_activates_the_app(monkeypatch):
    from cannonball import menubar

    calls = []
    app = SimpleNamespace(activateIgnoringOtherApps_=lambda flag: calls.append(("activate", flag)))
    panel = SimpleNamespace(show=lambda: calls.append(("show",)))

    def create(application, updater):
        assert application is app and updater == "sparkle"
        calls.append(("create",))
        return panel

    monkeypatch.setattr(menubar, "NSApplication", SimpleNamespace(sharedApplication=lambda: app))
    monkeypatch.setattr(menubar, "AboutPanel", SimpleNamespace(
        alloc=lambda: SimpleNamespace(initWithApplication_updater_=create),
    ))
    bar = menubar.MenuBar.alloc().init()
    bar.about_panel, bar.updater = None, "sparkle"
    bar.about_(None)
    bar.about_(None)
    assert calls == [("activate", True), ("create",), ("show",), ("activate", True), ("show",)]


def test_waiting_shows_last_session():
    title, detail = describe(State.WAITING, Snapshot(last_session=LastSession(time.time(), 3)), None)
    assert title == TEXT[State.WAITING]
    assert detail == "Last: 3 images, just now"


def test_receiving_counts_the_photo_in_progress():
    title, detail = describe(State.RECEIVING, Snapshot(received=47, file="IMG_1.JPG"), None)
    assert (title, detail) == (TEXT[State.RECEIVING].format(n=48), "IMG_1.JPG")
    title, detail = describe(State.RECEIVING, Snapshot(), None)
    assert (title, detail) == (TEXT[State.RECEIVING].format(n=1), "")


def test_connecting():
    assert describe(State.CAMERA, Snapshot(), None) == (TEXT[State.CAMERA], "")


def test_error_is_shown_until_the_next_session():
    _, detail = describe(State.WAITING, Snapshot(error="session failed: x" * 20, last_session=LastSession(0, 1)), None)
    assert detail.startswith(TEXT["error"].split("{")[0])


def test_down_shows_the_service_problem():
    assert describe(State.DOWN, Snapshot(), "Allow it") == (TEXT[State.DOWN], "Allow it")
    assert describe(State.DOWN, Snapshot(), None) == (TEXT[State.DOWN], "")


def opacity(image) -> float:
    """Total alpha of the rendered image."""
    from AppKit import NSBitmapImageRep

    rep = NSBitmapImageRep.imageRepWithData_(image.TIFFRepresentation())
    return sum(rep.colorAtX_y_(x, y).alphaComponent() for x in range(rep.pixelsWide()) for y in range(rep.pixelsHigh()))


def test_shimmer_keeps_the_size_and_sweeps():
    from cannonball.menubar import CAMERA_ICON, SHIMMER_FRAMES, shimmer, shimmer_frames, symbol

    camera = symbol(CAMERA_ICON)
    frames = shimmer_frames(camera)
    sweep = frames
    assert all(f.size() == camera.size() and f.isTemplate() for f in frames)
    assert len(frames) == SHIMMER_FRAMES  # no pause between sweeps
    full = opacity(camera)
    middle = opacity(shimmer(camera, 0.5))
    assert middle < 0.9 * full  # the band fades the camera
    assert opacity(sweep[0]) > middle and opacity(sweep[-1]) > middle  # it enters and leaves at the edges
    over = [f for i, f in enumerate(sweep) if 0.2 < (i + 1) / (SHIMMER_FRAMES + 1) < 0.8]  # band center over the camera
    assert len({bytes(f.TIFFRepresentation()) for f in over}) == len(over)  # the band moves every frame



class TickingAlert(NSAlert):  # a real alert that ticks its own checkbox instead of waiting for the user
    tick = False
    seen = None

    def runModal(self):
        box = self.suppressionButton()
        TickingAlert.seen = (bool(self.showsSuppressionButton()), str(box.title()))
        box.setState_(NSControlStateValueOn if TickingAlert.tick else NSControlStateValueOff)
        return NSAlertFirstButtonReturn


@pytest.mark.parametrize("ticked", [True, False])
def test_notice_returns_whether_the_box_was_ticked(monkeypatch, ticked):
    from cannonball import menubar

    monkeypatch.setattr(TickingAlert, "tick", ticked)
    monkeypatch.setattr(menubar, "NSAlert", TickingAlert)
    monkeypatch.setattr(menubar, "NSApplication", SimpleNamespace(
        sharedApplication=lambda: SimpleNamespace(activateIgnoringOtherApps_=lambda flag: None)))
    assert menubar.notice("title", "body") is ticked
    assert TickingAlert.seen == (True, TEXT["dont_tell_again"])


def launch(cfg, monkeypatch, ticked=False, waited=consts.LOCAL_NETWORK_GRACE):
    """A menu bar as at launch, *waited* seconds ago; returns it and the notices it shows."""
    from cannonball import menubar

    shown = []
    monkeypatch.setattr(menubar, "notice", lambda title, body: shown.append((title, body)) or ticked)
    bar = menubar.MenuBar.alloc().init()
    bar.sup, bar.started, bar.retired_checked = SimpleNamespace(cfg=cfg, discovery=None), time.monotonic() - waited, False
    return bar, shown


@pytest.mark.parametrize("ticked", [True, False])
def test_a_retired_setting_is_told_until_the_user_ticks_the_box(cfg_for, monkeypatch, ticked, retired_setting):
    cfg = cfg_for(legacy=["192.0.2.0/24"])
    assert cfg.retired == ("legacy",)
    bar, shown = launch(cfg, monkeypatch, ticked)
    bar.check_retired(Snapshot())
    bar.check_retired(Snapshot())  # once per launch
    assert len(shown) == 1
    title, body = shown[0]
    assert title == TEXT["retired_title"] and str(cfg.path) in body
    assert TEXT["retired_setting"].format(key="legacy", why=config.RETIRED["legacy"]) in body
    bar, shown = launch(cfg, monkeypatch)  # the next launch
    bar.check_retired(Snapshot())
    assert len(shown) == (0 if ticked else 1)


def test_the_notice_waits_for_the_local_network_prompt(cfg_for, monkeypatch, retired_setting):
    bar, shown = launch(cfg_for(legacy=[]), monkeypatch, waited=0)
    bar.check_retired(Snapshot())
    bar.started -= consts.LOCAL_NETWORK_GRACE
    bar.check_retired(Snapshot(refused=True))  # the Local Network alert comes first
    assert shown == []
    bar.check_retired(Snapshot())
    assert len(shown) == 1


def test_the_alert_timer_considers_the_notice(cfg_for, monkeypatch, retired_setting):
    bar, shown = launch(cfg_for(legacy=[]), monkeypatch)
    bar.sup.status = SimpleNamespace(snapshot=Snapshot())
    bar.thread = SimpleNamespace(is_alive=lambda: True)
    bar.alert_flag = bar.sup.cfg.state_dir / consts.STATE_ALERTED
    bar.checkAlerts_(None)
    assert len(shown) == 1


def test_suppressed_settings_add_up_across_launches(cfg_for, monkeypatch, retired_setting):
    monkeypatch.setitem(config.RETIRED, "older", "it is gone too")
    cfg = cfg_for(legacy=[])
    bar, _ = launch(cfg, monkeypatch, ticked=True)
    bar.check_retired(Snapshot())  # ticked for legacy
    cfg.retired = ("legacy", "older")
    bar, shown = launch(cfg, monkeypatch, ticked=True)
    bar.check_retired(Snapshot())
    assert shown[0][0] == TEXT["retired_title"] and "older" in shown[0][1] and "legacy:" not in shown[0][1]
    bar, shown = launch(cfg, monkeypatch)
    bar.check_retired(Snapshot())
    assert shown == []


@pytest.mark.parametrize("record", ['{"legacy": true}', '"legacy"', "[1, null]", "", "\xff", "[" * 10_000_000])
def test_a_damaged_record_tells_again(cfg_for, monkeypatch, record, retired_setting):
    cfg = cfg_for(legacy=[])
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    (cfg.state_dir / consts.STATE_RETIRED_SUPPRESSED).write_bytes(record.encode("latin-1"))
    bar, shown = launch(cfg, monkeypatch)
    bar.check_retired(Snapshot())
    assert len(shown) == 1


def test_a_record_that_cannot_be_written_is_logged(cfg_for, monkeypatch, caplog, retired_setting):
    cfg = cfg_for(legacy=[])
    (cfg.state_dir / consts.STATE_RETIRED_SUPPRESSED).mkdir(parents=True)  # stands in for a full disk or a read-only folder
    bar, shown = launch(cfg, monkeypatch, ticked=True)
    bar.check_retired(Snapshot())
    assert len(shown) == 1 and "cannot record the retired settings" in caplog.text


def test_no_retired_settings_tell_nothing(cfg_for, monkeypatch):
    bar, shown = launch(cfg_for(), monkeypatch)
    bar.check_retired(Snapshot())
    assert shown == []
