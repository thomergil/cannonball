<!-- AI-only. Terse facts. -->
# Docker deployment (Linux host) — 2026-12-29, 2026-12-30
**Status:** released (Docker Hub). Verified 2026-12-30 on a Synology (x86_64, DSM 7.4.1, Container Manager, compose v2.20.1), host networking, pre-release image: logs `mDNS through python-zeroconf`; `local network:` = the one cabled port (other ports self-assigned 169.254, left out); EOS 90D connected seconds after joining Wi-Fi.

## Product
- Issue #1: Docker on a Linux server/NAS. Owner 2026-12-29, verbatim: "Someone that wants to run in a docker container is a more advanced user and should be willing to spend more configuration effort." → Docker never adds steps, settings or code paths to the regular install (2026-11-20-simplicity-scope).
- Files: `packaging/docker/{Dockerfile, Dockerfile.dockerignore (allowlist), compose.yaml, entrypoint.sh, ci-wait.sh, README.md}`; CI `.github/workflows/docker.yml`; publish `scripts/release.sh docker`.
- `network_mode: host` required: camera finds Cannonball through multicast on the LAN. Not expected to work: bridge networking; Docker Desktop on macOS/Windows (containers on the VM's 192.168.65.0/24, not the LAN; test discovery on a Linux host, NAS or bridged VM); rootless Docker.
- `lan` under host networking: sysfs shows the host's devices → normal hardware test. In its own container netns (no device-backed sysfs entry) → every interface counts as LAN (2026-12-29-local-network-scope).
- Users never clone the repo: they `curl` compose.yaml from main (Linux) or paste it into Container Manager's Project editor (Synology). → main's compose.yaml must work with the published `:latest` image (the last release's).
- Docs (owner 2026-12-30): `packaging/docker/README.md` and the main README's "Advanced use: Docker on NAS" say only what a user needs to get it working, zero internals (rule user-docs-no-internals). Reasons stay here.

## Image and compose decisions
- Base `python:<ver>-slim-trixie` pinned by digest. Debian packages `iputils-ping`, `libcap2-bin` (purged after `setcap`) unpinned (exception to rule pinned-wheels-only; see ARCHITECTURE.md and 2026-11-20-dependencies-supply-chain); no avahi tools.
- `setcap cap_net_raw+p /usr/bin/ping`: host networking shares the host's `net.ipv4.ping_group_range`, which often forbids unprivileged ping. Compose `cap_drop: [ALL]`, `cap_add: [NET_RAW]`; omits `no-new-privileges` on purpose (it stops ping from using its file capability).
- `entrypoint.sh` refuses uid 0, gid 0 and supplementary group 0: without a user namespace, container uid 0 is host uid 0, on the host's network namespace; gid 0 gets every host file granted to group 0. Message tells the user to set `user:` in compose.yaml.
- `HOME=/data` (settings, state, `Pictures` on one volume), `PYTHONNOUSERSITE=1` and `python -s`: the writable volume must not inject code via `~/.local`.
- `chmod -R a+rX,go-w /app` after COPY: COPY keeps checkout modes; a strict build-host umask left `/app` unreadable to the non-root user.
- `/etc/localtime` mounted read-only: camera capture times are naive local time; a UTC container shifted every saved mtime.
- Long-syntax binds with `create_host_path: false`: a missing/unmounted folder stops the start instead of Docker creating an empty root-owned one.
- json-file log rotation (`max-size: 10m`, `max-file: 3`).
- Compose `name: cannonball`: default project name from the folder ("docker") collides on a NAS.
- compose.yaml pulls `image: thomergil/cannonball:latest`, no `build:`. User edits three lines marked "change this": `user:` uid:gid, data folder, photos folder (defaults `1000:1000`, `/srv/cannonball`, `/srv/photos`).
- README asks for a dedicated system user, not the user's own login account: with host networking the container can reach the desktop session's sockets (abstract ones too), whose services accept any peer running as that uid.

## Synology (DSM) facts, verified 2026-12-30
- Container Manager (DSM 7.2+) runs on x86_64 and arm64 models only → image is amd64 + arm64.
- New folders under a DSM shared folder inherit DSM ACLs (everyone read); the ACL overrides owner/mode, so `chown` alone does not give the container user write. `chmod` on DSM replaces the ACL with the plain mode. README grants access in DSM's UI instead.
- A DSM user's gid is 100 (`users`), not a group of its own.
- docker needs root on DSM (socket root:root 660); over a non-login SSH session `docker` is not on PATH (`/usr/local/bin/docker`). SSH users must be administrators, and `~/.ssh` needs the user home service.

## Publishing (`scripts/release.sh docker`, docs/RELEASING.md step 5)
- Runs on the release Mac after `publish` (Docker Desktop logged in to Docker Hub; no CI secret); refuses unless HEAD is the release tag and the tree is clean. Modeled on the owner's other project (buildx `--push`, committed tree only).
- `docker buildx build --platform linux/amd64,linux/arm64 --push`, tags `<version>` and `latest`. Image name read from compose.yaml's `image: ...:latest` line (single source). Then runs each platform's pushed image (`--pull always`) and checks `cannonball.__version__` equals the release version.

## Discovery
- No Docker-specific discovery code: the container, like any Linux host, announces through `ZeroconfDiscovery`, only on `lan` interfaces (rules linux-mdns-via-zeroconf, network-scope). The host's avahi-daemon can keep running; no need to stop it.

## CI (`.github/workflows/docker.yml`)
- Separate workflow: a Docker Hub/Debian outage never gates a release (`scripts/release.sh` waits for `test.yml` only).
- Builds the commit's image tagged with the name compose.yaml pulls (`docker compose config --images`) and starts it with `up -d --pull never`, so CI tests the commit's image, not Docker Hub's. The three user lines come from an override file (user `4321:4321`, not the image's 1000; two temp folders) via `COMPOSE_FILE`.
- Asserts: host network mode, running, not restarted; `mDNS through python-zeroconf` in the logs; photos mount writable; ping works with the runner's `ping_group_range` set to `1 0` (the runner's default range allows unprivileged ping, so without `1 0` ping passes even if `setcap` is missing); GUID survives `--force-recreate` (matches `GUID <guid>,` with the comma so `pairing GUID changed from` cannot match); root user/group refusal under `timeout`; exit 0 on stop.
- Log lines it matches carry source comments (`__main__.py` GUID line; one comment in `discovery.py` above the `mDNS through` and `local network: ` lines): changing one of these log lines → update the matching pattern in `docker.yml`.

