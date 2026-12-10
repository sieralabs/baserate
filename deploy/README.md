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
  `coolify-proxy` container's IP (installed in step 1 below). **Proxy IP contract:** step 1 pins port `3000` to `coolify-proxy`'s current container IPv4 address — either configure a static IPv4 for `coolify-proxy` in its Docker Compose network configuration, or re-run step 1 and re-verify `https://baserate.sieralabs.com/api/health` whenever `coolify-proxy` is recreated or upgraded so a new container IP does not break the public route.
- `--trust-proxy` makes the per-client rate limiter use the last
  `X-Forwarded-For` hop instead of the Traefik container's own address.
  Only use it behind exactly one reverse proxy.

## Install

If the server was started by hand (nohup), stop that process first — as long
as it holds `127.0.0.1:3000`, the unit's bind retries and the loopback checks
below keep passing against the old process, which Traefik cannot reach.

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
legacy_pids=$(python3 - "$unit_pid" <<'PY' || exit 1
import os, re, subprocess, sys
unit_pid = sys.argv[1]
out = subprocess.check_output(["ss", "-tlnpH", "sport = :3000"], text=True)
pids = sorted(set(re.findall(r"pid=(\d+)", out)))
legacy, conflicts = [], []
for pid in pids:
    if pid == unit_pid:
        continue
    try:
        exe = os.path.basename(os.readlink(f"/proc/{pid}/exe"))
        cwd = os.readlink(f"/proc/{pid}/cwd")
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            argv = [a.decode("utf-8", "replace") for a in f.read().split(b"\0") if a]
    except OSError:
        conflicts.append(f"pid {pid} (unreadable)")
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
    else:
        conflicts.append(f"pid {pid} (script={script})")
if conflicts:
    sys.stderr.write("port 3000 conflict(s): " + ", ".join(conflicts) + "; aborting without stopping legacy server\n")
    sys.exit(1)
print(" ".join(legacy))
PY
) || exit 1
# (`legacy_pids` are stopped after preflight, cert, and dependency prep succeed below)

# 1. firewall FIRST (before starting --trust-proxy): inspect coolify-proxy IP,
#    purge stale port-3000 allow/limit rules, allow ONLY the current proxy IP, and verify
#    effective policy (including UFW application profiles, LIMIT rules, and port ranges).
#    Note: re-run this block if coolify-proxy is recreated without a static IPv4.
proxy_ip=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{println}}{{end}}' coolify-proxy 2>/dev/null | grep -E '^[0-9.]+$')
if [ "$(printf '%s\n' "$proxy_ip" | grep -c .)" != "1" ]; then
  echo "expected exactly one coolify-proxy IPv4 address, got: $proxy_ip" >&2
  exit 1
fi
while rule_num=$(ufw status numbered 2>/dev/null | sed -En 's/^\[[[:space:]]*([0-9]+)\][[:space:]]+3000(\/tcp)?([[:space:]]+\(v6\))?[[:space:]]+(ALLOW|LIMIT)[[:space:]]+IN([[:space:]]|$).*/\1/p' | head -n1); [ -n "$rule_num" ]; do
  ufw --force delete "$rule_num" || exit 1
done
ufw allow in from "$proxy_ip" to any port 3000 proto tcp || exit 1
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
    for pspec in re.split(r"[\s,|]+", m.group(1).strip()):
        if not pspec:
            continue
        base, _, proto = pspec.partition("/")
        if proto.lower() == "udp":
            continue
        if ":" in base and re.fullmatch(r"\d+:\d+", base):
            lo, hi = map(int, base.split(":", 1))
            if lo <= 3000 <= hi:
                hit = True
        elif re.fullmatch(r"\d+", base) and int(base) == 3000:
            hit = True
    app_cache[name] = hit
    return hit

for line in txt.splitlines():
    act = re.search(r"\b(ALLOW|LIMIT)\b", line)
    if not act:
        continue
    if re.search(r"\b(ALLOW|LIMIT)\s+(OUT|FWD)\b", line):
        continue
    to_part = line[:act.start()]
    rest = line[act.end():]
    from_part = rest.lstrip().removeprefix("IN").strip().split("#", 1)[0].strip()
    dest = re.sub(r"\(v6\)", "", to_part).strip()
    dest_lc = dest.lower()
    if "udp" in dest_lc and "tcp" not in dest_lc:
        continue
    toks = [t.split("/", 1)[0] for t in dest_lc.replace(",", " ").split()]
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
        if re.fullmatch(r"\d+\.\d+\.\d+\.\d+(/\d+)?", dest_lc):
            covers_3000 = True
        else:
            covers_3000 = profile_covers_3000(dest)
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

# 2. backend origin TLS cert (SAN 172.18.0.1 & 127.0.0.1) + systemd unit
#    CUTOVER NOTE (existing HTTP->3000 installs): switching the origin to TLS-only in Step 2
#    before Step 4 installs baserate-origin.crt and updates baserate.yaml creates a planned
#    ~30-60s public outage window while Step 3 verifies https://172.18.0.1:3000/api/health
#    (origin-only readiness passes before the public Traefik route is switched).
#    Back up both files first so either side can be rolled back cleanly if Step 3 aborts:
mkdir -p /etc/baserate/tls /data/coolify/proxy/dynamic || exit 1
if [ -f /etc/systemd/system/baserate-web.service ]; then
  cp /etc/systemd/system/baserate-web.service /etc/baserate/baserate-web.service.bak || exit 1
fi
if [ -f /data/coolify/proxy/dynamic/baserate.yaml ]; then
  cp /data/coolify/proxy/dynamic/baserate.yaml /etc/baserate/baserate.yaml.bak || exit 1
fi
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
.venv/bin/pip install -r requirements.txt || exit 1
cp deploy/baserate-web.service /etc/systemd/system/baserate-web.service || exit 1
systemctl daemon-reload || exit 1
systemctl enable baserate-web.service || exit 1
for pid in $legacy_pids; do
  kill "$pid" || exit 1
done
systemctl restart baserate-web.service || exit 1

# 3. wait for the managed process itself (MainPID matching port 3000 listener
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
  echo "managed listener not ready on port 3000 (MainPID=$main_pid, listeners=$listen_pids); aborting" >&2
  exit 1
fi

# 4. Traefik dynamic route + origin CA cert (installed last after firewall & TLS readiness;
#    if Step 3 or public verification below fails mid-cutover, restore /etc/baserate/*.bak,
#    run `systemctl daemon-reload && systemctl restart baserate-web.service`, and verify
#    both local port 3000 and https://baserate.sieralabs.com/api/health)
cp /etc/baserate/tls/origin.crt /data/coolify/proxy/dynamic/baserate-origin.crt
cp deploy/baserate.yaml /data/coolify/proxy/dynamic/baserate.yaml
python3 -c "import yaml; yaml.safe_load(open('/data/coolify/proxy/dynamic/baserate.yaml'))"
```

DNS is the existing `*.sieralabs.com` wildcard — no DNS change is needed.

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
