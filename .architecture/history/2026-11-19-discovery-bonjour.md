<!-- AI-only. Terse facts. -->
# Discovery and announcement (Bonjour) — 2026-11-19..12-30

## Decisions
- Computer publishes `_autosendimages._tcp` with ITU2's TXT (`sid.canon.com` = pairing GUID upper-case, `mn.canon.com` = name, plus `consts.COMPUTER_TXT`). Port in record = `announce_port` (15741); nothing listens on it; Cannonball always connects out.
- Verified (90D): camera opens PTP/IP only after hearing this computer's record announced while the camera is awake, and turns Wi-Fi OFF within seconds otherwise. Hence re-announce when a known host turns reachable, and every `announce_interval` while idle (rule announce-on-wake).
- Camera's own record (`tid.canon.com` = pairing GUID) is not always published after it has found the computer. So camera addresses come from three sources: config `hosts`, discovery, `state_dir/hosts.json` (remembered). Detection speed target: seconds, not 30 s (owner) — ping every `poll_interval` (1 s); a discovery result wakes the supervisor loop.
- GUID reuse: if the camera was paired with Canon ITU2 on this Mac, use ITU2's `ITU-initiatorGUID` from its plist so no re-pairing is needed; the announced non-config GUID is stored so the pairing survives ITU2's removal (2026-12-29-pairing-guid).
- Observed (90D, 2026-12-29): with nothing left to send, the camera does not join Wi-Fi at all; "camera not on the network" after a full sync is normal.
- Backends: macOS → mDNSResponder via ctypes `dnssd.py` (opens no sockets of its own); Linux → always python-zeroconf, one instance per local-network interface, even where avahi-daemon runs (2026-12-30-linux-zeroconf-responder).
- Scope: the local network found by `lan`, plus optional camera `networks` (2026-12-29-local-network-scope, 2026-12-31-cross-vlan-camera-networks; replaced the private-ranges `networks` default).
- Logging for remote problem reports (2026-12-29): every start logs INFO the responder and the local network with its interfaces; DEBUG logs every mDNS record with full TXT before filtering. README tells reporters to set `log_level = "DEBUG"` and warns the log holds the pairing GUID.
- python-zeroconf 0.154.0 `_handlers/query_handler.py` `_add_address_answers` answers with every ServiceInfo address on every interface → each interface gets its own instance holding only its own address (2026-12-30-linux-zeroconf-responder). VPN and Docker addresses are never included (2026-12-29-local-network-scope).
- Linux firewall facts (verified 2026-12-29): firewalld FedoraWorkstation zone allows UDP 1025-65535 (mDNS passes); FedoraServer and stock public zones do not open that range; UFW `before.rules` accepts 224.0.0.251:5353 by default (re-checked 2026-12-30 in Debian's ufw 0.36.2-10: Debian/Ubuntu need no firewall step); firewalld allows outbound connections by default (Cannonball only connects out).

## Dead ends (do not retry)
- python-zeroconf's own responder on macOS: camera ignores records answered by a second responder; must go through mDNSResponder.
- Announcing through avahi-daemon on Linux (`AvahiDiscovery`, removed 2026-12-30): the camera never accepts avahi's answer (records in the answer section, AAAA first; no setting changes it). This overturns the 2026-12 dead end "python-zeroconf on Linux is worse than Avahi" (PR #3), which rested on avahi publishing each address only on its own interface; the camera rejects avahi's answers anyway, and per-interface instances also make python-zeroconf publish each address only on its own interface (2026-12-30-linux-zeroconf-responder).

**Touches:** part discovery, part dnssd, part supervisor, interface supervisor→discovery, interface discovery(Mac)→dnssd, rule network-scope, rule mac-mdns-via-mdnsresponder, rule announce-on-wake, `cannonball/discovery.py`, `cannonball/dnssd.py`, `cannonball/__main__.py`, `Discovery.RESPONDER`, `ZeroconfDiscovery`, `AvahiDiscovery` (removed)
