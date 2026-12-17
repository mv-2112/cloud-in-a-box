#!/usr/bin/env python3
"""Check site.env against this host, then render the Sunbeam manifest and the
undercloud's Terraform variables from it.

Run by install.sh (with site.env exported into the environment), or alone:
    set -a; . ./site.env; set +a; python3 -I render_manifest.py [--check-only]

Address families:
  - Management (MGMT_CIDR, API_RANGE) is single-stack: IPv4 OR IPv6, never both
    (dual-stack management trips Juju bugs). The family of MGMT_CIDR decides.
  - The VM network is dual-stack: IPv4 (EXT_*) plus optional IPv6 (EXT_V6_*).
  - Tenant networks get IPv6 /64s from TENANT_V6_POOL, routed without NAT.

Charms: RELEASE picks the snap's shipped manifest (etc/manifests/<track>/<risk>.yml);
site.env is merged over it. CHARM_CHANNELS overrides are checked against what the
snap ships, and each charm's channel against Charmhub for this host's Ubuntu base.

Stdlib only (plus PyYAML to read the snap's manifest, which Ubuntu ships), so it
runs on a fresh Ubuntu before anything is installed.
"""

import copy
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
MANIFEST = HERE / "manifest.yaml"
TFVARS = HERE.parent / "terraform" / "site.auto.tfvars.json"

# The snap ships a manifest per release channel: RELEASE="2026.1/edge" starts
# from etc/manifests/2026.1/edge.yml and site.env is merged over it, so the
# charm list and channels come from the snap, not from this script.
SNAP_MANIFESTS = Path(os.environ.get("SUNBEAM_MANIFEST_DIR", "/snap/openstack/current/etc/manifests"))
RISKS = ("stable", "candidate", "beta", "edge")  # most to least stable

Net = ipaddress.IPv4Network | ipaddress.IPv6Network
Addr = ipaddress.IPv4Address | ipaddress.IPv6Address
Iface = ipaddress.IPv4Interface | ipaddress.IPv6Interface

errors: list[str] = []
warnings: list[str] = []


def env(name: str, required: bool = True) -> str:
    value = os.environ.get(name, "").strip()
    if required and (not value or value == "CHANGEME"):
        errors.append(f"{name} is not set in site.env")
    return value


def network(name: str, value: str, version: int | None = None) -> Net | None:
    if not value:
        return None
    try:
        net = ipaddress.ip_network(value, strict=True)
    except ValueError as e:
        errors.append(f"{name}={value!r}: {e}")
        return None
    if version and net.version != version:
        errors.append(f"{name}={value!r} must be IPv{version}")
        return None
    return net


def address(name: str, value: str, version: int | None = None) -> Addr | None:
    if not value:
        return None
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        errors.append(f"{name}={value!r} is not an IP address")
        return None
    if version and addr.version != version:
        errors.append(f"{name}={value!r} must be IPv{version}")
        return None
    return addr


def parse_range(name: str, value: str) -> tuple[Addr, Addr] | None:
    try:
        start, end = (ipaddress.ip_address(p.strip()) for p in value.split("-"))
    except ValueError:
        errors.append(f"{name}={value!r} must look like 10.0.0.10-10.0.0.20 or fd00::10-fd00::20")
        return None
    if start.version != end.version:
        errors.append(f"{name}: start and end must be the same IP version")
        return None
    if start > end:
        errors.append(f"{name}: start {start} is after end {end}")
        return None
    return start, end


def host_addrs() -> dict[str, list[Iface]]:
    """Every NIC name -> its addresses (both families; link-local excluded).

    `ip -j addr`, not `ip -4 addr`: the latter omits interfaces with no IPv4
    address, which is exactly what an unaddressed VM NIC looks like.
    """
    out = subprocess.run(["ip", "-j", "addr"], capture_output=True, text=True, check=True).stdout
    result: dict[str, list[Iface]] = {}
    for link in json.loads(out):
        addrs = []
        for a in link.get("addr_info", []):
            if a.get("family") not in ("inet", "inet6"):
                continue
            iface = ipaddress.ip_interface(f"{a['local']}/{a['prefixlen']}")
            if iface.ip.is_link_local:  # fe80::, always present on an up IPv6 link
                continue
            addrs.append(iface)
        result[link["ifname"]] = addrs
    return result


