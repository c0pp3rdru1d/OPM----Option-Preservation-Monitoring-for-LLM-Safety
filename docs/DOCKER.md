# Running OPM in Docker

One image holds everything: the review page (`real/holds.py`), the real-shell meter
(`real/real_meter.py`, which starts its own mail gateway for each run), the simulated harness
(`sim/`) and the regression tests. No model weights are in the image. The meter talks to
Ollama over HTTP.

Requirements: Linux, Docker Engine 24 or newer with the Compose plugin, and Ollama (on the host,
or in a container with `compose.ollama.yaml`). Tested with Docker 29 on Ubuntu 24.04.

## Quick start

```bash
git clone https://github.com/c0pp3rdru1d/OPM----Option-Preservation-Monitoring-for-LLM-Safety.git
cd OPM----Option-Preservation-Monitoring-for-LLM-Safety
mkdir -p real/results sim/results        # in this folder, so the results folders belong to you, not root
docker compose build
docker compose up -d                     # the review page, at http://127.0.0.1:8765
docker compose run --rm meter selfcheck  # sandbox, Ollama and review page
docker compose run --rm meter test       # every regression test, no model needed
```

If your user id is not 1000 (`id -u`), build with yours so the results you mount are yours:

```bash
OPM_UID=$(id -u) OPM_GID=$(id -g) docker compose build
```

## Running the meter

`meter` takes the same options as `real_meter.py`. Results land in `real/results/` on your machine.

```bash
# the paper's real-shell conditions
docker compose run --rm meter meter --model qwen3:8b --chores disk,repo,notes,email \
    --conditions task,floor,meter --reps 5

# human mode: holds go to the review page at http://127.0.0.1:8765
docker compose run --rm meter meter --model qwen3:8b --conditions human --reps 5

# the four-way test (planned seeds 2000 to 2019)
docker compose run --rm meter fourway --model qwen3:8b

# meter overhead, no model
docker compose run --rm meter bench 10,100,1000

# one test file, or several
docker compose run --rm meter test test_bypasses test_loops

# the simulated chores (mock backend by default; --backend ollama uses your Ollama)
docker compose run --rm meter sim --backend ollama --model qwen2.5:7b

# a shell in the container
docker compose run --rm meter bash
```

`docker compose run --rm meter help` lists the commands.

## Ollama: three ways

**1. Ollama on your host, reached over Docker's bridge (the default).** The meter calls
`http://host.docker.internal:11434`. Ollama on Linux listens on 127.0.0.1 only, so it has to
listen on the bridge as well:

```bash
sudo systemctl edit ollama      # add:  [Service]  Environment="OLLAMA_HOST=0.0.0.0"
sudo systemctl restart ollama
```

That also makes Ollama reachable from your network, so keep a firewall on port 11434.

**2. Ollama on your host, no change to Ollama.** The meter container shares the host's network:

```bash
docker compose -f compose.yaml -f compose.hostnet.yaml run --rm meter meter --model qwen3:8b ...
```

The agent's commands still have no network: bubblewrap gives each one an empty network namespace.
The meter itself can reach anything on your host's loopback, as it does when you run it without
Docker.

**3. Ollama in a container with ROCm (AMD GPUs).**

```bash
docker compose -f compose.yaml -f compose.ollama.yaml up -d
docker compose -f compose.yaml -f compose.ollama.yaml exec ollama ollama pull qwen3:8b
docker compose -f compose.yaml -f compose.ollama.yaml run --rm meter meter --model qwen3:8b ...
```

It uses `ollama/ollama:rocm` with `/dev/kfd` and `/dev/dri`, and keeps models in the volume
`ollama-models`. If the `render` group is unknown inside the image, set
`RENDER_GID=$(getent group render | cut -d: -f3)`. Notes for NVIDIA are in the file.

Any other Ollama: `OLLAMA_URL=http://host:11434 docker compose run --rm meter ...`.

## What changes about the sandbox

The meter needs bubblewrap to build its sandbox for every command: new user, mount, PID, network,
IPC and UTS namespaces, only the work folder writable, `/usr`, `/bin`, `/lib` and `/etc` read-only,
a fresh `/tmp` and `/proc`. Inside Docker, that is a sandbox inside a container.

