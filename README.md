<p align="center"><img src="https://raw.githubusercontent.com/thomergil/cannonball/main/packaging/macos/icon.png" width="96" alt=""></p>

# Cannonball

Saves the photos a Canon EOS camera sends with **Auto send images to computer**.
Replaces Canon [Image Transfer Utility 2](https://asia.canon/en/support/0200726802) on macOS and Linux.

<a href="https://www.buymeacoffee.com/thomer"><img src="https://cdn.buymeacoffee.com/buttons/v2/default-yellow.png" alt="Buy me a coffee" width="170"></a>

## Install

<a href="https://github.com/thomergil/cannonball/releases/latest/download/Cannonball.dmg"><img src="https://img.shields.io/badge/Download_for-macOS-000000?style=for-the-badge&logo=apple&logoColor=white" alt="Download for macOS"></a>

**macOS 13+, Apple Silicon:** open the downloaded Cannonball.dmg, drag the app
to Applications, open it and allow local network access.

## Other ways to install

**macOS**, with Homebrew:

```sh
brew tap thomergil/tap
brew trust --cask thomergil/tap/cannonball
brew install --cask thomergil/tap/cannonball
```

**Linux** (Python 3.11+, systemd):

```sh
uv tool install cannonball-eos   # or: pipx install cannonball-eos
cannonball --install-service
```

## Pair the camera

On the camera: **Wireless settings > Wi-Fi function > Auto send images to
computer > Auto send: Enable**, then pick your network and this computer.
Switch the camera off and on. A pairing made with Canon's utility keeps working.

## Configure (optional)

Optional, in `~/.config/cannonball/config.toml`; every setting is in
[defaults.toml](https://github.com/thomergil/cannonball/blob/main/cannonball/defaults.toml):

```toml
[download]
destination = "~/Pictures"
```

Logs: `~/Library/Logs/cannonball.log` (macOS), `~/.local/state/cannonball/cannonball.log` (Linux).

## Notes

- The camera and the computer must be on the same network. A VPN, a guest
  network or Wi-Fi client isolation keeps the camera from finding the computer.
  A camera on another network, such as a camera VLAN, can still work if your
  router connects the two networks: see `networks` in defaults.toml.
- Linux firewall: on Debian and Ubuntu there is nothing to do, even with ufw on.
  With firewalld (Fedora Server, for example), allow the camera in:
  `sudo firewall-cmd --permanent --add-service=mdns && sudo firewall-cmd --reload`.
- If a transfer stalls, switch the camera off, wait 10 seconds, switch it on,
  then wait 30 seconds.
- To report a problem, add `log_level = "DEBUG"` at the top of `config.toml`,
  restart Cannonball, repeat what went wrong, and attach the log. Before you
  post it publicly, replace your pairing ID with `<GUID>` everywhere in the log;
  it is the value after `GUID` in the line with `cannonball running:`.

## Advanced use: Docker on NAS

On a Linux server or NAS, such as a Synology, Cannonball can run in Docker:
see [packaging/docker](https://github.com/thomergil/cannonball/blob/main/packaging/docker/README.md).
Docker on a Mac does not work; install the app instead.

## Development

```sh
python3 -m venv env
env/bin/pip install --require-hashes --only-binary :all: -r requirements/base.txt -r requirements/dev.txt
env/bin/python -m pytest
```

## Credits

Protocol from [epsimatic/canon-wifi-downloader](https://github.com/epsimatic/canon-wifi-downloader/blob/85b60cd468af20db3940dec9d1ba7d2a7a229afe/PROTOCOL.md)
and [libgphoto2](https://github.com/gphoto/libgphoto2). Uses
[python-zeroconf](https://github.com/python-zeroconf/python-zeroconf) (LGPL-2.1),
[ifaddr](https://github.com/ifaddr/ifaddr) and [PyObjC](https://github.com/ronaldoussoren/pyobjc).

MIT. Not affiliated with Canon. Canon and EOS are trademarks of Canon Inc.