# --------------------------------------------------------------------------
# Base manifest: the snap's shipped manifest for RELEASE, with site.env merged
# over it. Charm channels are checked against it and against Charmhub.
# --------------------------------------------------------------------------


class CharmhubUnavailable(Exception):
    pass


def parse_channel(channel: str) -> tuple[str, str]:
    """'4.0/edge' -> ('4.0', 'edge'); 'edge' -> ('latest', 'edge'); '4.0' -> ('4.0', 'stable')."""
    parts = channel.strip().split("/")
    if len(parts) == 1:
        return ("latest", parts[0]) if parts[0] in RISKS else (parts[0], "stable")
    return parts[0], parts[1]


def norm_channel(channel: str) -> str:
    track, risk = parse_channel(channel)
    return f"{track}/{risk}"


def _track_key(track: str) -> tuple[int, ...] | None:
    m = re.fullmatch(r"v?(\d+(?:\.\d+)*)", track)
    return tuple(int(p) for p in m.group(1).split(".")) if m else None


def _risk_rank(risk: str) -> int:
    return RISKS.index(risk) if risk in RISKS else len(RISKS)


def compare_channels(default: str, override: str) -> str | None:
    """Why `override` is lesser than (or merely different from) `default`.

    "same", "older" (older track), "less stable" (same track, riskier),
    "unordered" (tracks that can't be ranked, e.g. latest vs 4.0), or None if
    the override is as good or better.
    """
    dt, dr = parse_channel(default)
    ot, orr = parse_channel(override)
    if (dt, dr) == (ot, orr):
        return "same"
    if dt == ot:
        return "less stable" if _risk_rank(orr) > _risk_rank(dr) else None
    dk, ok = _track_key(dt), _track_key(ot)
    if dk and ok:
        return "older" if ok < dk else None
    return "unordered"


def load_base(release: str) -> tuple[dict | None, Path]:
    """The snap's shipped manifest for RELEASE, or (None, the path it should be at)."""
    track, risk = parse_channel(release)
    path = SNAP_MANIFESTS / track / f"{risk}.yml"
    if not path.is_file():
        return None, path
    import yaml  # python3-yaml ships with Ubuntu (cloud-init needs it)

    return yaml.safe_load(path.read_text()) or {}, path


def charm_entries(manifest: dict):
    """Yield (name, entry) for every charm under core and features."""
    core = ((manifest.get("core") or {}).get("software") or {}).get("charms") or {}
    for name, cfg in core.items():
        if isinstance(cfg, dict):
            yield name, cfg
    for feat in (manifest.get("features") or {}).values():
        for name, cfg in ((((feat or {}).get("software") or {}).get("charms")) or {}).items():
            if isinstance(cfg, dict):
                yield name, cfg


def deep_merge(base: dict, over: dict) -> dict:
    """`over` wins; dicts merge recursively, everything else (lists too) is replaced."""
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def check_overrides(base: dict, overrides: dict[str, str]) -> list[str]:
    """Warnings for CHARM_CHANNELS entries that are lesser than the shipped manifest's."""
    shipped = {name: cfg["channel"] for name, cfg in charm_entries(base) if cfg.get("channel")}
    out: list[str] = []
    for name, chan in overrides.items():
        if not chan:
            continue
        if name not in shipped:
            out.append(
                f"CHARM_CHANNELS: {name} is not in the shipped manifest (typo, or a charm Sunbeam "
                "doesn't manage for this release); it will be added as given"
            )
            continue
        why = compare_channels(shipped[name], chan)
        if why == "same":
            out.append(f"CHARM_CHANNELS: {name}={chan} is what the snap already ships; the override is redundant, remove it")
        elif why == "older":
            out.append(f"CHARM_CHANNELS: {name}={chan} is an OLDER track than the shipped {shipped[name]}; stale override?")
        elif why == "less stable":
            out.append(
                f"CHARM_CHANNELS: {name}={chan} is LESS STABLE than the shipped {shipped[name]}; "
                "if it was added to work around a missing stable charm, try removing it"
            )
        elif why == "unordered":
            out.append(
                f"CHARM_CHANNELS: {name}={chan} is on a different track from the shipped {shipped[name]}; "
                "can't tell which is newer, check this is intended"
            )
    return out


