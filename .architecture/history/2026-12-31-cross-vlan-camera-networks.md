<!-- AI-only. Terse facts. -->
# Cross-VLAN camera network allowlist — 2026-12-31

## Decision
- Add top-level `camera_networks`, a strict IPv4 CIDR allowlist, default empty. Do not revive the retired `networks` setting: it was an auto-discovery narrowing filter, while this setting explicitly authorizes routed camera addresses.
- `Lan.networks` and `Lan.interfaces` remain the machine's actual local hardware interfaces/subnets. `Lan.camera_networks` separately carries configured remote camera ranges; address membership allows local usable hosts or configured addresses (including /31 and /32 allowlist entries).
- mDNS browsing and announcements remain bound to the machine's local interfaces. Routed use depends on the router reflecting the camera's Bonjour records and the computer's pairing announcement. The setting does not configure routes, reflectors, or ACLs.
- The supervisor pings and starts PTP/IP sessions only for addresses in local subnets or the explicit allowlist. Router policy must allow Cannonball-to-camera ICMP and TCP/15740; PTP/IP is initiated by Cannonball.

## Checks
- Config validates and deduplicates IPv4 CIDRs; invalid CIDRs, host bits, and IPv6 are rejected.
- Test allowlist membership in `lan`, camera discovery acceptance, and supervisor ping/session gating; keep unconfigured remote cameras blocked.
- Real-camera cross-VLAN validation is still needed before claiming interoperability.

**Touches:** `cannonball/config.py`, `cannonball/defaults.toml`, `cannonball/lan.py`, `cannonball/discovery.py`, `cannonball/__main__.py`, `README.md`, `tests/`
