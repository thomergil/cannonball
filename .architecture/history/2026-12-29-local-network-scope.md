<!-- AI-only. Terse facts. -->
# Local network scope (`lan`) and retired settings — 2026-12-29 (contract v7)

## Decisions
- Scope = subnets of this computer's hardware Wi-Fi/Ethernet interfaces, found by `lan.current()`, plus optional `networks` for camera addresses only, default empty (2026-12-31-cross-vlan-camera-networks). Owner, verbatim (2026-12-29, before `networks` returned): "It should always work on the user's local network, whatever weird settings they are, and not depend on luck that we guess their prefix correctly." and "remove the networks setting in it. This should just work without any configuration." Priority: works with no configuration for the average user; Docker users are advanced and should expect to configure more.
- Hardware test: macOS SystemConfiguration `SCNetworkInterfaceCopyAll` (ctypes; cached by interface-name set; leaves out Docker Desktop `feth*`, `utun` VPNs, `awdl`, `llw`). Linux `/sys/class/net/<if>/device`, or a hardware `lower_*` link (bridge, bond, VLAN); `eth0:1` label = `eth0`.
- "Every interface counts" only when hardware cannot be told apart, decided from sysfs as a whole: no sysfs, or no device-backed sysfs entry at all (a container's own netns). A computer with sysfs devices but no addressed hardware interface gets an empty `Lan`.
- Excluded: loopback, 169.254/16, IPv6, prefix < `MIN_PREFIX` (/8: misconfig or hostile DHCP would make every address local), prefix > `MAX_PREFIX` (/30: a /31 or /32 address holds no camera, and as the interface's first address it was announced in place of the real one; review finding, 0.1.7). `addr in lan` False for a subnet's network/broadcast address.
- Read failure → keep last good `Lan`, warn once per error kind (never falls back to every interface).
- Supervisor reads `lan.current()` once per tick, passes it to discovery and `check_host`. A host off the network is not pinged and counts as a missed ping; `Hosts` keeps remembered hosts whatever the network (the computer may be on another network for now).
- Configured `hosts` not IPv4 → warned about and ignored by `Hosts` (config no longer validates them).
- Every backend announces only on `lan`; the Avahi exception (avahi-daemon's own interface settings) ended when `AvahiDiscovery` was removed on 2026-12-30. The README leaves this out (owner, 2026-12-30: not something the average user needs); it asks only that a posted log have the pairing ID replaced.
- Retired settings: `config.RETIRED` {top-level key → reason}; `load()` pops them before the defaults-as-schema check and lists them in `Config.retired`, so an old file still loads; `supervisor()` warns per key. Reason it matters: the released v0.1.5 README showed a `networks` line in its example config.
- Retired-settings notice (macOS), owner asked: "the user should be notified with a 'Don't tell me again' checkbox". Third modal (rule alert-once): `MenuBar.check_retired` from `checkAlerts_`, once per launch, after `LOCAL_NETWORK_GRACE`, not while Local Network is blocked (`MacDiscovery.denied()` keeps a refusal across discovery restarts; it once cleared on restart, so the notice could slip in while access was still refused) (keeps the system prompt first). Informational `menubar.notice` (OK + suppression checkbox); ticked keys added to `state_dir/retired-settings-suppressed.json` (JSON list, `disk.replace_text`; write failure logged). Unreadable or damaged file → treated as empty, notice shown again.
- Two timers: `refresh:` (display only) runs in `NSRunLoopCommonModes`, so the icon and status keep updating while the menu or an alert is open; `checkAlerts:` (the Local Network alert and the retired-settings notice) runs in the default mode only. A timer does not fire again during its own callout, so a `runModal` inside the display timer froze the menu for as long as the alert stayed open; and in common modes an alert could open from inside the menu's tracking loop.

## Limitations (owner-agreed)
- Link-local-only (169.254) networks unsupported. No VPN cameras. Routed cameras only through `networks` (2026-12-31). /31 and /32 links hold no camera.
- Docker: works only with `--network host` on a Linux host, or macvlan/LXC/nspawn (container fallback). Not with the default bridge or Docker Desktop on Mac/Windows. Rootless: expected not to work (unverified). python-zeroconf running on a host that also runs avahi-daemon is the normal Linux setup (2026-12-30-linux-zeroconf-responder).

## Dead ends (do not retry)
- Configurable `networks` allowlist defaulting to RFC 1918 + 169.254/16 (2026-11-19 default): failed on CGNAT (e.g. 100.64.0.0/10) and public-address LANs.
- `networks` kept as an optional narrowing allowlist (proposed by the security panel): owner wants no narrowing; `networks` only adds camera networks (2026-12-31).
- Flags-only rule (up, broadcast, not point-to-point): Docker Desktop's `feth*` pass it (verified live).
- "No hardware → every interface" decided from addressed interfaces only: a laptop with Wi-Fi down and Docker running would treat docker0 as the LAN.
- Falling back to every interface when reading fails: a read error would accept cameras on any interface, VPN and Docker included.
- Rejecting this computer's own address as a camera: breaks the macOS round-trip test; a local container is already trusted.
- `ConfigError` for hostnames in `hosts`: after an upgrade, an existing config with a hostname would stop the app from starting.

**Touches:** part lan, part config, part supervisor, part discovery, part menubar, interface supervisor→lan, interface supervisor→discovery, interface supervisor→config, interface user→cannonball, rule network-scope, rule alert-once, rule no-upward-dependency, `cannonball/lan.py`, `cannonball/config.py`, `cannonball/__main__.py`, `cannonball/discovery.py`, `cannonball/menubar.py`, `cannonball/defaults.toml`