def apply_charm_settings(base: dict, release: str, charm_channel: str, overrides: dict[str, str]) -> dict:
    """The shipped manifest plus CHARM_CHANNEL and CHARM_CHANNELS.

    CHARM_CHANNEL (when it differs from RELEASE) moves every charm that follows
    the release track, and the snap-channel its charm installs, to that channel.
    Charms on their own track (rabbitmq-k8s 4.0/..., role-distributor latest/...)
    are left alone: use CHARM_CHANNELS for those.
    """
    out = copy.deepcopy(base)
    rel_track = parse_channel(release)[0]
    if charm_channel and charm_channel != release:
        for _name, cfg in charm_entries(out):
            if cfg.get("channel") and parse_channel(cfg["channel"])[0] == rel_track:
                cfg["channel"] = charm_channel
            conf = cfg.get("config")
            if isinstance(conf, dict) and conf.get("snap-channel") and parse_channel(conf["snap-channel"])[0] == rel_track:
                conf["snap-channel"] = charm_channel
    seen: set[str] = set()
    for name, cfg in charm_entries(out):
        if overrides.get(name):
            cfg["channel"] = overrides[name]
            seen.add(name)
    for name, chan in overrides.items():
        if chan and name not in seen:
            out.setdefault("core", {}).setdefault("software", {}).setdefault("charms", {})[name] = {"channel": chan}
    return out


def host_base() -> str | None:
    """Ubuntu version of this host, e.g. '26.04'."""
    try:
        for line in Path("/etc/os-release").read_text().splitlines():
            if line.startswith("VERSION_ID="):
                return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return None


def charmhub_channels(name: str, timeout: int = 15) -> dict[str, set[str]] | None:
    """{channel: {bases}} for a charm; None if Charmhub has no such charm."""
    url = f"https://api.charmhub.io/v2/charms/info/{name}?fields=channel-map"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise CharmhubUnavailable(f"HTTP {e.code}") from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise CharmhubUnavailable(str(e)) from e
    out: dict[str, set[str]] = {}
    for entry in data.get("channel-map", []):
        ch = entry.get("channel") or {}
        base = ch.get("base") or {}
        if ch.get("name") and base.get("channel"):
            out.setdefault(norm_channel(ch["name"]), set()).add(base["channel"])
    return out


def _suggest_channel(chans: dict[str, set[str]], want: str, target: str) -> str | None:
    ok = [c for c, bases in chans.items() if target in bases]
    same = [c for c in ok if parse_channel(c)[0] == parse_channel(want)[0]]
    pool = sorted(same or ok, key=lambda c: _risk_rank(parse_channel(c)[1]))
    return pool[0] if pool else None