## Dead ends / rejected
- User settings in `.env` (`CANNONBALL_*`) so tracked compose.yaml stays unedited for `git checkout <tag>`: replaced 2026-12-30; users download or paste compose.yaml, not clone, and Synology users cannot easily create `.env`.
- `build:` in compose.yaml (users build from a release-tag checkout): replaced by the published image.
- armv7 image: Container Manager does not run on 32-bit ARM models.
- Stripping setuid bits from the image: no reachable path to euid 0; defense in depth only.
- Announcing through the host's avahi-daemon over a mounted D-Bus socket (opt-in `compose.override.yaml`, `avahi-utils` in the image; removed 2026-12-30): Canon cameras accept only answers with the records in the additional section, IPv4 first, which avahi never sends, so it can never work (2026-12-30-linux-zeroconf-responder).
- Rejecting the host's own address as a camera: changes camera handling for every user; anyone on the LAN can already pose as the camera.
- Image `USER 65532`: compose always sets `user`.
- Debian snapshot pinning (snapshot.debian.org): brittle, every security fix needs a manual snapshot-date bump.
- Dependabot: not added; left for the owner to decide.

**Touches:** part packaging, part discovery, part lan, interface supervisor→discovery, interface build→release, rule pinned-wheels-only, rule network-scope, rule linux-mdns-via-zeroconf, rule user-docs-no-internals, `packaging/docker/`, `.github/workflows/docker.yml`, `scripts/release.sh`, `docs/RELEASING.md`, `README.md`, `cannonball/discovery.py`, `cannonball/__main__.py`
