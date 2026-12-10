# Base Rate public web deployment

`https://baserate.sieralabs.com/` is served by `web/server.py` (stdlib-only
HTTP server) running as a systemd service on the droplet, published through
the Coolify Traefik proxy. This directory holds the two deployment files so
the setup is reproducible from the repo.

Files:

- `baserate-web.service` — systemd unit, installed at
  `/etc/systemd/system/baserate-web.service`
- `baserate.yaml` — Traefik dynamic route, installed at
  `/data/coolify/proxy/dynamic/baserate.yaml`

## Why the server binds 0.0.0.0:3000

The Traefik container (Coolify `coolify-proxy`, docker network 172.18.0.0/16)
reaches host backends at `http://172.18.0.1:PORT`. A socket bound to
`127.0.0.1` only is not reachable from the container, so the unit starts the
server with `--host 0.0.0.0 --port 3000 --trust-proxy`:

- `0.0.0.0` accepts both local health checks (`127.0.0.1:3000`) and the
  proxy (`172.18.0.1:3000`). The droplet firewall (`ufw`, default deny
  incoming) keeps port 3000 closed to both the public internet and any
  other container on the Docker network. Delete any pre-existing subnet
  rule allowing `172.18.0.0/16` to port 3000 (`ufw status numbered` then
  `ufw delete <num>`) before enabling `--trust-proxy`, and allow only the
  `coolify-proxy` container's IP to the host bridge address (installed in
  step 3 below). **Proxy IP contract:** step 3 pins port `3000` to
  `coolify-proxy`'s current container IPv4 address — either configure a
  static IPv4 for `coolify-proxy` in its Docker Compose network
  configuration, or re-run step 3 whenever `coolify-proxy` is recreated or
  upgraded and immediately re-verify `https://baserate.sieralabs.com/api/health`
  with the Verify-section command so a new container IP does not break the
  public route. A standalone step-3 refresh does not recreate an archived
  rollback snapshot.
- `--trust-proxy` makes the per-client rate limiter use the last
  `X-Forwarded-For` hop instead of the Traefik container's own address.
  Only use it behind exactly one reverse proxy.

## Install

If the server was started by hand (nohup), leave it running until the
snapshot in step 2: the install identifies it in step 0, records its launch
details for rollback, and stops it only after preflight succeeds. As long as
it holds `127.0.0.1:3000`, the unit's bind retries and the loopback checks
below can otherwise keep passing against the old process, which Traefik
cannot reach.