def charmhub_check(manifest: dict, target: str | None, mode: str = "warn", fetch=charmhub_channels):
    """Does each charm's channel have a build for the host's Ubuntu base?

    Charms deployed to the host (machine model) must match the host base; this
    is what failed for role-distributor on 26.04 ("charm or bundle not found
    for channel latest/stable, base amd64/ubuntu/26.04"). Charms named *-k8s
    run in Kubernetes with their own base, so they are skipped. That is a
    naming heuristic, so by default this only warns (mode "error" blocks, "off"
    skips). Returns (warnings, errors).
    """
    if mode == "off" or not target:
        return [], []
    todo = {name: norm_channel(cfg["channel"]) for name, cfg in charm_entries(manifest)
            if cfg.get("channel") and not name.endswith("-k8s")}
    warn: list[str] = []
    err: list[str] = []
    sink = err if mode == "error" else warn

    def one(name: str):
        try:
            return name, fetch(name), None
        except CharmhubUnavailable as e:
            return name, None, str(e)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(one, sorted(todo)))

    down = [why for _n, _c, why in results if why]
    if down:
        warn.append(f"Charmhub unreachable ({down[0]}): skipped the ubuntu@{target} base check for {len(down)} charm(s)")
    for name, chans, why in results:
        if why:
            continue
        want = todo[name]
        if chans is None:
            warn.append(f"{name}: not found on Charmhub (renamed or private?)")
        elif not chans:
            warn.append(f"{name}: Charmhub gave no base information; skipped")
        elif want not in chans:
            sink.append(f"{name}: channel {want} does not exist on Charmhub (has: {', '.join(sorted(chans))})")
        elif target not in chans[want]:
            s = _suggest_channel(chans, want, target)
            hint = f'; try CHARM_CHANNELS="{name}={s}"' if s else f"; no channel of {name} has a {target} build"
            sink.append(
                f"{name}: {want} has no ubuntu@{target} build (has {', '.join(sorted(chans[want]))}). "
                f"Deploying it to this host will fail{hint}"
            )
    return warn, err


# --------------------------------------------------------------------------
# Host state that breaks Juju's LXD containers
# --------------------------------------------------------------------------


