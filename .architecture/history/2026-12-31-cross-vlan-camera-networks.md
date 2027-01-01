<!-- AI-only. Terse facts. -->
# `networks` revived: cameras on other networks — 2026-12-31 (contract v13)
**Supersedes:** decision "no setting" and the `networks` retirement (RETIRED notice) in 2026-12-29-local-network-scope.

## Observations
- Issue #7: a camera on an isolated VLAN, with the user's router reflecting mDNS and allowing traffic; Cannonball dropped it as off the local network. PR #8 (shlomki) added `camera_networks`; no real-camera check across VLANs.
- 0.1.5 parsed `networks` with `IPv4Network(n)` (host bits must be 0); its README example was `networks = ["192.168.1.0/24"]`, meaning "work only here". 0.1.6–0.3.1 ignored it with a notice.

## Decisions
- Owner 2026-12-31: the setting is `networks` (not `camera_networks`); default empty, desktop behavior unchanged. It adds camera addresses Cannonball accepts and pings; announcing and browsing stay on the local interfaces.
- Reviving retired `networks`: lines that old config files still hold take effect again with no user action. A line naming a local subnet adds no address; one naming a network beyond the local subnets does, so `Discovery.start` logs one warning naming every `Lan.beyond()` network at every (re)start (owner asked for a log warning, not an alert).
- Parsed as 0.1.5 did, so every line 0.1.5 accepted loads, except one wider than /8 (`lan.MIN_PREFIX`); a malformed line, which 0.1.6–0.3.1 ignored, now stops `load()` with a `ConfigError`. A configured /31 or /32 names a link or one camera, so it has no network or broadcast address to exclude.
- Security panel: a wide entry lets any device publishing our (public) GUID send Cannonball's ping and connect anywhere in it. Prefixes wider than /8 are refused (a /8 still reaches whatever it covers, VPN or public: the warning names it), `lan._no_camera` addresses never count on a configured network, and a local subnet's network/broadcast address stays out even inside a wider configured network. The `did you mean` suggestion for a line with host bits set never names a network wider than /8.
- Router requirements (mDNS reflector, ping, camera port) live in defaults.toml; the README only points there (rule user-docs-no-internals).
- `config.RETIRED` is empty; the mechanism and notice stay for the next retired setting; tests use a made-up key.

## Dead ends (do not retry)
- A separate `camera_networks` next to the retired `networks`: two names for one concept, and the retired notice would still tell users to delete a line that now does the job.
- Refused at final review 2026-12-31 (retry only with new evidence):
  - Ignore a line equal to 0.1.5's default list (10/8, 172.16/12, 192.168/16, 169.254/16): such a line restores the scope 0.1.5 shipped with, no hazard 0.1.5 lacked; the warning names its networks.
  - Exclude this computer's virtual-adapter addresses (VPN, bridge, container) inside a configured network: needs a full adapter scan; Cannonball only pings and connects to the fixed camera port there; the user must list a wide range first.
  - Skip the warning while no local subnet exists: `Lan.beyond()` then names every configured network, all of which widen the scope.

## Open
- Real-camera check across VLANs (issue #7 reporter): camera paired and sending with its network in `networks`.

**Touches:** part lan, part config, part discovery, part supervisor, interface supervisor→lan, interface supervisor→config, interface supervisor→discovery, rule network-scope, rule user-docs-no-internals, `cannonball/lan.py`, `cannonball/config.py`, `cannonball/defaults.toml`, `cannonball/discovery.py`, `cannonball/__main__.py`, `README.md`, `tests/`