```bash
# 0. verify we are in the unit's WorkingDirectory checkout (/root/long-tail/baserate)
#    and scan ALL listeners on port 3000 before signalling anything. Each
#    candidate's /proc/$pid/exe must be Python and NUL-delimited /proc/$pid/cmdline
#    must run /root/long-tail/baserate/web/server.py as its script; any other
#    listener aborts cleanly without killing the existing process.
cd /root/long-tail/baserate || exit 1
[ "$(pwd -P)" = "/root/long-tail/baserate" ] || { echo "run from /root/long-tail/baserate"; exit 1; }

unit_pid=$(systemctl show -p MainPID --value baserate-web.service \
           2>/dev/null || echo 0)
legacy_scan=$(python3 - "$unit_pid" <<'PY' || exit 1
import json, os, re, subprocess, sys
unit_pid = sys.argv[1]

def proc_starttime(pid):
    with open(f"/proc/{pid}/stat", encoding="utf-8", errors="surrogateescape") as f:
        stat = f.read()
    return stat[stat.rfind(")") + 2:].split()[19]

out = subprocess.check_output(["ss", "-tlnpH", "sport = :3000"], text=True)
pids = sorted(set(re.findall(r"pid=(\d+)", out)))
legacy, conflicts, scan_entries = [], [], []
for pid in pids:
    if pid == unit_pid:
        continue
    try:
        exe = os.path.basename(os.readlink(f"/proc/{pid}/exe"))
        cwd = os.readlink(f"/proc/{pid}/cwd")
        with open(f"/proc/{pid}/cgroup", encoding="utf-8", errors="replace") as f:
            cgroup = f.read()
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            argv = [a.decode("utf-8", "surrogateescape") for a in f.read().split(b"\0") if a]
        starttime = proc_starttime(pid)
    except (OSError, IndexError):
        conflicts.append(f"pid {pid} (unreadable)")
        continue
    # Membership in the service cgroup is race-free compared with comparing a
    # MainPID read before the scan: systemd may replace that PID while ss runs.
    if any(part == "baserate-web.service" for line in cgroup.splitlines() for part in line.rsplit(":", 1)[-1].split("/")):
        continue
    if not exe.startswith("python"):
        conflicts.append(f"pid {pid} (exe={exe})")
        continue
    script = None
    for a in argv[1:]:
        if a in ("-", "-c", "-m", "-W", "-X") or a.startswith(("-c", "-m", "-W", "-X")):
            script = None
            break
        if a.startswith("-"):
            continue
        script = os.path.realpath(a if os.path.isabs(a) else os.path.join(cwd, a))
        break
    if script == "/root/long-tail/baserate/web/server.py":
        legacy.append(pid)
        scan_entries.append({
            "pid": int(pid), "argv": argv, "cwd": cwd, "starttime": starttime,
        })
    else:
        conflicts.append(f"pid {pid} (script={script})")

# A rollback retry can leave a valid replacement in its long startup phase before
# it binds port 3000. Rollback records those replacements with their start times;
# include still-live matches as stop targets even though ss cannot see them yet.
restored_meta = "/etc/baserate/precutover/restored-legacy-processes.jsonl"
if os.path.exists(restored_meta):
    try:
        with open(restored_meta, encoding="utf-8") as f:
            restored_records = [json.loads(line) for line in f if line.strip()]
        for ent in restored_records:
            pid = int(ent.get("pid", 0))
            pid_text = str(pid)
            if pid_text in legacy:
                continue
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    argv = [a.decode("utf-8", "surrogateescape") for a in f.read().split(b"\0") if a]
                cwd = os.readlink(f"/proc/{pid}/cwd")
                starttime = proc_starttime(pid)
            except (OSError, IndexError):
                continue
            if (
                argv == (ent.get("argv") or [])
                and cwd == (ent.get("cwd") or "/")
                and starttime == str(ent.get("starttime", ""))
            ):
                legacy.append(pid_text)
                scan_entries.append({
                    "pid": pid, "argv": argv, "cwd": cwd, "starttime": starttime,
                })
    except (OSError, ValueError) as exc:
        conflicts.append(f"unreadable restored legacy metadata ({exc})")
if conflicts:
    sys.stderr.write("port 3000 conflict(s): " + ", ".join(conflicts) + "; aborting without stopping legacy server\n")
    sys.exit(1)
print(" ".join(legacy))
print(json.dumps({"processes": scan_entries}, separators=(",", ":")))
PY
) || exit 1
legacy_pids=$(printf '%s\n' "$legacy_scan" | sed -n '1p')
legacy_scan_json=$(printf '%s\n' "$legacy_scan" | sed -n '2p')
# (`legacy_pids` are stopped only after preflight, cert, dependency, TLS-flag,
#  and recovery-point preparation succeed below)

# 1. prepare the backend origin TLS cert (SAN 172.18.0.1 & 127.0.0.1) and
#    dependencies WITHOUT touching the live backend yet. The TLS-capable server
#    comes from companion PR #6; verify both flags before stopping any working
#    origin so a wrong merge order cannot extend the outage.
mkdir -p /etc/baserate/tls /data/coolify/proxy/dynamic || exit 1
if [ ! -s /etc/baserate/tls/origin.crt ] || [ ! -s /etc/baserate/tls/origin.key ]; then
  openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
    -keyout /etc/baserate/tls/origin.key \
    -out /etc/baserate/tls/origin.crt \
    -subj "/CN=baserate-origin" \
    -addext "subjectAltName=IP:172.18.0.1,IP:127.0.0.1,DNS:localhost" || exit 1
  chmod 600 /etc/baserate/tls/origin.key || exit 1
fi
if [ ! -d .venv ]; then
  python3 -m venv .venv || exit 1
fi
.venv/bin/pip install -r requirements.txt PyYAML==6.0.2 || exit 1
.venv/bin/python -c "import yaml" || exit 1
server_help=$(.venv/bin/python web/server.py --help 2>&1) || exit 1
if ! printf '%s\n' "$server_help" | grep -q -- '--tls-cert' || ! printf '%s\n' "$server_help" | grep -q -- '--tls-key'; then
  echo "web/server.py lacks --tls-cert/--tls-key; deploy companion PR #6 before this cutover" >&2
  exit 1
fi

# 2. snapshot the pre-cutover recovery point exactly once. Retries reuse this
#    first snapshot instead of overwriting it with the failed TLS unit/route.
#    For a hand-started server, capture argv, cwd, environment, uid/gid/groups so
#    rollback can restart that process under its original owner. The environment
#    may contain secrets, so the directory and JSON are root-only.
recovery_dir=/etc/baserate/precutover
# A snapshot without `cutover-started` belongs to an attempt that aborted during
# preflight, before firewall/unit/route mutation. Move it aside rather than letting
# that stale preflight snapshot become the recovery point for a later, changed host.
if [ -e "$recovery_dir" ] && [ ! -f "$recovery_dir/cutover-started" ]; then
  stale_dir="$recovery_dir.stale-$(date -u +%Y%m%dT%H%M%SZ)-$$"
  mv "$recovery_dir" "$stale_dir" || exit 1
  echo "moved unused preflight recovery snapshot to $stale_dir"
fi
if [ -e "$recovery_dir" ]; then
  echo "reusing existing pre-cutover recovery point at $recovery_dir"
  [ -f "$recovery_dir/legacy-processes.json" ] || { echo "incomplete recovery point; inspect/preserve it before continuing" >&2; exit 1; }
else
  # Build in a private staging directory and atomically publish only a complete
  # snapshot. If interrupted, inert precutover.new.* directories can be inspected
  # or removed manually; a visible precutover directory is never half-written.
  staging_dir=$(mktemp -d /etc/baserate/precutover.new.XXXXXX) || exit 1
  chmod 700 "$staging_dir" || exit 1
  if [ -f /etc/systemd/system/baserate-web.service ]; then
    cp -p /etc/systemd/system/baserate-web.service "$staging_dir/baserate-web.service" || exit 1
    unit_enabled_state=$(systemctl is-enabled baserate-web.service 2>/dev/null || true)
    printf '%s\n' "${unit_enabled_state:-disabled}" > "$staging_dir/unit-enabled-state" || exit 1
    unit_active_state=$(systemctl is-active baserate-web.service 2>/dev/null || true)
    printf '%s\n' "${unit_active_state:-inactive}" > "$staging_dir/unit-active-state" || exit 1
  else
    touch "$staging_dir/baserate-web.service.absent" || exit 1
  fi
  if [ -f /data/coolify/proxy/dynamic/baserate.yaml ]; then
    cp -p /data/coolify/proxy/dynamic/baserate.yaml "$staging_dir/baserate.yaml" || exit 1
  else
    touch "$staging_dir/baserate.yaml.absent" || exit 1
  fi
  if [ -f /data/coolify/proxy/dynamic/baserate-origin.crt ]; then
    cp -p /data/coolify/proxy/dynamic/baserate-origin.crt "$staging_dir/baserate-origin.crt" || exit 1
  else
    touch "$staging_dir/baserate-origin.crt.absent" || exit 1
  fi
  # Snapshot UFW's raw user rule files before the firewall rewrite below. Restoring
  # these files is more faithful than trying to reconstruct rules and ordering from
  # human-readable `ufw status` output. IMPORTANT: freeze unrelated UFW changes
  # from this point until either successful-cutover archival or rollback; rollback
  # restores these host-wide files exactly.
  if [ -f /etc/ufw/user.rules ]; then
    cp -p /etc/ufw/user.rules "$staging_dir/ufw-user.rules" || exit 1
  else
    touch "$staging_dir/ufw-user.rules.absent" || exit 1
  fi
  if [ -f /etc/ufw/user6.rules ]; then
    cp -p /etc/ufw/user6.rules "$staging_dir/ufw-user6.rules" || exit 1
  else
    touch "$staging_dir/ufw-user6.rules.absent" || exit 1
  fi
  # Record the proxy address current at snapshot time: the captured UFW rules
  # were correct for this address, so rollback compares it with the live proxy.
  proxy_ip_snap=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{println}}{{end}}' coolify-proxy 2>/dev/null | grep -E '^[0-9.]+$' || true)
  if [ "$(printf '%s\n' "$proxy_ip_snap" | grep -c .)" != "1" ]; then
    echo "cannot snapshot firewall state: expected exactly one coolify-proxy IPv4 address, got: $proxy_ip_snap" >&2
    echo "start or repair the coolify-proxy container before the cutover so the snapshot records the address its rules were correct for" >&2
    exit 1
  fi
  printf '%s\n' "$proxy_ip_snap" > "$staging_dir/proxy-ip" || exit 1
  # Record whether the public route was healthy before cutover. Rollback uses this
  # as a strict gate only when there was a working public baseline to restore.
  if curl -sf --max-time 10 https://baserate.sieralabs.com/api/health 2>/dev/null | grep -q '"ok"[[:space:]]*:[[:space:]]*true'; then
    pre_cutover_public=1
  else
    pre_cutover_public=0
  fi
  printf '%s\n' "$pre_cutover_public" > "$staging_dir/public-health-before" || exit 1
  python3 - "$staging_dir" $legacy_pids <<'PY' || exit 1
import json, os, sys
recovery_dir = sys.argv[1]
entries = []
for pid_text in sys.argv[2:]:
    if not pid_text.isdigit():
        sys.exit(f"invalid legacy pid: {pid_text}")
    pid = int(pid_text)
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            argv = [a.decode("utf-8", "surrogateescape") for a in f.read().split(b"\0") if a]
        with open(f"/proc/{pid}/environ", "rb") as f:
            env = [a.decode("utf-8", "surrogateescape") for a in f.read().split(b"\0") if a]
        cwd = os.readlink(f"/proc/{pid}/cwd")
        exe = os.readlink(f"/proc/{pid}/exe")
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="surrogateescape") as f:
            stat = f.read()
        starttime = stat[stat.rfind(")") + 2:].split()[19]
        status = {}
        with open(f"/proc/{pid}/status", encoding="utf-8") as f:
            for line in f:
                key, _, value = line.partition(":")
                if key in ("Uid", "Gid", "Groups"):
                    status[key] = value.split()
    except OSError as exc:
        sys.exit(f"could not snapshot legacy pid {pid}: {exc}")
    # Re-validate the exact server script while snapshotting: the pid could have
    # exited and been reused between the port scan and this capture.
    script = None
    for a in argv[1:]:
        if a in ("-", "-c", "-m", "-W", "-X") or a.startswith(("-c", "-m", "-W", "-X")):
            script = None
            break
        if a.startswith("-"):
            continue
        script = os.path.realpath(a if os.path.isabs(a) else os.path.join(cwd, a))
        break
    if script != "/root/long-tail/baserate/web/server.py":
        sys.exit(f"legacy pid {pid} no longer matches web/server.py; refusing to snapshot it")
    uid = int(status.get("Uid", ["0"])[0])
    gid = int(status.get("Gid", ["0"])[0])
    groups = [int(x) for x in status.get("Groups", []) if x.isdigit()]
    entries.append({
        "pid": pid, "argv": argv, "cwd": cwd, "env": env, "exe": exe,
        "starttime": starttime, "uid": uid, "gid": gid, "groups": groups,
    })
out = os.path.join(recovery_dir, "legacy-processes.json")
with open(out, "x", encoding="utf-8") as f:
    json.dump({"processes": entries}, f, indent=2)
    f.write("\n")
os.chmod(out, 0o600)
with open(os.path.join(recovery_dir, "legacy-count"), "x", encoding="utf-8") as f:
    f.write(str(len(entries)) + "\n")
PY
  mv -T "$staging_dir" "$recovery_dir" || exit 1
fi
snapshot_prepared=1

# 3. firewall before starting --trust-proxy: inspect the coolify-proxy IP and
#    gateway, insert the exact proxy-to-origin allow as rule 1 BEFORE removing
#    stale allowances, then remove stale port-3000 allow/limit rules below it.
#    This ordering preserves proxy access if replacement is interrupted and puts
#    the exemption ahead of any broad port-3000 DENY/REJECT rule. Note: re-run
#    this block if coolify-proxy is recreated without a static IPv4.
proxy_ip=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{println}}{{end}}' coolify-proxy 2>/dev/null | grep -E '^[0-9.]+$')
if [ "$(printf '%s\n' "$proxy_ip" | grep -c .)" != "1" ]; then
  echo "expected exactly one coolify-proxy IPv4 address, got: $proxy_ip" >&2
  exit 1
fi
origin_ip=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{if .IPAddress}}{{.Gateway}}{{println}}{{end}}{{end}}' coolify-proxy 2>/dev/null | grep -E '^[0-9.]+$')
if [ "$(printf '%s\n' "$origin_ip" | grep -c .)" != "1" ]; then
  echo "expected exactly one coolify-proxy gateway IPv4 address, got: $origin_ip" >&2
  exit 1
fi
# The Traefik route and origin certificate are pinned to the Docker bridge host
# address. Refuse a surprising network instead of opening the wrong destination.
[ "$origin_ip" = "172.18.0.1" ] || { echo "unexpected coolify-proxy gateway: $origin_ip" >&2; exit 1; }
origin_if=$(ip -o -4 addr show to "$origin_ip" 2>/dev/null | awk '{print $2}')
if [ "$(printf '%s\n' "$origin_if" | grep -c .)" != "1" ]; then
  echo "expected exactly one interface for origin $origin_ip, got: $origin_if" >&2
  exit 1
fi
# A broad port-3000 deny is expected and the inserted rule deliberately exempts
# only coolify-proxy from it. A deny/reject whose source is exactly coolify-proxy
# is different: treat it as an intentional operator policy and abort before the
# first firewall mutation instead of silently overriding that policy.
python3 - "$proxy_ip" "$origin_ip" "$origin_if" <<'PY' || exit 1
import ipaddress, os, re, subprocess, sys
proxy_ip = sys.argv[1]
origin = ipaddress.ip_address(sys.argv[2])
origin_if = sys.argv[3].lower()
out = subprocess.check_output(["ufw", "status", "numbered"], text=True, stderr=subprocess.STDOUT)
rule_re = re.compile(
    r"^\[\s*(?P<num>\d+)\]\s+"
    r"(?P<to>.*)\s+"
    r"(?P<action>ALLOW|LIMIT|DENY|REJECT)\s+"
    r"(?P<direction>IN|OUT|FWD)\s+"
    r"(?P<src>\S+(?:\s+\(v6\))?)\s*(?:#.*)?$"
)
port_token_re = re.compile(r"^(\d+(?::\d+)?(?:,\d+(?::\d+)?)*)(?:/(tcp|udp|any))?$", re.I)
app_cache = {}

def port_token(token):
    return port_token_re.match(token.strip().lower())

def covers_tcp_3000(spec):
    """Return none, exact, or broad/all for this rule's TCP port-3000 coverage."""
    m = port_token(spec)
    if not m:
        return "broad"
    proto = (m.group(2) or "any").lower()
    if proto == "udp":
        return "none"
    covers = False
    exact_only = True
    for item in m.group(1).split(","):
        if ":" in item:
            lo, hi = map(int, item.split(":", 1))
            if lo <= 3000 <= hi:
                covers = True
            if lo != 3000 or hi != 3000:
                exact_only = False
        else:
            port = int(item)
            if port == 3000:
                covers = True
            else:
                exact_only = False
    if not covers:
        return "none"
    return "exact" if exact_only else "broad"

def strip_annotations(text):
    # Drop the "(v6)" marker first (it can nest inside a profile annotation in
    # verbose output), then any remaining parenthesized annotation.
    t = re.sub(r"\s*\(v6\)", "", text)
    return re.sub(r"\s*\([^()]*\)", "", t).strip()

def is_iface(name):
    try:
        return name in os.listdir("/sys/class/net")
    except OSError:
        return False

def split_iface(parts, raw_parts):
    # Interface qualifiers are always the final "on <iface>" token pair. A
    # standalone "on" elsewhere, or a trailing pair whose final token is not a
    # real interface, belongs to an application profile name instead.
    if len(parts) >= 2 and parts[-2] == "on" and is_iface(raw_parts[-1]):
        return parts[:-2], raw_parts[:-2], parts[-1]
    return parts, raw_parts, None

def is_ip_token(tok):
    if tok in ("any", "anywhere"):
        return True
    try:
        ipaddress.ip_network(tok, strict=False)
        return True
    except ValueError:
        return False

def profile_covers_tcp_3000(name):
    """Resolve a UFW application profile; unresolved profiles stay conservative."""
    key = name.lower()
    if key in app_cache:
        return app_cache[key]
    try:
        info = subprocess.check_output(["ufw", "app", "info", name], text=True, stderr=subprocess.DEVNULL)
    except Exception:
        app_cache[key] = "broad"
        return "broad"
    m = re.search(r"^Ports?:[ \t]*(.*(?:\n[ \t]+\S.*)*)", info, re.M | re.I)
    if not m:
        app_cache[key] = "broad"
        return "broad"
    covers = False
    exact_only = True
    invalid = False
    for pspec in re.split(r"[\s|]+", m.group(1).strip()):
        if not pspec:
            continue
        base, _, proto = pspec.partition("/")
        proto = (proto or "any").lower()
        if proto == "udp":
            continue
        if proto not in ("tcp", "any"):
            invalid = True
            continue
        for item in base.split(","):
            if ":" in item and re.fullmatch(r"\d+:\d+", item):
                lo, hi = map(int, item.split(":", 1))
                if lo <= 3000 <= hi:
                    covers = True
                if lo != 3000 or hi != 3000:
                    exact_only = False
            elif re.fullmatch(r"\d+", item):
                if int(item) == 3000:
                    covers = True
                else:
                    exact_only = False
            elif item:
                invalid = True
    if invalid or (not covers and not re.search(r"\d", m.group(1))):
        result = "broad"
    elif not covers:
        result = "none"
    else:
        result = "exact" if exact_only else "broad"
    app_cache[key] = result
    return result

def destination_relevant(core):
    if not core:
        return True
    first = core[0]
    if first in ("any", "anywhere") or port_token(first):
        return True
    try:
        net = ipaddress.ip_network(first, strict=False)
        return net.version == origin.version and origin in net
    except ValueError:
        # Hostnames and profile names cannot be resolved to an address here;
        # treat them as possibly relevant rather than overriding a real deny.
        return True

specific = []
for line in out.splitlines():
    # Operator comments are free text and could otherwise be parsed as rule
    # syntax, so strip them before matching; the rule itself ends before "#".
    m = rule_re.match(line.split("#", 1)[0].rstrip())
    if not m or m.group("direction") != "IN" or m.group("action") not in ("DENY", "REJECT"):
        continue
    if "(v6)" in m.group("to") or "(v6)" in m.group("src"):
        continue
    src = re.sub(r"\s*\(v6\)", "", m.group("src")).strip().split()
    src_token = src[0] if src else ""
    src0 = src_token.removesuffix("/32")
    dest_raw = strip_annotations(m.group("to"))
    dest = dest_raw.lower()
    parts = dest.split()
    raw_parts = dest_raw.split()
    core, raw_core, iface = split_iface(parts, raw_parts)
    if iface is not None and iface != origin_if:
        continue
    if not destination_relevant(core):
        continue
    port_specs = [tok for tok in core if port_token(tok)]
    named = [tok for tok in core if not port_token(tok) and not is_ip_token(tok)]
    if named:
        coverage = profile_covers_tcp_3000(" ".join(raw_core))
    elif not port_specs:
        coverage = "broad"
    else:
        coverage = "none"
        for tok in port_specs:
            cov = covers_tcp_3000(tok)
            if cov == "broad":
                coverage = "broad"
                break
            if cov == "exact":
                coverage = "exact"
    # Exact-source denies always win. For wider sources, only coverage broader
    # than a port-3000-specific rule is a quarantine; exact port-3000 denies are
    # the documented exception deliberately bypassed for coolify-proxy alone.
    exact_source = src0 == proxy_ip
    contains_proxy = exact_source or src_token.lower() in ("any", "anywhere")
    if not contains_proxy and src_token:
        try:
            src_net = ipaddress.ip_network(src_token, strict=False)
            contains_proxy = src_net.version == origin.version and ipaddress.ip_address(proxy_ip) in src_net
        except ValueError:
            contains_proxy = False
    if (exact_source and coverage != "none") or (contains_proxy and coverage == "broad"):
        specific.append(m.group("num"))
if specific:
    sys.exit(
        "proxy-covering UFW deny/reject rule(s) covering TCP port 3000 exist at number(s) "
        + ", ".join(specific)
        + "; remove or intentionally adjust that policy before rerunning the cutover"
    )
PY
# Use the narrow destination-specific rule so it is not suppressed as a duplicate
# of an older wider `to any` proxy allowance that must be replaced. That older
# lower-priority copy is removed only after this replacement is already rule 1.
# If UFW skips insertion because this exact narrow rule already exists lower down,
# the validator aborts before deleting anything rather than risking a firewall gap;
# rerun retries after a partially completed cutover still pass when the first copy
# is already rule 1. Mark the snapshot as live immediately before the first firewall
# mutation; older snapshots without this marker are safe to refresh on retry.
# Set this explicitly so step 3 is also safe when re-run by itself after proxy
# recreation. After a successful cutover the snapshot may already be archived;
# in that standalone maintenance case no new rollback point is created.
recovery_dir=/etc/baserate/precutover
if [ -d "$recovery_dir" ]; then
  if [ "${snapshot_prepared:-0}" = "1" ] || [ -f "$recovery_dir/cutover-started" ]; then
    touch "$recovery_dir/cutover-started" || exit 1
  else
    echo "refusing firewall refresh: $recovery_dir is a markerless preflight snapshot that may be stale; rerun the full cutover from step 1 (it archives and rebuilds the recovery point) or remove that directory before mutating the firewall without a usable rollback point" >&2
    exit 1
  fi
  # Keep the first recorded proxy address across retries so rollback compares
  # the live proxy against the address the snapshotted rules were written for.
  [ -f "$recovery_dir/proxy-ip" ] || printf '%s\n' "$proxy_ip" > "$recovery_dir/proxy-ip" || exit 1
fi
ufw insert 1 allow in from "$proxy_ip" to "$origin_ip" port 3000 proto tcp || exit 1
python3 - "$proxy_ip" "$origin_ip" <<'PY' || exit 1
import ipaddress, os, re, subprocess, sys
proxy_ip = sys.argv[1]
origin_ip = sys.argv[2]
out = subprocess.check_output(["ufw", "status", "numbered"], text=True, stderr=subprocess.STDOUT)
rule_re = re.compile(
    r"^\[\s*(?P<num>\d+)\]\s+"
    r"(?P<to>.*)\s+"
    r"(?P<action>ALLOW|LIMIT|DENY|REJECT)\s+"
    r"(?P<direction>IN|OUT|FWD)\s+"
    r"(?P<src>\S+(?:\s+\(v6\))?)\s*(?:#.*)?$"
)
port_token_re = re.compile(r"^(\d+(?::\d+)?(?:,\d+(?::\d+)?)*)(?:/(tcp|udp|any))?$", re.I)

def port_token(token):
    return port_token_re.match(token.strip().lower())

def numeric_exact_3000(specs):
    """True only when every port in the rule is exactly 3000 and TCP is covered."""
    if not specs:
        return False
    tcp = False
    for spec in specs:
        m = port_token(spec)
        if not m:
            return False
        proto = (m.group(2) or "any").lower()
        for item in m.group(1).split(","):
            if ":" in item:
                lo, hi = map(int, item.split(":", 1))
                if lo != 3000 or hi != 3000:
                    return False
            elif int(item) != 3000:
                return False
            if proto in ("tcp", "any"):
                tcp = True
    return tcp

def strip_annotations(text):
    # Drop the "(v6)" marker first (it can nest inside a profile annotation in
    # verbose output), then any remaining parenthesized annotation.
    t = re.sub(r"\s*\(v6\)", "", text)
    return re.sub(r"\s*\([^()]*\)", "", t).strip()

def is_iface(name):
    try:
        return name in os.listdir("/sys/class/net")
    except OSError:
        return False

def split_iface(parts, raw_parts):
    # Interface qualifiers are always the final "on <iface>" token pair. A
    # standalone "on" elsewhere, or a trailing pair whose final token is not a
    # real interface, belongs to an application profile name instead.
    if len(parts) >= 2 and parts[-2] == "on" and is_iface(raw_parts[-1]):
        return parts[:-2], raw_parts[:-2], parts[-1]
    return parts, raw_parts, None

def is_ip_token(tok):
    if tok in ("any", "anywhere"):
        return True
    try:
        ipaddress.ip_network(tok, strict=False)
        return True
    except ValueError:
        return False

app_cache = {}

def profile_exact_3000(name):
    """Resolve a UFW application profile; True only if it covers nothing but TCP 3000."""
    key = name.lower()
    if key in app_cache:
        return app_cache[key]
    try:
        info = subprocess.check_output(["ufw", "app", "info", name], text=True, stderr=subprocess.DEVNULL)
    except Exception:
        app_cache[key] = False
        return False
    m = re.search(r"^Ports?:[ \t]*(.*(?:\n[ \t]+\S.*)*)", info, re.M | re.I)
    exact = bool(m)
    tcp = False
    if m:
        for group in re.split(r"[\s|]+", m.group(1).strip()):
            if not group:
                continue
            base, _, proto = group.partition("/")
            proto = (proto or "any").lower()
            for item in base.split(","):
                if ":" in item and re.fullmatch(r"\d+:\d+", item):
                    lo, hi = map(int, item.split(":", 1))
                    only3000 = lo == 3000 and hi == 3000
                elif re.fullmatch(r"\d+", item):
                    only3000 = int(item) == 3000
                else:
                    only3000 = False
                if not only3000:
                    exact = False
                elif proto in ("tcp", "any"):
                    tcp = True
    result = exact and tcp
    app_cache[key] = result
    return result

rules = []
for line in out.splitlines():
    # Operator comments are free text and could otherwise be parsed as rule
    # syntax, so strip them before matching; the rule itself ends before "#".
    m = rule_re.match(line.split("#", 1)[0].rstrip())
    if not m:
        continue
    dest_raw = strip_annotations(m.group("to"))
    dest = dest_raw.lower()
    src = re.sub(r"\s*\(v6\)", "", m.group("src")).strip()
    src0 = src.split()[0] if src.split() else ""
    if src0.endswith("/32"):
        src0 = src0[:-3]
    parts = dest.split()
    raw_parts = dest_raw.split()
    core, raw_core, _iface = split_iface(parts, raw_parts)
    dest_ip = core[0].removesuffix("/32") if len(core) > 1 else ""
    port_specs = [tok for tok in core if port_token(tok)]
    named = [tok for tok in core if not port_token(tok) and not is_ip_token(tok)]
    if named:
        # Application profile names may start with digits or contain the word
        # "on" (for example "3000 On Admin"); resolve them instead of treating
        # name tokens as port numbers.
        exact3000only = profile_exact_3000(" ".join(raw_core))
    else:
        exact3000only = numeric_exact_3000(port_specs)
    rules.append({
        "num": int(m.group("num")),
        "dest": dest,
        "dest_ip": dest_ip,
        "action": m.group("action"),
        "direction": m.group("direction"),
        "src": src0,
        "direct3000": any(tok in ("3000", "3000/tcp") for tok in port_specs),
        "exact3000only": exact3000only,
    })
desired = any(
    r["num"] == 1 and r["action"] == "ALLOW" and r["direction"] == "IN"
    and r["direct3000"] and r["src"] == proxy_ip and r["dest_ip"] == origin_ip
    for r in rules
)
if not desired:
    sys.exit("exact coolify-proxy-to-origin allow is not UFW rule 1; leaving stale port-3000 rules untouched")
# Remove only rules devoted exclusively to port 3000. Rules mixing 3000 with
# other ports, and unresolvable application profiles, are left untouched so
# services such as SSH keep their existing access; if one of them still
# exposes TCP 3000 to a non-proxy source, the verification below halts the
# cutover so the operator can split or narrow that rule manually.
stale = [
    r["num"] for r in rules
    if r["num"] != 1 and r["action"] in ("ALLOW", "LIMIT")
    and r["direction"] == "IN" and r["exact3000only"]
]
for num in sorted(stale, reverse=True):
    subprocess.run(["ufw", "--force", "delete", str(num)], check=True)
PY
UFW_OUT=$(ufw status verbose) || exit 1
export UFW_OUT
python3 - "$proxy_ip" <<'PY' || exit 1
import ipaddress, os, re, subprocess, sys
proxy_ip = sys.argv[1]
txt = os.environ.get("UFW_OUT", "")
if "Status: active" not in txt or not re.search(r"Default:\s*(deny|reject)\s*\(incoming\)", txt):
    sys.exit("UFW inactive or incoming default is not deny/reject")
allowed_nets = [ipaddress.ip_network(proxy_ip), ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128")]
app_cache = {}

def profile_covers_3000(name):
    if name in app_cache:
        return app_cache[name]
    try:
        info = subprocess.check_output(["ufw", "app", "info", name], text=True, stderr=subprocess.DEVNULL)
    except Exception:
        app_cache[name] = True
        return True
    m = re.search(r"^Ports?:[ \t]*(.*(?:\n[ \t]+\S.*)*)", info, re.M | re.I)
    if not m:
        app_cache[name] = True
        return True
    hit = False
    for pspec in re.split(r"[\s|]+", m.group(1).strip()):
        if not pspec:
            continue
        base, _, proto = pspec.partition("/")
        if proto.lower() == "udp":
            continue
        for item in base.split(","):
            if ":" in item and re.fullmatch(r"\d+:\d+", item):
                lo, hi = map(int, item.split(":", 1))
                if lo <= 3000 <= hi:
                    hit = True
            elif re.fullmatch(r"\d+", item) and int(item) == 3000:
                hit = True
    app_cache[name] = hit
    return hit

portish_re = re.compile(r"^\d+(?::\d+)?(?:,\d+(?::\d+)?)*(?:/(?:tcp|udp|any))?$")

def strip_annotations(text):
    # Verbose output renders profile rules as "22/tcp (OpenSSH)" and nests the
    # IPv6 marker inside that annotation: "22/tcp (OpenSSH (v6))". Drop the v6
    # marker first, then any remaining parenthesized annotation; the numeric
    # rendering left behind is the rule's authoritative port specification.
    t = re.sub(r"\s*\(v6\)", "", text)
    return re.sub(r"\s*\([^()]*\)", "", t).strip()

def is_iface(name):
    try:
        return name in os.listdir("/sys/class/net")
    except OSError:
        return False

def split_iface(parts, raw_parts):
    # Interface qualifiers are always the final "on <iface>" token pair. A
    # standalone "on" elsewhere, or a trailing pair whose final token is not a
    # real interface, belongs to an application profile name instead.
    if len(parts) >= 2 and parts[-2] == "on" and is_iface(raw_parts[-1]):
        return parts[:-2], raw_parts[:-2], parts[-1]
    return parts, raw_parts, None

def is_ip_token(tok):
    if tok in ("any", "anywhere"):
        return True
    try:
        ipaddress.ip_network(tok, strict=False)
        return True
    except ValueError:
        return False

for line in txt.splitlines():
    # UFW appends operator comments after the rule as "# ..." and annotates
    # profile rules as "ports (Profile Name)"; strip both before parsing so
    # neither comment nor profile-name text can masquerade as an action or
    # direction. The From column keeps no meaningful parentheses either.
    line = strip_annotations(line.split("#", 1)[0]).rstrip()
    act = re.search(r"\b(ALLOW|LIMIT)\b", line)
    if not act:
        continue
    if re.search(r"\b(ALLOW|LIMIT)\s+(OUT|FWD)\b", line):
        continue
    to_part = line[:act.start()]
    rest = line[act.end():]
    from_part = rest.lstrip().removeprefix("IN").strip().split("#", 1)[0].strip()
    dest = strip_annotations(to_part)
    dest_lc = dest.lower()
    parts = dest_lc.split()
    raw_parts = dest.split()
    core, raw_core, _iface = split_iface(parts, raw_parts)
    named = [t for t in core if not portish_re.match(t) and not is_ip_token(t)]
    if named:
        # Application profile names may start with digits or contain the word
        # "on"; resolve them instead of scanning name tokens as port numbers.
        covers_3000 = profile_covers_3000(" ".join(raw_core))
    else:
        core_text = " ".join(core)
        if "udp" in core_text and "tcp" not in core_text:
            continue
        toks = [t.split("/", 1)[0] for t in core_text.replace(",", " ").split()]
        has_port = any(re.fullmatch(r"\d+(:\d+)?", b) for b in toks)
        covers_3000 = False
        for b in toks:
            if b in ("anywhere", "any"):
                covers_3000 = True
            elif ":" in b and re.fullmatch(r"\d+:\d+", b):
                lo, hi = map(int, b.split(":", 1))
                if lo <= 3000 <= hi:
                    covers_3000 = True
            elif re.fullmatch(r"\d+", b) and int(b) == 3000:
                covers_3000 = True
        if not has_port and not covers_3000:
            if re.fullmatch(r"\d+\.\d+\.\d+\.\d+(/\d+)?", core_text):
                covers_3000 = True
            elif core_text:
                covers_3000 = profile_covers_3000(" ".join(raw_core))
    if not covers_3000:
        continue
    src = re.sub(r"\s*\(v6\)", "", from_part).strip().split()[0]
    try:
        src_net = ipaddress.ip_network(src, strict=False)
        ok = any(src_net.version == a.version and src_net.subnet_of(a) for a in allowed_nets)
    except ValueError:
        ok = False
    if not ok:
        sys.exit(f"UFW exposes port 3000 to non-proxy source: {line}")
PY

# 4. only now install the TLS unit and retire the legacy listener.
#    CUTOVER NOTE (existing HTTP->3000 installs): switching the origin to TLS-only
#    before Step 6 installs baserate-origin.crt and updates baserate.yaml creates a
#    planned ~30-60s public outage window while the origin-only readiness check runs.
cp deploy/baserate-web.service /etc/systemd/system/baserate-web.service || exit 1
systemctl daemon-reload || exit 1
systemctl enable baserate-web.service || exit 1
# Bind each pending signal to the same listener instance discovered in step 0.
# This covers rollback-started replacements on install retries, and a reused
# numeric PID with a different start time, argv, or cwd is never signalled.
if [ -n "$legacy_pids" ]; then
  legacy_pids=$(LEGACY_SCAN_JSON="$legacy_scan_json" python3 - <<'PY' || exit 1
import json, os, sys
scan = json.loads(os.environ.get("LEGACY_SCAN_JSON", "{}"))
entries = scan.get("processes", []) if isinstance(scan, dict) else []
validated = []
for ent in entries:
    pid = int(ent.get("pid", 0))
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            argv = [a.decode("utf-8", "surrogateescape") for a in f.read().split(b"\0") if a]
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="surrogateescape") as f:
            stat = f.read()
        starttime = stat[stat.rfind(")") + 2:].split()[19]
        cwd = os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        # The scanned process is already gone, so there is nothing to signal.
        print(f"legacy pid {pid} exited before cutover; no signal needed", file=sys.stderr)
        continue
    if (
        argv != (ent.get("argv") or [])
        or cwd != (ent.get("cwd") or "/")
        or starttime != str(ent.get("starttime", ""))
    ):
        sys.exit(f"legacy pid {pid} identity changed before cutover; refusing to signal a reused PID")
    validated.append(str(pid))
print(" ".join(validated))
PY
  ) || exit 1
fi
for pid in $legacy_pids; do
  kill "$pid" || exit 1
done
if [ -n "$legacy_pids" ]; then
  legacy_listeners_stopped=0
  deadline=$((SECONDS + 15))
  while [ "$SECONDS" -lt "$deadline" ]; do
    listen_pids=$(ss -tlnpH 'sport = :3000' | sed -n 's/.*pid=\([0-9]\+\).*/\1/p' | sort -u)
    still_listening=0
    for pid in $legacy_pids; do
      if printf '%s\n' "$listen_pids" | grep -qx "$pid"; then
        still_listening=1
        break
      fi
    done
    if [ "$still_listening" = "0" ]; then
      legacy_listeners_stopped=1
      break
    fi
    sleep 1
  done
  if [ "$legacy_listeners_stopped" != "1" ]; then
    echo "legacy process still owns port 3000 after SIGTERM; investigate before cutover" >&2
    exit 1
  fi
fi
systemctl restart baserate-web.service || exit 1

# 5. wait for the managed process itself (MainPID matching port 3000 listener
#    and HTTPS bridge health passing); abort on elapsed-time deadline (60s)
ready=0
deadline=$((SECONDS + 60))
while [ "$SECONDS" -lt "$deadline" ]; do
  rem=$((deadline - SECONDS))
  req_to=$((rem < 5 ? rem : 5))
  [ "$req_to" -lt 1 ] && req_to=1
  main_pid=$(systemctl show -p MainPID --value baserate-web.service)
  listen_pids=$(ss -tlnpH 'sport = :3000' | sed -n 's/.*pid=\([0-9]\+\).*/\1/p' | sort -u)
  if [ -n "$main_pid" ] && [ "$main_pid" != "0" ] && [ "$listen_pids" = "$main_pid" ] \
     && curl -sf --max-time "$req_to" --cacert /etc/baserate/tls/origin.crt https://172.18.0.1:3000/api/health >/dev/null; then
    ready=1
    break
  fi
  sleep 3
done
if [ "$ready" != "1" ]; then
  echo "managed listener not ready on port 3000 (MainPID=$main_pid, listeners=$listen_pids); use the rollback block below" >&2
  exit 1
fi

# 6. Traefik dynamic route + origin CA cert (installed last after firewall & TLS
#    readiness). Verify the real public Coolify proxy path before archiving the
#    recovery point or ending the cutover; if this fails, use the rollback block below.
cp /etc/baserate/tls/origin.crt /data/coolify/proxy/dynamic/baserate-origin.crt || exit 1
cp deploy/baserate.yaml /data/coolify/proxy/dynamic/baserate.yaml || exit 1
.venv/bin/python -c "import yaml; yaml.safe_load(open('/data/coolify/proxy/dynamic/baserate.yaml'))" || exit 1
public_ready=0
deadline=$((SECONDS + 90))
while [ "$SECONDS" -lt "$deadline" ]; do
  rem=$((deadline - SECONDS))
  req_to=$((rem < 5 ? rem : 5))
  [ "$req_to" -lt 1 ] && req_to=1
  if curl -sf --max-time "$req_to" https://baserate.sieralabs.com/api/health 2>/dev/null | grep -q '"ok"[[:space:]]*:[[:space:]]*true'; then
    public_ready=1
    break
  fi
  sleep 3
done
if [ "$public_ready" != "1" ]; then
  echo "public Coolify path did not become ready; use the rollback block below before retrying" >&2
  exit 1
fi
archive_root=/etc/baserate/recovery-archive
mkdir -p "$archive_root" || exit 1
chmod 700 "$archive_root" || exit 1
archive_dir="$archive_root/$(date -u +%Y%m%dT%H%M%SZ)-$$"
mv "$recovery_dir" "$archive_dir" || exit 1
printf 'cutover complete; pre-cutover recovery archived at %s\n' "$archive_dir"
```