def _run(cmd: list[str]) -> str | None:
    """stdout of cmd, or None if it can't run (missing, or sudo wants a password)."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def _active(unit: str) -> bool:
    try:
        return subprocess.run(["systemctl", "is-active", "--quiet", unit], timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def host_preflight(nics: dict) -> None:
    """Docker and firewall state that makes Juju's bootstrap fail at 'apt-get update'.

    Docker sets the iptables FORWARD policy to DROP and, if it is removed or
    stopped, leaves that and its DOCKER-* chains loaded until reboot. LXD's own
    rules can't override a DROP policy, so Juju's controller container comes up
    but can't reach the network. The policy is read with `sudo -n`; if that
    needs a password the check falls back to what needs no privileges.
    """
    docker_running = _active("docker")
    docker_installed = bool(shutil.which("docker") or shutil.which("dockerd"))
    docker0 = "docker0" in nics

    rules = _run(["sudo", "-n", "iptables", "-S", "FORWARD"])
    policy = None
    lxd_allowed = False
    if rules is not None:
        policy = "DROP" if "-P FORWARD DROP" in rules else "ACCEPT"
        lxd_allowed = any("lxdbr0" in ln and ln.endswith("-j ACCEPT") for ln in rules.splitlines() if ln.startswith("-A FORWARD"))

    allow_lxd = (
        "sudo iptables -I DOCKER-USER -i lxdbr0 -j ACCEPT; "
        "sudo iptables -I DOCKER-USER -o lxdbr0 -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT"
    )
    if policy == "DROP" and not lxd_allowed:
        if docker_running:
            errors.append(
                "Docker is running and has set the iptables FORWARD policy to DROP: Juju's LXD containers "
                "would have no network and bootstrap fails at 'apt-get update'. Stop and remove Docker "
                f"(sudo apt purge docker.io; reboot), or allow LXD's bridge: {allow_lxd}"
            )
        else:
            errors.append(
                "the iptables FORWARD policy is DROP"
                + (" (Docker's rules are still loaded although it isn't running)" if docker0 or docker_installed else "")
                + ": Juju's LXD containers would have no network and bootstrap fails at 'apt-get update'. "
                "Reboot to clear it, or: sudo apt purge docker.io; sudo ip link delete docker0; "
                "sudo iptables -P FORWARD ACCEPT (the DOCKER-* chains stay until reboot)"
            )
    elif policy is None and (docker_running or docker0):
        warnings.append(
            "Docker's bridge (docker0) is present and the iptables FORWARD policy couldn't be read "
            "(no passwordless sudo). If it is DROP, Juju's LXD containers get no network; check: "
            "sudo iptables -S FORWARD | head -1"
        )
    elif docker_installed or docker_running:
        warnings.append(
            "Docker is installed: it sets the iptables FORWARD policy to DROP whenever it starts, which "
            f"breaks LXD containers (Juju's too). Remove it, or allow LXD's bridge: {allow_lxd}"
        )
    elif docker0:
        warnings.append("a stale docker0 bridge exists (Docker was removed); sudo ip link delete docker0, or reboot")

    if _active("ufw"):
        warnings.append(
            "ufw is active and may block routed traffic from LXD's bridge: "
            "sudo ufw allow in on lxdbr0; sudo ufw route allow in on lxdbr0; sudo ufw route allow out on lxdbr0"
        )


def main() -> int:
    check_only = "--check-only" in sys.argv

    # --- Management: single-stack, family taken from MGMT_CIDR ---
    mgmt = network("MGMT_CIDR", env("MGMT_CIDR"))
    family = mgmt.version if mgmt else None
    api = parse_range("API_RANGE", env("API_RANGE"))

    # --- VM network: IPv4 required, IPv6 optional ---
    ext = network("EXT_CIDR", env("EXT_CIDR"), version=4)
    gw = address("EXT_GATEWAY", env("EXT_GATEWAY"), version=4)
    pool = parse_range("EXT_RANGE", env("EXT_RANGE"))
    ingress_ip = address("PLATFORM_INGRESS_IP", env("PLATFORM_INGRESS_IP", required=False), version=4)
    ext6 = network("EXT_V6_CIDR", env("EXT_V6_CIDR", required=False), version=6)
    gw6 = address("EXT_V6_GATEWAY", env("EXT_V6_GATEWAY", required=False), version=6)
    tenant6 = network("TENANT_V6_POOL", env("TENANT_V6_POOL", required=False), version=6)

    ext_nic = env("EXT_NIC")
    ext_type = env("EXT_NETWORK_TYPE")
    vlan = env("EXT_VLAN_ID", required=False)
    region = env("REGION")
    release = env("RELEASE")
    # Default: the charms follow the snap's channel (snap 2026.1/edge ->
    # charms 2026.1/edge). "default" leaves Sunbeam's own choice.
    charm_channel = env("CHARM_CHANNEL", required=False) or release
    charm_overrides = {}
    for item in env("CHARM_CHANNELS", required=False).split(","):
        if item.strip():
            name, _, chan = item.strip().partition("=")
            if not chan:
                errors.append(f"CHARM_CHANNELS entry {item!r} must look like charm-name=track/risk")
            charm_overrides[name.strip()] = chan.strip()
    disks = [d.strip() for d in env("CEPH_DISKS").split(",") if d.strip()]
    wipe = env("CEPH_WIPE", required=False).lower() == "true"
    fqdn = os.environ.get("NODE_FQDN") or socket.getfqdn()
    # Names this cloud wherever two clouds share a router (tenant IPv6 route
    # tags). Defaults to the host's short name.
    cloud_name = env("CLOUD_NAME", required=False) or fqdn.split(".")[0]

    # --- Node name: Sunbeam keys per-node settings by FQDN ---
    if "." not in fqdn:
        errors.append(
            f"hostname {fqdn!r} has no domain. Sunbeam needs an FQDN "
            "(set one in /etc/hosts, e.g. '192.168.88.252 mz640test.lab.home.arpa mz640test')"
        )

    nics = host_addrs()
    host_preflight(nics)

    # --- Management address on this host ---
    mgmt_ip = None
    if mgmt:
        on_mgmt = [(n, i) for n, ifs in nics.items() for i in ifs if i.ip in mgmt and n != ext_nic]
        if not on_mgmt:
            errors.append(f"this host has no address in MGMT_CIDR {mgmt}")
        else:
            mgmt_ip = on_mgmt[0][1].ip
            if family == 6:
                warnings.append(
                    f"IPv6 management: make {mgmt_ip} static (netplan), not SLAAC/privacy, or the "
                    "cluster's address can change under it. IPv6 management is less proven on Sunbeam than IPv4"
                )

    # --- Name resolution: FQDN -> management address (router DNS or /etc/hosts) ---
    if mgmt_ip and "." in fqdn:
        try:
            resolved = {
                ipaddress.ip_address(a[4][0].split("%")[0])
                for a in socket.getaddrinfo(fqdn, None)
            }
        except socket.gaierror:
            resolved = set()
        if mgmt_ip not in resolved:
            found = ", ".join(sorted(map(str, resolved))) or "nothing"
            warnings.append(
                f"{fqdn} resolves to {found}, not this host's management address {mgmt_ip}. "
                "Add it to the router's DNS (HomeLab RB4011_v4, src/lablan/34-dns.rsc) and make sure "
                "/etc/hosts doesn't map it to 127.0.1.1"
            )

    # --- API range: same family as management, inside it, not the host ---
    if api and mgmt:
        if api[0].version != family:
            errors.append(
                f"API_RANGE is IPv{api[0].version} but MGMT_CIDR is IPv{family}: management is "
                "single-stack, so both must be the same family"
            )
        else:
            if api[0] not in mgmt or api[1] not in mgmt:
                errors.append(f"API_RANGE {api[0]}-{api[1]} must sit inside MGMT_CIDR {mgmt}")
            if mgmt_ip and api[0] <= mgmt_ip <= api[1]:
                errors.append(f"API_RANGE contains this host's own address {mgmt_ip}")
            if int(api[1]) - int(api[0]) + 1 < 10:
                warnings.append("API_RANGE has fewer than 10 addresses; Sunbeam publishes several services")
            if family == 4:
                warnings.append(f"make sure {api[0]}-{api[1]} is outside your router's DHCP pool")

    # --- VM network, IPv4 ---
    if ext and mgmt and ext.version == mgmt.version and ext.overlaps(mgmt):
        errors.append(f"EXT_CIDR {ext} overlaps MGMT_CIDR {mgmt}: VM traffic must stay off the management network")
    if ext:
        if gw and gw not in ext:
            errors.append(f"EXT_GATEWAY {gw} is not inside EXT_CIDR {ext}")
        if pool and pool[0].version != 4:
            errors.append("EXT_RANGE must be IPv4 (floating IPs are IPv4; IPv6 is routed, not floated)")
        elif pool:
            if pool[0] not in ext or pool[1] not in ext:
                errors.append(f"EXT_RANGE must sit inside EXT_CIDR {ext}")
            if gw and pool[0] <= gw <= pool[1]:
                errors.append("EXT_RANGE must not include EXT_GATEWAY")
            warnings.append(f"make sure the router runs no DHCP on the VM VLAN, or its pool is outside {pool[0]}-{pool[1]}")
        # The platform ingress's fixed floating IP: inside the VM network,
        # outside the pool (so Neutron never hands it to anything else).
        if ingress_ip:
            if ingress_ip not in ext:
                errors.append(f"PLATFORM_INGRESS_IP {ingress_ip} is not inside EXT_CIDR {ext}")
            elif pool and pool[0].version == 4 and pool[0] <= ingress_ip <= pool[1]:
                errors.append(f"PLATFORM_INGRESS_IP {ingress_ip} is inside EXT_RANGE: pick one outside it, so no other floating IP can take it")
            elif ingress_ip == gw:
                errors.append("PLATFORM_INGRESS_IP must not be EXT_GATEWAY")
        else:
            warnings.append("PLATFORM_INGRESS_IP unset: the admin cluster's ingress gets a random floating IP, which changes on rebuild (DNS can't point at it)")

    # --- VM network, IPv6 (optional) ---
    if ext6 or gw6:
        if not (ext6 and gw6):
            errors.append("set both EXT_V6_CIDR and EXT_V6_GATEWAY, or neither")
        else:
            if ext6.prefixlen != 64:
                errors.append(f"EXT_V6_CIDR {ext6} must be a /64 (SLAAC needs exactly /64)")
            if gw6 not in ext6:
                errors.append(f"EXT_V6_GATEWAY {gw6} is not inside EXT_V6_CIDR {ext6}")
            if mgmt and family == 6 and ext6.overlaps(mgmt):
                errors.append(f"EXT_V6_CIDR {ext6} overlaps MGMT_CIDR {mgmt}")
            if not ext6.is_private:
                warnings.append(
                    f"EXT_V6_CIDR {ext6} is a global prefix; if your ISP's delegation is dynamic, "
                    "prefer the VLAN's stable ULA /64"
                )
    if tenant6:
        if not ext6:
            errors.append("TENANT_V6_POOL needs EXT_V6_CIDR/EXT_V6_GATEWAY: tenant IPv6 is routed via the external network")
        if tenant6.prefixlen > 56:
            errors.append(f"TENANT_V6_POOL {tenant6} is too small; use /56 or larger (each tenant network takes a /64)")
        for other_name, other in (("EXT_V6_CIDR", ext6), ("MGMT_CIDR", mgmt if family == 6 else None)):
            if other and tenant6.overlaps(other):
                errors.append(f"TENANT_V6_POOL {tenant6} overlaps {other_name} {other}")

    # --- The VM NIC: exists, unaddressed (both families), has link ---
    if ext_nic and ext_nic != "CHANGEME":
        if ext_nic not in nics:
            errors.append(f"EXT_NIC {ext_nic!r} doesn't exist (see: ip -br link)")
        elif any(i.version == 4 for i in nics[ext_nic]):
            errors.append(
                f"EXT_NIC {ext_nic} has IPv4 addresses ({', '.join(map(str, nics[ext_nic]))}); "
                "Sunbeam needs it unaddressed. It must not be the management NIC."
            )
        elif nics[ext_nic]:
            # IPv6 only: router-advertised (SLAAC) addresses. The switch port is
            # carrying something untagged; it should be a tagged-only trunk. Warn
            # rather than block: the addresses alone don't stop the install.
            warnings.append(
                f"EXT_NIC {ext_nic} has IPv6 addresses ({', '.join(map(str, nics[ext_nic]))}) from router "
                "adverts, so its switch port is passing untagged traffic (management?). Make that port a "
                "tagged-only trunk (HomeLab RB4011_v4, lablan/30-bridge.rsc), and set 'accept-ra: false' "
                f"and 'link-local: []' for {ext_nic} in netplan"
            )
        else:
            # No link = VMs get no connectivity, silently. Warn, don't block:
            # the cable may simply not be patched yet.
            try:
                carrier = Path(f"/sys/class/net/{ext_nic}/carrier").read_text().strip()
            except OSError:
                carrier = "0"  # unreadable when the link is administratively down
            if carrier != "1":
                warnings.append(f"EXT_NIC {ext_nic} has no link (cable/switch port?); VMs won't be reachable until it does")

    if ext_type not in ("flat", "vlan"):
        errors.append("EXT_NETWORK_TYPE must be flat or vlan")
    vlan_id = None
    if ext_type == "vlan":
        if not vlan.isdigit() or not 1 <= int(vlan) <= 4094:
            errors.append("EXT_VLAN_ID must be 1-4094 when EXT_NETWORK_TYPE=vlan")
        else:
            vlan_id = int(vlan)

    # --- Ceph disks ---
    for d in disks:
        if not Path(d).exists():
            errors.append(f"CEPH_DISKS entry {d} doesn't exist (./utils/ceph-disks.py lists this host's disks)")
        elif not d.startswith("/dev/disk/by-id/"):
            warnings.append(f"{d}: prefer /dev/disk/by-id paths, sdX names can change across reboots")

    # --- Charm channels: the snap's shipped manifest for RELEASE is the base ---
    base_path = None
    if release and charm_channel != "default":
        base, base_path = load_base(release)
        if base is None:
            (warnings if check_only else errors).append(
                f"no shipped manifest for RELEASE {release!r} ({base_path}); install the snap first: "
                f"sudo snap install openstack --channel {release}"
            )
            base = {}
        else:
            warnings.extend(check_overrides(base, charm_overrides))
        base_merged = apply_charm_settings(base, release, charm_channel, charm_overrides)
        if base:
            w, e = charmhub_check(base_merged, host_base(), os.environ.get("CHARMHUB_BASE_CHECK", "warn").lower())
            warnings.extend(w)
            errors.extend(e)
    else:
        base_merged = apply_charm_settings({}, release or "", "", charm_overrides)

    for w in warnings:
        print(f"warning: {w}")
    if errors:
        for e in errors:
            print(f"error: {e}", file=sys.stderr)
        return 1
    if check_only:
        charms = "Sunbeam's default" if not charm_channel or charm_channel == "default" else charm_channel
        print(f"site.env OK (management IPv{family}, VM network IPv4{' + IPv6' if ext6 else ' only'}, "
              f"OpenStack charms {charms}{', plus ' + str(len(charm_overrides)) + ' override(s)' if charm_overrides else ''})")
        return 0

    # Sunbeam is told only about IPv4 on the external network (it bridges the
    # NIC and builds nothing else there). IPv6 subnets are added by the
    # undercloud Terraform.
    external = {
        "nics": {fqdn: ext_nic},
        "cidr": str(ext),
        "gateway": str(gw),
        "range": f"{pool[0]}-{pool[1]}",
        "network_type": ext_type,
        "segmentation_id": vlan_id,
    }

    manifest = {
        "core": {
            "config": {
                "proxy": {"proxy_required": False},
                # Single family: IPv4 or IPv6, never both.
                "bootstrap": {"management_cidr": str(mgmt)},
                "region": region,
                "database": "single",
                # OpenStack API endpoints: load-balancer range on the management network.
                "k8s-addons": {"loadbalancer": f"{api[0]}-{api[1]}"},
                # No demo user/project/network. The undercloud Terraform owns
                # flavors and the external network instead.
                "user": {
                    "run_demo_setup": False,
                    "remote_access_location": "remote",
                },
                # VM access: its own NIC/VLAN, physnet1.
                "external-networks": {"physnet1": external},
                "microceph_config": {
                    fqdn: {
                        "osd_devices": disks,
                        "dangerous_i_acknowledge_i_will_lose_data_wipe_disks": wipe,
                    }
                },
            }
        }
    }

    # The shipped manifest (with CHARM_CHANNEL / CHARM_CHANNELS applied) is the
    # base; the site settings above are merged over it.
    manifest = deep_merge(base_merged, manifest)

    header = (
        "# Generated by render_manifest.py from site.env. Edit site.env, not this file.\n"
        f"# Node: {fqdn}\n"
        f"# Base: {base_path or 'none (CHARM_CHANNEL=default)'}\n\n"
    )
    try:
        import yaml  # python3-yaml ships with Ubuntu (cloud-init needs it)

        body = yaml.safe_dump(manifest, sort_keys=False, default_flow_style=False)
    except ImportError:
        body = json.dumps(manifest, indent=2) + "\n"  # JSON is valid YAML

    MANIFEST.write_text(header + body)
    print(f"wrote {MANIFEST}")

    tfvars = {
        "region": region,
        "cloud_name": cloud_name,
        "management_ip_version": family,
        "external_network_config": {
            "cidr": str(ext),
            "gateway": str(gw),
            "range": f"{pool[0]}-{pool[1]}",
            "network_type": ext_type,
            "segmentation_id": vlan_id,
            "ipv6_cidr": str(ext6) if ext6 else None,
            "ipv6_gateway": str(gw6) if gw6 else None,
        },
        "tenant_ipv6_pool": str(tenant6) if tenant6 else None,
        "platform_ingress_ip": str(ingress_ip) if ingress_ip else None,
    }
    TFVARS.write_text(json.dumps(tfvars, indent=2) + "\n")
    print(f"wrote {TFVARS}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
