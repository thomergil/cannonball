import sys
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("AppKit")
if sys.platform != "darwin":
    pytest.skip("macOS menu bar", allow_module_level=True)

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


def test_about_shows_the_version_and_exact_coffee_image(monkeypatch):
    from AppKit import NSApplication, NSImageOnly

    from cannonball import __version__, about, consts

    app = NSApplication.sharedApplication()
    panel = about.AboutPanel.alloc().initWithApplication_(app)
    window = panel.window
    try:
        window.contentView().layoutSubtreeIfNeeded()
        icon_view, title, version, project, coffee = window.contentView().arrangedSubviews()
        assert window.title() == f"About {consts.APP_NAME}"
        assert icon_view.image() == app.applicationIconImage()
        assert title.stringValue() == consts.APP_NAME
        assert version.stringValue() == f"Version {__version__}"
        assert project.title() == "Project on GitHub"
        assert coffee.accessibilityLabel() == "Buy me a coffee"
        assert coffee.imagePosition() == NSImageOnly
        assert not coffee.isBordered()
        size = coffee.image().size()
        assert size.width == 174
        assert size.height == pytest.approx(174 * 153 / 545)
        assert coffee.image().representations()[0].pixelsWide() == 545
        assert coffee.image().representations()[0].pixelsHigh() == 153
        bounds = window.contentView().bounds()
        assert all(view.frame().size.height > 0 for view in window.contentView().arrangedSubviews())
        assert bounds.size.width >= 304
        assert coffee.frame().origin.y >= 22

        opened = []
        workspace = SimpleNamespace(openURL_=lambda url: opened.append(str(url.absoluteString())))
        monkeypatch.setattr(about, "NSWorkspace", SimpleNamespace(sharedWorkspace=lambda: workspace))
        project.performClick_(None)
        coffee.performClick_(None)
        assert opened == [consts.HOMEPAGE, "https://www.buymeacoffee.com/thomer"]
    finally:
        window.close()


def test_no_updater_outside_the_app(monkeypatch):
    from cannonball import updates

    monkeypatch.setattr(updates.objc, "loadBundle", lambda *a, **k: pytest.fail("loaded Sparkle outside the app"))
    assert updates.updater() is None  # a checkout has no Sparkle; the menu leaves out Check for Updates


def test_no_updater_when_the_app_lacks_sparkle(monkeypatch, tmp_path, caplog):
    from cannonball import services, updates

    monkeypatch.setattr(services, "in_bundle", lambda: True)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "MacOS" / "Cannonball"))
    assert updates.updater() is None  # the menu is still built, without Check for Updates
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

    def create(application):
        assert application is app
        calls.append(("create",))
        return panel

    monkeypatch.setattr(menubar, "NSApplication", SimpleNamespace(sharedApplication=lambda: app))
    monkeypatch.setattr(menubar, "AboutPanel", SimpleNamespace(
        alloc=lambda: SimpleNamespace(initWithApplication_=create),
    ))
    bar = menubar.MenuBar.alloc().init()
    bar.about_panel = None
    bar.about_(None)
    bar.about_(None)
    assert calls == [("activate", True), ("create",), ("show",), ("activate", True), ("show",)]


def test_waiting_shows_last_session():
    title, detail = describe(State.WAITING, Snapshot(last_session=LastSession(time.time(), 3)), None)
    assert title == TEXT[State.WAITING]
    assert detail == TEXT["last"].format(count=3, ago=TEXT["just_now"])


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