DNS is the existing `*.sieralabs.com` wildcard — no DNS change is needed.

## Roll back a failed cutover

Use this only while `/etc/baserate/precutover` still exists (that is, before the
public verification above has archived a successful cutover). The rollback restores
the first pre-cutover unit/route snapshot, removes files that did not exist before
the attempt, and restarts a captured hand-started server with its original argv,
working directory, environment, uid/gid, and supplementary groups. It also
restores the raw pre-cutover UFW user rule files and reloads UFW, so neither the
new exact proxy rule nor any stale-rule deletion remains active after rollback.
Because that firewall restore is host-wide, do not make unrelated UFW changes
while this snapshot is pending; if such changes may have occurred, reconcile them
manually instead of running this whole-file rollback. Keep the coolify-proxy
container stable while a cutover is pending too; if it is nevertheless recreated
with a new address, the rollback below reconciles access for the replacement
address after restoring the ruleset. A successful rollback ends
by archiving the snapshot so a later attempt must capture the then-current host
state instead of reusing stale firewall or unit metadata.

```bash
cd /root/long-tail/baserate || exit 1
recovery_dir=/etc/baserate/precutover
[ -d "$recovery_dir" ] || { echo "no preserved pre-cutover recovery point at $recovery_dir" >&2; exit 1; }
[ -f "$recovery_dir/legacy-processes.json" ] || { echo "incomplete recovery point; refusing to guess" >&2; exit 1; }
[ -f "$recovery_dir/cutover-started" ] || { echo "snapshot exists but cutover never started; no rollback is needed" >&2; exit 1; }
legacy_count=$(cat "$recovery_dir/legacy-count" 2>/dev/null || printf '0')
case $legacy_count in ''|*[!0-9]*) legacy_count=0;; esac

# Stop the attempted TLS unit first so systemd cannot rebind port 3000 while the
# original backend is being restored.
systemctl stop baserate-web.service 2>/dev/null || true
systemctl disable baserate-web.service 2>/dev/null || true

unit_restored=0
if [ -f "$recovery_dir/baserate-web.service" ]; then
  cp -p "$recovery_dir/baserate-web.service" /etc/systemd/system/baserate-web.service || exit 1
  unit_restored=1
else
  rm -f /etc/systemd/system/baserate-web.service || exit 1
fi
systemctl daemon-reload || exit 1
if [ "$unit_restored" = "1" ]; then
  unit_enabled_state=$(cat "$recovery_dir/unit-enabled-state" 2>/dev/null || printf 'disabled')
  case $unit_enabled_state in
    enabled)
      systemctl enable baserate-web.service || exit 1
      ;;
    enabled-runtime)
      systemctl enable --runtime baserate-web.service || exit 1
      ;;
  esac
fi

unit_was_active=0
if [ "$unit_restored" = "1" ]; then
  unit_active_state=$(cat "$recovery_dir/unit-active-state" 2>/dev/null || printf 'inactive')
  case $unit_active_state in active|activating) unit_was_active=1;; esac
fi

# A captured hand-started listener was the serving backend, so it takes precedence
# even if a stale unit file also existed. Otherwise restart the backed-up unit only
# when that unit was active before cutover; an installed-but-stopped unit stays stopped.
if [ "$legacy_count" -gt 0 ]; then
  systemctl stop baserate-web.service 2>/dev/null || true
  python3 - "$recovery_dir/legacy-processes.json" <<'PY' || exit 1
import json, os, re, subprocess, sys
path = sys.argv[1]
recovery_dir = os.path.dirname(path)
with open(path, encoding="utf-8") as f:
    data = json.load(f)
entries = data.get("processes", []) if isinstance(data, dict) else data
pid_path = os.path.join(recovery_dir, "restored-legacy-pids")
restored_meta_path = os.path.join(recovery_dir, "restored-legacy-processes.jsonl")

def proc_starttime(pid):
    with open(f"/proc/{pid}/stat", encoding="utf-8", errors="surrogateescape") as f:
        stat = f.read()
    return stat[stat.rfind(")") + 2:].split()[19]

def append_jsonl_atomic(path, record):
    line = json.dumps(record, separators=(",", ":")) + "\n"
    try:
        with open(path, encoding="utf-8") as f:
            existing = f.read()
    except FileNotFoundError:
        existing = ""
    tmp_path = f"{path}.tmp-{os.getpid()}"
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(existing + line)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise

def listener_pids():
    out = subprocess.check_output(["ss", "-tlnpH", "sport = :3000"], text=True)
    return sorted(set(re.findall(r"pid=(\d+)", out)), key=int)

def proc_argv(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return [a.decode("utf-8", "surrogateescape") for a in f.read().split(b"\0") if a]
    except OSError:
        return None

def proc_cwd(pid):
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return None

def matches_captured(pid, argv):
    cwd = proc_cwd(pid)
    return any(
        argv == (ent.get("argv") or [])
        and cwd == (ent.get("cwd") or "/")
        for ent in entries
    )

listeners = listener_pids()
matching, unexpected = [], []
for pid in listeners:
    argv = proc_argv(pid)
    if argv is not None and matches_captured(pid, argv):
        matching.append(pid)
    else:
        unexpected.append(pid)
if unexpected:
    sys.exit(
        "unexpected port-3000 listener(s) during legacy rollback: "
        + ", ".join(unexpected)
        + "; stop the conflicting process/unit before retrying"
    )
if matching:
    # This also covers a cutover that failed before the original hand-started
    # server was killed: it is already the desired rollback backend.
    if len(entries) > 1 and len(matching) != len(entries):
        sys.exit("partial legacy listener set on port 3000; refusing to guess which copy to start")
    with open(pid_path, "w", encoding="utf-8") as f:
        f.write("\n".join(matching) + "\n")
    print("legacy listener(s) already running; not starting duplicates: " + " ".join(matching))
    sys.exit(0)

# A prior rollback attempt may have launched a detached child that has not bound
# yet. Treat a still-live recorded child as recovery in progress rather than
# truncating its record and launching a duplicate.
prior_live = []
try:
    with open(pid_path, encoding="utf-8") as f:
        prior_tokens = f.read().split()
except OSError:
    prior_tokens = []
for pid in prior_tokens:
    if not pid.isdigit():
        continue
    argv = proc_argv(pid)
    if argv is not None and matches_captured(pid, argv):
        prior_live.append(pid)
if prior_live:
    if len(entries) > 1:
        sys.exit("prior restored legacy child process(es) still exist; inspect their logs before retrying")
    with open(pid_path, "w", encoding="utf-8") as f:
        f.write("\n".join(prior_live) + "\n")
    print("prior restored legacy process still starting; not starting duplicates: " + " ".join(prior_live))
    sys.exit(0)

# No matching legacy listener or prior live replacement exists. Start replacements
# and record each PID immediately so a later failure never leaves an untracked child.
with open(pid_path, "w", encoding="utf-8"):
    pass
with open(restored_meta_path, "w", encoding="utf-8"):
    pass
started = []
for ent in entries:
    argv = ent.get("argv") or []
    if not argv:
        sys.exit("captured legacy process has an empty argv")
    cwd = ent.get("cwd") or "/"
    env = {}
    for item in ent.get("env", []):
        key, sep, value = item.partition("=")
        if sep:
            env[key] = value
    uid = int(ent.get("uid", 0))
    gid = int(ent.get("gid", 0))
    groups = [int(x) for x in ent.get("groups", [])]

    def demote(uid=uid, gid=gid, groups=groups):
        os.setgroups(groups)
        os.setgid(gid)
        os.setuid(uid)

    log_path = os.path.join(recovery_dir, f"legacy-restore-{ent.get('pid', 'unknown')}.log")
    try:
        with open(log_path, "ab") as log:
            proc = subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                preexec_fn=demote,
                close_fds=True,
            )
        try:
            starttime = proc_starttime(proc.pid)
        except (OSError, IndexError):
            starttime = ""
        restored_record = {
            "pid": proc.pid, "argv": argv, "cwd": cwd, "starttime": starttime,
        }
        try:
            with open(pid_path, "a", encoding="utf-8") as f:
                f.write(str(proc.pid) + "\n")
            append_jsonl_atomic(restored_meta_path, restored_record)
        except OSError as exc:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            sys.exit(f"could not record legacy PID {proc.pid}: {exc}")
    except Exception as exc:
        sys.exit(f"could not restart legacy argv {argv!r}: {exc}")
    started.append(str(proc.pid))
if started:
    print("started legacy process(es): " + " ".join(started))

PY
elif [ "$unit_restored" = "1" ] && [ "$unit_was_active" = "1" ]; then
  systemctl restart baserate-web.service || exit 1
fi

# Restore the exact pre-cutover UFW user rules (including their original ordering)
# before evaluating proxy reachability. The cutover inserts the replacement proxy
# rule before deleting stale rules so access is preserved during the attempt; this
# rollback then returns the persisted firewall state to exactly what was snapshotted.
if [ -f "$recovery_dir/ufw-user.rules" ]; then
  cp -p "$recovery_dir/ufw-user.rules" /etc/ufw/user.rules || exit 1
else
  rm -f /etc/ufw/user.rules || exit 1
fi
if [ -f "$recovery_dir/ufw-user6.rules" ]; then
  cp -p "$recovery_dir/ufw-user6.rules" /etc/ufw/user6.rules || exit 1
else
  rm -f /etc/ufw/user6.rules || exit 1
fi
ufw reload || exit 1

# If coolify-proxy was recreated with a new address while the cutover was
# pending, the restored rules still target only the snapshot-time address and
# the public-health gate below would fail again on every retry. Reconcile access
# for the current proxy address now, before evaluating reachability; when the
# address is unchanged the restored ruleset already covers it exactly as before.
# A deliberate pre-existing deny covering the replacement address is never
# overridden silently: the insertion is skipped and the health gate stops the
# rollback. To drop such a policy deliberately, edit the saved ufw-user.rules
# and ufw-user6.rules copies inside the recovery directory to remove it and
# re-run this rollback; the restore then uses your corrected policy instead of
# restoring the quarantine again on every retry.
if [ -f "$recovery_dir/proxy-ip" ]; then
  old_proxy_ip=$(cat "$recovery_dir/proxy-ip" 2>/dev/null || true)
  proxy_now=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{println}}{{end}}' coolify-proxy 2>/dev/null | grep -E '^[0-9.]+$' || true)
  origin_now=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{if .IPAddress}}{{.Gateway}}{{println}}{{end}}{{end}}' coolify-proxy 2>/dev/null | grep -E '^[0-9.]+$' || true)
  if [ "$(printf '%s\n' "$proxy_now" | grep -c .)" = "1" ] \
     && [ "$(printf '%s\n' "$origin_now" | grep -c .)" = "1" ] \
     && [ "$origin_now" = "172.18.0.1" ] \
     && [ -n "$old_proxy_ip" ] && [ "$proxy_now" != "$old_proxy_ip" ]; then
    echo "coolify-proxy address changed $old_proxy_ip -> $proxy_now during the cutover; reconciling access"
    origin_if_now=$(ip -o -4 addr show to "$origin_now" 2>/dev/null | awk '{print $2}')
    if [ "$(printf '%s\n' "$origin_if_now" | grep -c .)" != "1" ]; then
      echo "cannot reconcile: expected exactly one interface for origin $origin_now, got: $origin_if_now" >&2
    elif python3 - "$proxy_now" "$origin_now" "$origin_if_now" <<'PY'
import ipaddress, os, re, subprocess, sys
proxy_ip = sys.argv[1]
origin = ipaddress.ip_address(sys.argv[2])
origin_if = sys.argv[3].lower()
try:
    out = subprocess.check_output(["ufw", "status", "numbered"], text=True, stderr=subprocess.STDOUT)
except Exception as exc:
    print(f"could not inspect ufw status: {exc}", file=sys.stderr)
    sys.exit(2)
rule_re = re.compile(
    r"^\[\s*(?P<num>\d+)\]\s+"
    r"(?P<to>.*)\s+"
    r"(?P<action>ALLOW|LIMIT|DENY|REJECT)\s+"
    r"(?P<direction>IN|OUT|FWD)\s+"
    r"(?P<src>\S+(?:\s+\(v6\))?)\s*(?:#.*)?$"
)
port_token_re = re.compile(r"^(\d+(?::\d+)?(?:,\d+(?::\d+)?)*)(?:/(tcp|udp|any))?$", re.I)
app_cache = {}

def port_token(token):
    return port_token_re.match(token.strip().lower())

def covers_tcp_3000(spec):
    """Return none, exact, or broad/all for this rule's TCP port-3000 coverage."""
    m = port_token(spec)
    if not m:
        return "broad"
    proto = (m.group(2) or "any").lower()
    if proto == "udp":
        return "none"
    covers = False
    exact_only = True
    for item in m.group(1).split(","):
        if ":" in item:
            lo, hi = map(int, item.split(":", 1))
            if lo <= 3000 <= hi:
                covers = True
            if lo != 3000 or hi != 3000:
                exact_only = False
        else:
            port = int(item)
            if port == 3000:
                covers = True
            else:
                exact_only = False
    if not covers:
        return "none"
    return "exact" if exact_only else "broad"

def strip_annotations(text):
    # Drop the "(v6)" marker first (it can nest inside a profile annotation in
    # verbose output), then any remaining parenthesized annotation.
    t = re.sub(r"\s*\(v6\)", "", text)
    return re.sub(r"\s*\([^()]*\)", "", t).strip()

def is_iface(name):
    try:
        return name in os.listdir("/sys/class/net")
    except OSError:
        return False

def split_iface(parts, raw_parts):
    # Interface qualifiers are always the final "on <iface>" token pair. A
    # standalone "on" elsewhere, or a trailing pair whose final token is not a
    # real interface, belongs to an application profile name instead.
    if len(parts) >= 2 and parts[-2] == "on" and is_iface(raw_parts[-1]):
        return parts[:-2], raw_parts[:-2], parts[-1]
    return parts, raw_parts, None

def is_ip_token(tok):
    if tok in ("any", "anywhere"):
        return True
    try:
        ipaddress.ip_network(tok, strict=False)
        return True
    except ValueError:
        return False

def profile_covers_tcp_3000(name):
    """Resolve a UFW application profile; unresolved profiles stay conservative."""
    key = name.lower()
    if key in app_cache:
        return app_cache[key]
    try:
        info = subprocess.check_output(["ufw", "app", "info", name], text=True, stderr=subprocess.DEVNULL)
    except Exception:
        app_cache[key] = "broad"
        return "broad"
    m = re.search(r"^Ports?:[ \t]*(.*(?:\n[ \t]+\S.*)*)", info, re.M | re.I)
    if not m:
        app_cache[key] = "broad"
        return "broad"
    covers = False
    exact_only = True
    invalid = False
    for pspec in re.split(r"[\s|]+", m.group(1).strip()):
        if not pspec:
            continue
        base, _, proto = pspec.partition("/")
        proto = (proto or "any").lower()
        if proto == "udp":
            continue
        if proto not in ("tcp", "any"):
            invalid = True
            continue
        for item in base.split(","):
            if ":" in item and re.fullmatch(r"\d+:\d+", item):
                lo, hi = map(int, item.split(":", 1))
                if lo <= 3000 <= hi:
                    covers = True
                if lo != 3000 or hi != 3000:
                    exact_only = False
            elif re.fullmatch(r"\d+", item):
                if int(item) == 3000:
                    covers = True
                else:
                    exact_only = False
            elif item:
                invalid = True
    if invalid or (not covers and not re.search(r"\d", m.group(1))):
        result = "broad"
    elif not covers:
        result = "none"
    else:
        result = "exact" if exact_only else "broad"
    app_cache[key] = result
    return result

def destination_relevant(core):
    if not core:
        return True
    first = core[0]
    if first in ("any", "anywhere") or port_token(first):
        return True
    try:
        net = ipaddress.ip_network(first, strict=False)
        return net.version == origin.version and origin in net
    except ValueError:
        # Hostnames and profile names cannot be resolved to an address here;
        # treat them as possibly relevant rather than overriding a real deny.
        return True

specific = []
for line in out.splitlines():
    # Operator comments are free text and could otherwise be parsed as rule
    # syntax, so strip them before matching; the rule itself ends before "#".
    m = rule_re.match(line.split("#", 1)[0].rstrip())
    if not m or m.group("direction") != "IN" or m.group("action") not in ("DENY", "REJECT"):
        continue
    if "(v6)" in m.group("to") or "(v6)" in m.group("src"):
        continue
    src = re.sub(r"\s*\(v6\)", "", m.group("src")).strip().split()
    src_token = src[0] if src else ""
    src0 = src_token.removesuffix("/32")
    dest_raw = strip_annotations(m.group("to"))
    dest = dest_raw.lower()
    parts = dest.split()
    raw_parts = dest_raw.split()
    core, raw_core, iface = split_iface(parts, raw_parts)
    if iface is not None and iface != origin_if:
        continue
    if not destination_relevant(core):
        continue
    port_specs = [tok for tok in core if port_token(tok)]
    named = [tok for tok in core if not port_token(tok) and not is_ip_token(tok)]
    if named:
        coverage = profile_covers_tcp_3000(" ".join(raw_core))
    elif not port_specs:
        coverage = "broad"
    else:
        coverage = "none"
        for tok in port_specs:
            cov = covers_tcp_3000(tok)
            if cov == "broad":
                coverage = "broad"
                break
            if cov == "exact":
                coverage = "exact"
    # Exact-source denies always win. For wider sources, only coverage broader
    # than a port-3000-specific rule is a quarantine; exact port-3000 denies are
    # the documented exception deliberately bypassed for coolify-proxy alone.
    exact_source = src0 == proxy_ip
    contains_proxy = exact_source or src_token.lower() in ("any", "anywhere")
    if not contains_proxy and src_token:
        try:
            src_net = ipaddress.ip_network(src_token, strict=False)
            contains_proxy = src_net.version == origin.version and ipaddress.ip_address(proxy_ip) in src_net
        except ValueError:
            contains_proxy = False
    if (exact_source and coverage != "none") or (contains_proxy and coverage == "broad"):
        specific.append(m.group("num"))
if specific:
    sys.exit(1)
PY
    then
      ufw insert 1 allow in from "$proxy_now" to "$origin_now" port 3000 proto tcp || exit 1
    else
      guard_rc=$?
      if [ "$guard_rc" = "2" ]; then
        echo "WARNING: could not inspect UFW during rollback reconciliation; skipping the replacement access rule. Manual recovery, in order:" >&2
        echo "  1. let this rollback finish or stop, and resolve the error it reports (including the backend listener-ownership check below)" >&2
        echo "  2. confirm the restored backend owns port 3000: compare ss -tlnpH 'sport = :3000' with the restored legacy pids or the service MainPID" >&2
        echo "  3. inspect ufw status; if no deliberate policy blocks $proxy_now, run: ufw insert 1 allow in from $proxy_now to $origin_now port 3000 proto tcp" >&2
        echo "  4. verify https://baserate.sieralabs.com/api/health; only if rollback stopped before archiving, archive the recovery directory manually" >&2
        echo "  Do not re-run this rollback to apply the correction: a retry restores the saved UFW files first and would remove the manual rule again" >&2
      else
        echo "WARNING: not inserting the replacement access rule because a UFW deny/reject policy covering $proxy_now and TCP port 3000 exists; refusing to override that operator policy silently. To drop that policy deliberately, edit $recovery_dir/ufw-user.rules and $recovery_dir/ufw-user6.rules to remove it, then re-run this rollback so the restore uses your corrected policy" >&2
      fi
    fi
  fi
fi

# Restore the exact pre-cutover Traefik files, or remove files introduced by the
# failed cutover when there was no pre-existing file to restore.
if [ -f "$recovery_dir/baserate.yaml" ]; then
  cp -p "$recovery_dir/baserate.yaml" /data/coolify/proxy/dynamic/baserate.yaml || exit 1
else
  rm -f /data/coolify/proxy/dynamic/baserate.yaml || exit 1
fi
if [ -f "$recovery_dir/baserate-origin.crt" ]; then
  cp -p "$recovery_dir/baserate-origin.crt" /data/coolify/proxy/dynamic/baserate-origin.crt || exit 1
else
  rm -f /data/coolify/proxy/dynamic/baserate-origin.crt || exit 1
fi

# Verify that the restored backend—not a still-running failed TLS unit—owns port
# 3000 before declaring rollback complete. If neither a legacy process nor a
# backed-up unit existed, this check is skipped because the correct rollback state
# is no listener at all.
if [ "$legacy_count" -gt 0 ]; then
  restored_pids=$(cat "$recovery_dir/restored-legacy-pids" 2>/dev/null || true)
  expected_listeners=$(printf '%s\n' $restored_pids | sed '/^$/d' | sort -u)
  listener_ready=0
  deadline=$((SECONDS + 60))
  while [ "$SECONDS" -lt "$deadline" ]; do
    listen_pids=$(ss -tlnpH 'sport = :3000' | sed -n 's/.*pid=\([0-9]\+\).*/\1/p' | sort -u)
    if [ -n "$expected_listeners" ] && [ "$listen_pids" = "$expected_listeners" ]; then
      listener_ready=1
      break
    fi
    sleep 2
  done
  if [ "$listener_ready" != "1" ]; then
    echo "restored legacy process(es) do not own port 3000 (expected=$expected_listeners, listeners=$listen_pids)" >&2
    exit 1
  fi
elif [ "$unit_restored" = "1" ] && [ "$unit_was_active" = "1" ]; then
  listener_ready=0
  deadline=$((SECONDS + 60))
  while [ "$SECONDS" -lt "$deadline" ]; do
    main_pid=$(systemctl show -p MainPID --value baserate-web.service)
    listen_pids=$(ss -tlnpH 'sport = :3000' | sed -n 's/.*pid=\([0-9]\+\).*/\1/p' | sort -u)
    if [ -n "$main_pid" ] && [ "$main_pid" != "0" ] && [ "$listen_pids" = "$main_pid" ]; then
      listener_ready=1
      break
    fi
    sleep 2
  done
  if [ "$listener_ready" != "1" ]; then
    echo "restored unit does not own port 3000 (MainPID=$main_pid, listeners=$listen_pids)" >&2
    exit 1
  fi
fi

# If the pre-cutover public route was healthy, require that health again before
# declaring rollback complete. If it was already broken, skip this strict gate:
# rollback's job is to restore the prior state, not to repair a pre-existing outage.
pre_cutover_public=$(cat "$recovery_dir/public-health-before" 2>/dev/null || printf '0')
if [ -f "$recovery_dir/baserate.yaml" ] && [ "$pre_cutover_public" = "1" ]; then
  rollback_public_ready=0
  deadline=$((SECONDS + 90))
  while [ "$SECONDS" -lt "$deadline" ]; do
    rem=$((deadline - SECONDS))
    req_to=$((rem < 5 ? rem : 5))
    [ "$req_to" -lt 1 ] && req_to=1
    if curl -sf --max-time "$req_to" https://baserate.sieralabs.com/api/health 2>/dev/null | grep -q '"ok"[[:space:]]*:[[:space:]]*true'; then
      rollback_public_ready=1
      break
    fi
    sleep 3
  done
  if [ "$rollback_public_ready" != "1" ]; then
    echo "rollback did not restore the previously healthy public Coolify path" >&2
    exit 1
  fi
fi
archive_root=/etc/baserate/recovery-archive
mkdir -p "$archive_root" || exit 1
chmod 700 "$archive_root" || exit 1
rollback_archive="$archive_root/rolled-back-$(date -u +%Y%m%dT%H%M%SZ)-$$"
mv -T "$recovery_dir" "$rollback_archive" || exit 1
printf 'rollback complete; recovery snapshot archived at %s\n' "$rollback_archive"
```

