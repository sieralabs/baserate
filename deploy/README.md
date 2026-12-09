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
  proxy (`172.18.0.1:3000`). The droplet firewall (ufw, default deny
  incoming) keeps port 3000 closed to the public internet; only the Coolify
  network may connect:
  `ufw allow in from 172.18.0.0/16 to any port 3000 proto tcp`
- `--trust-proxy` makes the per-client rate limiter use the last
  `X-Forwarded-For` hop instead of the Traefik container's own address.
  Only use it behind exactly one reverse proxy.

## Install

If the server was started by hand (nohup), stop that process first — as long
as it holds `127.0.0.1:3000`, the unit's bind retries and the loopback checks
below keep passing against the old process, which Traefik cannot reach.

```bash
# 0. cutover: if the legacy hand-started Base Rate server holds port 3000,
#    stop it — it blocks the unit's bind. The listener's script argument
#    is resolved against its own working directory, so only this
#    installation's server is signalled, however it was started. Any
#    other listener is a conflict and stops the install: routing the
#    public hostname at an unknown service would expose it.
unit_pid=$(systemctl show -p MainPID --value baserate-web.service \
           2>/dev/null || echo 0)
for pid in $(ss -tlnpH 'sport = :3000' \
             | sed -n 's/.*pid=\([0-9]\+\).*/\1/p'); do
  [ "$pid" = "$unit_pid" ] && continue
  # the script the interpreter runs: the first argv after the
  # interpreter, skipping valueless options (-u, -B, ...). An
  # interpreter flag that takes a value (-c, -m, -W, -X) means this is
  # not a plain script run: it stays a conflict for the operator rather
  # than risking a signal to a process that merely mentions the path.
  script=
  while IFS= read -r a; do
    case "$a" in
      -c|-m|-W|-X) script=; break ;;
      -*) ;;
      *) script=$a; break ;;
    esac
  done <<EOF
$(tr '\0' '\n' < "/proc/$pid/cmdline" | tail -n +2)
EOF
  case "$script" in
    /*) full=$script ;;
    *)  full=$(readlink -f "/proc/$pid/cwd/$script" 2>/dev/null) ;;
  esac
  case "$full" in
    /root/long-tail/baserate/web/server.py) kill "$pid" ;;
    *) echo "port 3000 is held by pid $pid ($full), which is not this" \
         "installation's server; resolve the conflict and rerun"; exit 1 ;;
  esac
done

# 1. systemd service (run from the repo root on the droplet). restart, not
#    start: a rerun of this block must replace an already-running process,
#    or an edited unit file (for example a changed bind address) would
#    never take effect — start is a no-op on an active unit.
cp deploy/baserate-web.service /etc/systemd/system/baserate-web.service
systemctl daemon-reload
systemctl enable baserate-web.service
systemctl restart baserate-web.service

# 2. the managed process must own the port: wait for the listener (the
#    warm-up binds only after the engine and featured cards are built),
#    then compare the pid in ss output with the unit's MainPID
for i in $(seq 1 20); do
  ss -tln | grep -q ':3000 ' && break; sleep 3
done
ss -tlnp | grep :3000
systemctl show -p MainPID --value baserate-web.service

# 2. firewall: allow the Coolify proxy network to reach port 3000
ufw allow in from 172.18.0.0/16 to any port 3000 proto tcp

# 3. Traefik dynamic route (picked up automatically, no proxy restart).
#    The validation needs PyYAML (apt install python3-yaml, or
#    pip install pyyaml); without it, skip the check and watch the proxy
#    logs: Traefik reports an invalid route file when it picks it up.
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
for i in $(seq 1 20); do
  curl -sf -o /dev/null http://127.0.0.1:3000/ && break; sleep 3
done
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3000/   # 200
curl -s http://127.0.0.1:3000/api/health          # ok:true, registry_pools
curl -s -o /dev/null -w '%{http_code}\n' https://baserate.sieralabs.com/  # 200
curl -s -o /dev/null -w '%{http_code}\n' http://baserate.sieralabs.com/    # 301
```

Kill-test (automatic recovery — `systemctl stop` suppresses `Restart=always`,
so crash the main process instead and let systemd replace it; MainPID is 0
while the unit is down or between restarts, and `kill -9 0` would kill the
shell, so check it first):

```bash
pid=$(systemctl show -p MainPID --value baserate-web.service)
case $pid in ''|0|*[!0-9]*) echo "no main process: $pid"; exit 1;; esac
kill -9 "$pid"
for i in $(seq 1 20); do
  curl -sf -o /dev/null http://127.0.0.1:3000/ && break; sleep 3
done
systemctl is-active baserate-web.service        # active (after the wait:
                                                 # "activating" is normal
                                                 # during the restart delay)
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3000/   # 200 again
```
