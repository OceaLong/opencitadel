# Deploy Scripts

[中文](README.zh-CN.md)

Host preparation for a single Ubuntu server that runs the OpenCitadel Compose
stack. These scripts change or inspect the host only; they do not touch
Compose services, container limits or Runtime Policy.

## Scripts

| Script | Purpose |
| --- | --- |
| [`host-tune.sh`](host-tune.sh) | Apply sysctl, swap and Docker log-rotation settings (run as root) |
| [`verify-host-health.sh`](verify-host-health.sh) | Write a text snapshot of memory, swap, `vmstat` and container usage |

## `host-tune.sh`

Written for a 16 GB single-node host. It is idempotent and does the following:

| Area | Change |
| --- | --- |
| `/etc/sysctl.conf` | `net.core.somaxconn = 65535`, `net.ipv4.tcp_max_syn_backlog = 65535`, `vm.swappiness = 10`, then `sysctl -p` |
| Swap | Creates and enables `SWAP_FILE` (default `/swapfile`) of `SWAP_SIZE_GB` (default `4`) GiB and adds it to `/etc/fstab`; skipped if already active. An existing inactive file is reformatted and enabled but not added to `/etc/fstab` |
| `/etc/docker/daemon.json` | Merges `log-driver: json-file` (if unset) and `log-opts` `max-size: 100m`, `max-file: 3`; creates the file if missing |
| Docker | Restarts the daemon when it is active, which restarts running containers |

Run it in a maintenance window.

## `verify-host-health.sh`

```bash
bash deploy/scripts/verify-host-health.sh [phase]   # phase defaults to "snapshot"
```

Writes `${OUT_DIR:-/tmp/opencitadel-health}/health-<phase>-<UTC timestamp>.txt`
containing `free -h`, `swapon --show`, `vmstat 1 5`, `docker stats --no-stream`,
the `opencitadel-sandbox-*` containers and `vm.swappiness`. It records data
only; it does not judge capacity.

## Typical sequence

```bash
bash deploy/scripts/verify-host-health.sh before
sudo bash deploy/scripts/host-tune.sh
bash deploy/scripts/verify-host-health.sh after
```

Compare the two files: after tuning, `vmstat` `si`/`so` should stay at 0 under
normal load.

## Related

- [Deployment](../../docs/operations/deployment.md)