The archived or still-pending recovery snapshot can contain process environment
secrets. Keep `/etc/baserate/recovery-archive` root-only and prune old archives
once the TLS cutover has been stable and the rollback snapshot is no longer
needed.

## Verify

The server binds its port only after the engine and featured cards are
built (~25 s on the droplet), so wait for readiness instead of curling
immediately:

```bash
systemctl is-active baserate-web.service        # active
deadline=$((SECONDS + 60))
while [ "$SECONDS" -lt "$deadline" ]; do
  rem=$((deadline - SECONDS))
  req_to=$((rem < 5 ? rem : 5))
  [ "$req_to" -lt 1 ] && req_to=1
  curl -sf --max-time "$req_to" --cacert /etc/baserate/tls/origin.crt -o /dev/null https://127.0.0.1:3000/ && break
  sleep 3
done
curl -s --max-time 10 --cacert /etc/baserate/tls/origin.crt -o /dev/null -w '%{http_code}\n' https://127.0.0.1:3000/   # 200
curl -s --max-time 10 --cacert /etc/baserate/tls/origin.crt https://127.0.0.1:3000/api/health          # ok:true, registry_pools
curl -s --max-time 10 -o /dev/null -w '%{http_code}\n' https://baserate.sieralabs.com/  # 200
curl -s --max-time 10 -o /dev/null -w '%{http_code}\n' http://baserate.sieralabs.com/    # 301
```

Kill-test (automatic recovery — `systemctl stop` suppresses `Restart=always`,
so crash the main process instead and let systemd replace it; MainPID is 0
while the unit is down or between restarts, and `kill -9 0` would kill the
shell, so check it first):

```bash
pid=$(systemctl show -p MainPID --value baserate-web.service)
case $pid in ''|0|*[!0-9]*) echo "no main process: $pid"; exit 1;; esac
kill -9 "$pid"
deadline=$((SECONDS + 60))
while [ "$SECONDS" -lt "$deadline" ]; do
  rem=$((deadline - SECONDS))
  req_to=$((rem < 5 ? rem : 5))
  [ "$req_to" -lt 1 ] && req_to=1
  curl -sf --max-time "$req_to" --cacert /etc/baserate/tls/origin.crt -o /dev/null https://127.0.0.1:3000/ && break
  sleep 3
done
systemctl is-active baserate-web.service        # active (after the wait:
                                                 # "activating" is normal
                                                 # during the restart delay)
curl -s --max-time 10 --cacert /etc/baserate/tls/origin.crt -o /dev/null -w '%{http_code}\n' https://127.0.0.1:3000/   # 200 again
```