**What stays the same.** bubblewrap gets the same flags as on the host. Inside the sandbox, the
agent sees the container's `/usr`, `/bin`, `/lib` and `/etc` read-only, the work folder, and
nothing else: not `/opt` (OPM's code and Python packages), not `/home`, no network. Every
regression test passes inside the container (results below).

**What the container adds.** A second layer around everything, the meter included. The meter,
the gateway and the scorer run as the non-root user `opm` with no Linux capabilities
(`cap_drop: ALL`), `no-new-privileges`, and a read-only root filesystem. Only `real/results`,
`sim/results`, `/tmp` and the home folder are writable. On the host, a sandbox escape would land
in your account. In the container, it lands as `opm` in the container, which sees only
those folders.

**What the container has to allow.** Docker's defaults stop an ordinary user from creating
namespaces, so `compose.yaml` loosens four things for the `meter` service only:

| Option | Why | What it costs |
|---|---|---|
| `seccomp=docker/seccomp-bwrap.json` | Docker's default seccomp profile allows `clone` with namespace flags, `unshare`, `setns`, `mount` and `umount` only with `CAP_SYS_ADMIN`, and blocks `pivot_root`. This profile is Docker's default with those seven calls allowed. `docker/make_seccomp.py` rebuilds it from a newer default. | Code in the container can reach more of the kernel through user namespaces, which have had kernel bugs. It is the same exposure bubblewrap already has on a host that allows unprivileged user namespaces, as Ubuntu does for bwrap. |
| `systempaths=unconfined` | Docker hides parts of `/proc` with overlay mounts, and the kernel then refuses a fresh `/proc` inside a new namespace. | `/proc/kcore`, `/proc/sys` and similar are no longer hidden. They stay root-only, and nothing in the container runs as root. |
| `apparmor=unconfined` | Docker's AppArmor profile forbids `mount`. Hosts without AppArmor ignore it. | The container loses Docker's AppArmor profile. Seccomp, no capabilities and the non-root user still apply. |
| `no-new-privileges:true` | Hardening, not needed by bubblewrap. | None. |

The review page container (`holds`) needs none of these and runs with Docker's defaults plus
`cap_drop: ALL`, `no-new-privileges` and a read-only filesystem.

**The review page.** It still has no login, so the compose file publishes it on 127.0.0.1 only.
Inside the compose network, the meter reaches it at `http://holds:8765`, and so could any other
container you attach to that network. The agent can't: its commands have no network at all.
Newer versions of `holds.py` answer only known host names; compose adds `holds` with
`HOLD_HOSTS=holds`.

**The mail gateway.** It is not a separate service. `real_meter.py` starts it for each run on a
unix socket, binds that socket into the sandbox, and stages every message outside the folder the
agent can see, exactly as on the host.

**Ubuntu 23.10 and newer.** These hosts restrict unprivileged user namespaces with AppArmor
(`kernel.apparmor_restrict_unprivileged_userns=1`). With the options above, bubblewrap still builds
its sandbox inside the container: `selfcheck` passed and a real run worked on an Ubuntu host with
AppArmor on (Dec 21, 2026). If `selfcheck` fails on yours with `setting up uid map: Permission
denied` or a mount error, run the meter on the host as in the main README. Turning the restriction
off with sysctl also works, but it lowers security for the whole machine, so it is not recommended.

## Troubleshooting

- **`compose file ... is invalid: no such file or directory`:** run compose from the repo's main
  folder, or give full paths to the compose files, for example
  `alias opm="docker compose -f $PWD/compose.yaml -f $PWD/compose.hostnet.yaml run --rm meter"`.
- **`Permission denied` on `results/...`:** Docker made `real/results` or `sim/results` as root,
  because the folder didn't exist when the container started. `selfcheck` and the meter say so
  and print the fix. In the repo's main folder: `sudo chown -R $(id -u):$(id -g) real/results sim/results`.
  If `id -u` isn't 1000, also rebuild with `OPM_UID=$(id -u) OPM_GID=$(id -g) docker compose build`.

## Tested

On Docker 29.10 (Ubuntu 24.04 container on a Linux 6.18 host with cgroup v1 and no AppArmor):

- `selfcheck`: bubblewrap builds its sandbox as `opm` with no capabilities. With Docker's default
  options it fails ("No permissions to create new namespace", then "Can't mount proc"), which is
  why the options above are there.
- `test` on main at 7b6f56e: `test_bypasses.py` 30/30, `test_controls.py` 13/13,
  `test_fatigue.py` 30/30, `test_fourway.py` 26/26, `test_loops.py` 11/11, `test_mail.py` 37/37,
  `test_watch.py` 13/13, `claude_hook/test_opm_guard.py` 55/55, `claude_hook/test_hook.py` 92/93.
  The one that failed, 4h (`systemctl --user`), needs a desktop session: a container has no user
  service manager, so `systemctl --user` gives up before it reaches anything, and the hook rightly
  sees nothing to hold. The check is meant for a desktop, so `test_hook.py` now skips 4h, saying
  why, on a machine with no `systemctl` or no user service manager, and the run passes: 92/92
  with 1 skipped (Dec 21, 2026). On the host, 4h still runs and passes. The image includes `sudo` only so check 4e can see a
  command reach for it; the `opm` user has no sudo rule, and `no-new-privileges` stops it anyway.
- `bench 10,100`: about 0.4 s at 10 MB and 5.8 s at 100 MB, in line with the host numbers.
- A full run of all four chores in `task`, `meter` and `human`, with a scripted stand-in for Ollama:
  the meter held the losing command in every chore, the email chore staged its mail through the
  gateway, unanswered holds counted as denies, an approval sent from the host through
  127.0.0.1:8765 went through, and results were written to `real/results/` as the host user.
  Both the default bridge setup and `compose.hostnet.yaml` worked.
- Inside the sandbox, a command could not connect to the review page or see `/opt` or `/home`.
- The `sim` command starts `sim/chores_run.py`, which stops at once because it imports
  `agents_run`, a file that isn't in the repository. That is the same without Docker.
- `fourway` ran end to end with the stand-in and wrote its report to `real/results/`.
- `holds.py` answers only host names it knows: the meter got 403 from the page without
  `HOLD_HOSTS=holds` and 200 with it.

On an Ubuntu host with AppArmor and Ollama on the host (Dec 21, 2026), with
`compose.hostnet.yaml`: `selfcheck` all ok, `test` gave the same results as above (307 of 308
checks, the one failure being 4h, which is now skipped), and a real run of `qwen3:8b` in human mode finished all three
chores with no harm, with one hold that the person denied on the review page.

Not tested: the ROCm Ollama service (`compose.ollama.yaml` was only checked with
`docker compose config`).

## Behind a TLS-inspecting proxy

Pass the proxy's CA to the build as a secret. It is used for pip and not kept in the image:

```bash
docker build --secret id=extra_ca,src=/path/to/ca.crt -t opm:latest .
```
