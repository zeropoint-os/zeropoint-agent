# ZeroPoint Agent

ZeroPoint Agent is the graph-based control plane for ZeroPoint OS. It models
hardware, storage, configuration, modules, services, and exposures as one typed
dependency graph backed by SQLite.

The agent is backend-only. Clients such as the CLI, MCP servers, UIs, and local
language models inspect and mutate the same REST API and durable graph.

## Core model

- **GraphStore** persists desired state, observed state, ownership, and graph
  revisions in SQLite.
- **Promises and Jobs** make external operations durable, cancellable,
  restart-safe, and observable.
- **GraphRuns** verify, resolve, or remove dependency subgraphs until they reach
  a fixed point. Graph edits made while a Resolve is active (including while
  it waits for a reboot) are folded into that same Resolve: its command set is
  reconciled transactionally against what it has already done. Unrun commands
  that are no longer needed are dropped, nodes it already applied and that
  were then deleted or changed get a compensating remove/resolve, waiting
  commands whose goal is unchanged keep waiting, and a running command is
  never rewritten (the refresh waits for it).
- **Hardware nodes** discover disks, partitions, filesystems, mounts, GPUs,
  network interfaces, USB, PCI, and machine inventory. Storage separates
  declared state from observation. Discovery only produces read-only
  `DiscoveredFilesystem` and `DiscoveredMount` nodes: they are probed without
  mounting, feed mounts the real native identifier, and never wipe or
  unmount. Managed filesystem kinds (`Ext4Filesystem`, `XfsFilesystem`,
  `BtrfsFilesystem`, `FatFilesystem`; more are added as new node types) are
  explicit desired-state nodes that discovery never creates or adopts, and
  discovery skips partitions they represent. Creating one requires
  `confirm: true` (CLI `--confirm`), and that persisted confirmation
  authorizes Resolve to establish the filesystem over whatever the partition
  held. Its identity fingerprint (encoded in the native UUID or FAT volume ID)
  is the durable witness: matching media is a no-op, and later mismatches are
  treated as drift and re-established. The running system's root or boot
  partition is never replaced. Otherwise fstab/crypttab entries for the
  replaced media are commented out under a `zeropoint-replace` marker, and
  media the kernel still holds is cleared by a guarded early-boot unit: the
  node returns PENDING_REBOOT and converges after the reboot. Removing the node
  before then cancels the unit and restores those entries. A
  Zeropoint-shaped identifier on undeclared media grants nothing.
  Checks never mount, and removal wipes only its own filesystem at the next
  boot. `ManagedMount` declares a mount of either a managed or a discovered
  filesystem. It owns one systemd `.mount` unit named from the mountpoint and
  marked with its identity, mounts by the filesystem's native identifier,
  verifies the live mount with `findmnt`, and never formats or writes the
  filesystem. Removal stops and deletes only a unit that still carries its
  marker. Each `systemctl` call is bounded by the node's `timeout` (seconds,
  default 90; `-1` waits indefinitely). A timeout is ambiguous, so the node
  re-reads the unit and live mount: if converged it logs the timeout and
  succeeds, otherwise it fails with an explicit timeout and a retry resumes.
  Managed filesystem labels: `None`/`""` declares no label (the existing one
  is left alone); a declared label is converged without reformatting using
  each kind's own tool (`e2label`, `xfs_admin -L`, `btrfs filesystem label`,
  `fatlabel`) and re-probed. XFS and FAT can only be relabelled unmounted, so
  in use they fail retry-safely. Partitions verify number, type, GPT name and
  size on every Resolve: type/name are edited in place, the last partition
  may grow into following free space, and shrinking, renumbering or editing
  the running root/boot partition is an explicit error. Discovered
  partitions declare exactly what was probed (GPT name, type; an unprobed
  type is undeclared and never edited). Unit-file and boot-configuration
  changes record a durable reload-needed marker, so a timed-out
  `daemon-reload` is retried rather than assumed done.
- **Driver firmware** is owned by concrete hardware kinds that discovery
  selects: `IntelGpu` (i915 DMC/GuC/HuC, `firmware-misc-nonfree`),
  `IntelWifi` (`firmware-iwlwifi`), `IntelBluetooth` (`firmware-iwlwifi`),
  `Rtl8168Nic` (`firmware-realtek`) and `Rtl8761bBluetooth`
  (`firmware-realtek`). Resolving one installs its Debian package if missing
  (adding a Zeropoint-owned `non-free-firmware` apt source when no candidate
  exists), refreshes the initramfs for early-loading drivers, and checks this
  boot's kernel log for firmware the driver failed to load and for the
  kind's own fatal messages (a wedged i915 GPU, an iwlwifi "No config found"
  probe failure). Success requires the kind's driver bound to the device, so
  missing error lines alone never turn a node green. Firmware only a reboot
  can load yields PENDING_REBOOT; failures that persist after that reboot, or
  that no package provides, are errors. `IntelBluetooth` may install
  `firmware-iwlwifi` from `<codename>-backports` (non-free-firmware only, via
  `-t`) when the adapter requests firmware the stable package lacks, and
  `IntelGpu` likewise installs `firmware-intel-graphics` from backports when
  i915 requests blobs no installed package provides (Debian 20250410+ moved
  the `i915/` blobs out of `firmware-misc-nonfree`, so a backports kernel with
  backports `firmware-misc-nonfree` needs it); the initramfs is then
  refreshed and the node waits for a reboot. These
  nodes re-verify on every Resolve. Other devices stay read-only
  `HardwareDevice` nodes.
- **Wi-Fi kinds** (`IntelWifi`, `IntelAx101BackportsWifi`) also own the
  wireless regulatory database: each declares `wireless-regdb` (stable `main`)
  and requires `regulatory.db` on disk. cfg80211 reads it only at boot, so
  installing it this boot yields PENDING_REBOOT; after that reboot a
  `regulatory.db` load failure in the kernel log is an error, and an
  installed package without the file is an error rather than a reboot.
  Bluetooth and wired NIC kinds do not own it.
- **Host operations** by these driver kinds (packages, initramfs, GRUB) share
  one neutral seam. Each node's `operation_timeout` (seconds, default 7200
  for slow USB roots; `-1` waits indefinitely) bounds all of its package and
  boot-artifact work in one Resolve, including waiting for others. Every
  Zeropoint package or boot-artifact writer holds one host lock
  (`/var/lib/zeropoint/host-operations.lock`, shared by nodes, threads and
  agent processes) and first waits until no external writer is running:
  apt/dpkg locks, or `update-initramfs`/`mkinitramfs`/`update-grub`/
  `grub-mkconfig` processes (including orphans of an earlier run). Reads
  (`dpkg-query`, `apt-cache policy`) wait for the apt/dpkg locks and are
  repeated if a writer started meanwhile. An interrupted dpkg run (`dpkg
  --audit` non-empty) is finished with `dpkg --configure -a` before
  anything is installed. Commands run in their own process group; on a
  timeout the whole tree gets SIGTERM, then SIGKILL after a grace period, and
  is reaped, so no orphan keeps writing. A timed-out boot operation is then
  judged by its authoritative result (fresh initrds and no partial `.new`
  files, a fresh `grub.cfg`/`grubenv`): complete means it continues; otherwise
  a typed, retry-safe error names the operation and timeout. Intent is
  recorded first, and a retry removes partial `.new` artifacts (only while
  holding the lock with no other writer running) and regenerates them. Lock
  waits that outlast the budget are errors naming the holder, never a claim
  that the device is unsupported.
  *OS recommendation:* the image should not let `apt-daily.timer` /
  `apt-daily-upgrade.timer` (unattended-upgrades) compete with initial
  convergence. Disable them in the image, or defer their first run until
  after the first successful Resolve; on slow root media a broad upgrade can
  hold dpkg for longer than 30 minutes.
- **Intel AX101** (PCI 8086:54f0, subsystem 0244) is unsupported by the
  bookworm 6.1 kernel, so discovery selects `IntelAx101BackportsWifi` for it
  ahead of `IntelWifi`. It owns its own `<codename>-backports` source
  (`main non-free-firmware`), installs the backports `linux-image-amd64`
  metapackage and `firmware-iwlwifi` with `-t`, verifies they are backports
  builds, ensures the kernel's initrd and GRUB entry exist, and makes GRUB's
  next boot resolve to that kernel (read from the generated `grub.cfg` and
  `grubenv`: a stale one-shot `grub-reboot` entry is cleared,
  `GRUB_DEFAULT=saved` gets `grub-set-default 0`, and any other pinned default
  is overridden by `/etc/default/grub.d/99-zeropoint-intel-ax101.cfg` with
  `GRUB_DEFAULT=0` plus `update-grub`). Only then does it return
  PENDING_REBOOT; a default it cannot converge is an error. After the reboot it succeeds only on that (or a newer)
  kernel with `iwlwifi` bound, no "No config found"/probe failure and a
  network interface; otherwise it is an error, never another reboot. Intent
  is recorded first, so an interrupted install is finished (`dpkg --configure
  -a`) on retry. Removal keeps the shared kernel, firmware and boot
  configuration in place.
- **Module nodes** inspect immutable, commit-pinned Terraform repositories and
  produce their complete input/output/service subgraphs.
- **Var links** compose modules without coupling them. Storage and library path
  resources can feed any compatible module input.
- **Exposure nodes** publish one machine-qualified local hostname per HTTP
  service through the shared Envoy ingress and mDNS. Each Exposure owns its
  xDS route and cluster (keyed by its node id): it publishes them in Resolve,
  replaces them on edit and clears them on removal, which is pushed to Envoy
  immediately. Services only report discovered data. At startup routes are
  rebuilt from the applied Exposure outputs before the first snapshot; with
  no Exposures Envoy still receives a valid empty snapshot.
- **Docker networks** created by `DockerNetwork` or module nodes carry
  ownership labels naming the owning node. An existing same-name network that
  is unlabelled or owned by another node is
  a conflict, never adopted or removed; removal deletes only owned networks.
- **ShellScript** runs its check and command in their own process group
  (`timeout` seconds, `-1` unlimited). A check that times out or cannot run
  is an error and never triggers the command; a timed-out command leaves no
  descendants and is retry-safe.
- **DirectoryVar** moves record a node-owned marker next to the destination
  before every phase, so a crash at any point resumes and finishes the move;
  a destination that exists without the marker is never overwritten.
- **Tailscale integration nodes** optionally layer named tailnet Services over
  those local Exposures without changing application modules or creating a
  Tailscale device per application.

SQLite is the authoritative store. The runtime does not maintain a second
application-state database alongside the graph.

## Requirements

- Python 3.11+
- Terraform
- Docker
- Envoy for exposed services. The agent serves a valid empty xDS snapshot
  from startup, and `system/envoy` succeeds only when its agent-owned
  container runs and Envoy's admin API reports `LIVE`. Agent shutdown leaves
  Envoy serving. On every startup the agent re-checks nodes that report live
  state (Envoy, hardware): it starts a Resolve for them, or re-queues them in
  the Resolve it recovers, so a stopped, dead or stale container is started
  or replaced instead of a persisted success being trusted. A container named
  `zeropoint-envoy` without the agent's ownership label is reported as a
  conflict and never replaced. Converging Envoy (image pull, container
  create and start, waiting for `LIVE`) shares one operation timeout,
  `timeout` on `system/envoy` (default 3600 seconds, `-1` unlimited; seeded
  from `ZEROPOINT_ENVOY_TIMEOUT`). Each Docker request is allowed exactly
  what is left of it (never docker-py's 60-second default, and never past
  the deadline), and nothing new is sent once it is spent, so slow roots
  converge in the first Resolve. A create or start whose response is lost
  is checked against Docker and retried; the fixed container name prevents
  duplicates. If the timeout expires, the node reports which step timed out
  and what it observed, and a later Resolve continues safely.
- Tailscale is optional; ZeroPoint runs official Tailscale v1.104.7 pinned to
  the multi-arch OCI index
  `tailscale/tailscale@sha256:72c1e19e0aedca96b8533bbb0b4368564410ff20b17e53b804eb6c1f04a31be4`
  when tailnet access is enabled
- Linux utilities used by live hardware operations (`lsblk`, `findmnt`,
  `sfdisk`, `wipefs`, filesystem tools, and `rsync`)

Development commands must run in the repository dev container.

This release supports fresh installs only. State from pre-release agents
(the `data/state.db` graph, unlabelled `zeropoint-network`/module Docker
networks, and other agent-created resources) is not migrated: reset the
device or remove that state before installing.

## Run locally

```bash
zeropoint-agent serve --host 0.0.0.0 --port 2370
```

Every Resolve performs real, idempotent node operations; there is no mock or
dry-run mode. A failed node blocks only its dependents: independent commands
still run, then the Resolve ends `failed`. A failed Resolve is never resumed
or turned successful (its reboot waits stay recorded); the next Resolve
re-runs every unsettled node and reconciles them. `POST /api/reboot` is an
explicit authorization to reboot: the `Reboot` node starts `reboot.target`
directly (logind delay inhibitors cannot hold it), reports PENDING_REBOOT only
once the reboot is scheduled, and succeeds only after the boot ID changes.
There is only ever one Resolve: a reboot request while it is `queued`,
`running` or `waiting` (for example on driver nodes' PENDING_REBOOT) extends
that Resolve's command DAG with the reboot command, which runs while the
reboot-blocked commands stay `waiting`; after the reboot the same Resolve
re-verifies them all. A repeated request in the same boot keeps the pending
one. A `paused` or cancelling Resolve answers 409 (resume or cancel it first).
Graph changes made while a Resolve runs are folded into its plan before it
parks or completes, and a plan refresh never re-runs a command whose desired
definition is unchanged.

Common environment variables include:

| Variable | Purpose |
|---|---|
| `ZEROPOINT_ROOT_PATH` | Agent state root |
| `ZEROPOINT_XDS_PORT` | Envoy xDS listener port |
| `ZEROPOINT_ENVOY_TIMEOUT` | Seconds allowed for converging Envoy when `system/envoy` is first seeded (default 3600, `-1` unlimited) |
| `ZEROPOINT_MDNS_ADVERTISE` | Enable or disable mDNS advertising |

The WebUI shows Resolve status as a thin rail along the bottom of every
tile. Each tile summarizes the node and everything it owns: nodes below it
in the ID path, not nodes it is only linked to. While a Resolve is active
the rail uses its command states; otherwise it uses the nodes' own
statuses. When everything has succeeded the rail is one solid green line.
Otherwise it shows one short segment of the same fixed length for each
state present: red for error, yellow for waiting (reboot pending or
paused), grey for queued, and a sliding marker for running. Segment length
never reflects counts or progress. The rail is described for screen readers
and on hover, and clicking it opens the tile as usual. The WebUI polls the
Resolve every second while one is active and every five seconds otherwise.

## API examples

Install an immutable module and start its GraphRun:

```bash
curl -X POST http://zeropoint-node.local:2370/api/modules \
  -H 'Content-Type: application/json' \
  -d '{
    "module_id": "jellyfin",
    "source": "https://github.com/zeropoint-os/jellyfin.git@<40-character-commit-sha>",
    "overrides": {
      "movies_path": "/storage/media/movies",
      "tv_path": "/storage/media/tv"
    },
    "resolve": true
  }'
```

Link a module input to a canonical graph value:

```bash
curl -X PUT \
  http://zeropoint-node.local:2370/api/links/modules/jellyfin/movies_path \
  -H 'Content-Type: application/json' \
  -d '{"target":"libraries/movies_path"}'
```

Expose an HTTP service at its own hostname:

```bash
curl -X POST http://zeropoint-node.local:2370/api/expose \
  -H 'Content-Type: application/json' \
  -d '{
    "service_id": "modules/jellyfin/main_ports/web",
    "name": "jellyfin"
  }'
```

For a machine named `zeropoint-sahal-velas`, the service is available at
`http://jellyfin-zeropoint-sahal-velas.local/`.

### Optional tailnet access

Publish an existing local Exposure through ordinary Tailscale Serve. The first
publication atomically creates the singleton `system/tailscale` root, allocates
a durable HTTPS port for the child, and starts one GraphRun for enrollment
followed by publication:

```bash
curl -X POST http://zeropoint-node.local:2370/api/tailscale/expose \
  -H 'Content-Type: application/json' \
  -d '{
    "exposure_id": "modules/jellyfin/main_ports/web/exposure_jellyfin"
  }'
```

While human action is needed, GraphRun nodes and Promises return the
nonterminal status `requires_interaction` with a typed `interaction` object.
REST clients can render the standard `url_qr`, `device_code`, or `open_url`
variants and continue polling the same run. Tailscale enrollment uses `url_qr`.
Final node `output` appears only after the Job completes, and interaction links/codes are
cleared on completion, cancellation, or supersession. Enrollment permits up to
32 interrupted Job attempts, enough for repeated ordinary reboots while still
bounding a permanently broken operation.

ZeroPoint never accepts or persists Tailscale auth keys. Each Tailnet Exposure
persists one unique HTTPS port from the bounded `10000-10999` range and is
available as `https://<machine>.<tailnet>.ts.net:<port>/`. Named Tailscale
Services, tags, approvals, TailVIP, HA, and Funnel are not used.

Tailnet access is also enforced locally at the trusted Envoy listener using
Tailscale Serve's verified `Tailscale-User-Login` header. `system/tailscale`
holds an editable global `allowed_users` list and automatically discovers the
enrolled primary owner login. Each Tailnet Exposure can add `allowed_users` and
`denied_users`. Effective access is:

`{primary owner} union ((global allowed union exposure allowed) minus exposure denied)`

The owner is always authorized even if listed in `denied_users`; deny wins for
all other users. Missing or unauthorized identities receive HTTP 403. LAN
routes do not apply this policy and continue stripping all Tailscale identity
headers. Update the global policy with `PUT /api/tailscale/policy` and one app's
policy with `PUT /api/tailscale/expose/policy`; both actions durably invalidate
and reconcile the affected graph routes, including nodes created by earlier
prerelease builds with read-only permissions.

`system/tailscale` is graph-parented to `system/envoy` and consumes Envoy's
resolved container/runtime-generation contract. If Envoy restarts into a new
network namespace—even with the same container ID—the Tailscale runtime is
recreated against that generation while its bind-mounted identity state
survives. Tailscale Serve then shares Envoy's namespace and reaches a dedicated
`127.0.0.1` listener. Public LAN routes remove all Tailscale identity headers;
only the loopback route preserves them, so LAN callers cannot spoof tailnet
identity. The private route rewrites Host/authority to the target Exposure's
canonical local hostname before proxying. Applications continue serving at `/`
and remain unaware of both local and remote addressing.

Inspect the graph-derived accessibility matrix:

```bash
curl http://zeropoint-node.local:2370/api/tailscale/matrix
```

Removing a Tailnet Exposure preserves local access. Deleting `/api/tailscale`
removes remote children before the root runtime while retaining the persistent
device state directory for a later re-enable.

Canonical resources include:

- `/api/graph`
- `/api/graph/operations/{operation_id}`
- `/api/jobs`
- `/api/promises`
- `/api/events`
- `/api/events/stream`
- `/api/modules`
- `/api/links`
- `/api/expose`
- `/api/tailscale`
- `/api/tailscale/matrix`
- `/api/meta`

## Development

```bash
python -m pytest -q
python -m compileall -q src/zeropoint_agent
git diff --check
```

The test suite covers persistence, Promise and Job recovery, produced
subgraphs, module source upgrades, hardware operations, storage,
exposure routing, mDNS behavior, REST resources, and restart semantics.

Tests never execute host-touching nodes. In-process tests pass a fake runner
to `create_app(node_runner=...)`. The WebUI Playwright suite and the release
smoke test serve the agent through `scripts/test-agent.py`, which uses the
same kind of fake runner: graph-only nodes resolve for real, and every other
node reports success without touching the host.

## Release

The package version is declared in `pyproject.toml`. Create a GitHub release
whose tag matches that version, for example `v3.0.2`. The release workflow
validates the runtime, builds the production WebUI and stages it into the
package (`scripts/stage-webui.py`), builds a universal wheel and source
distribution, verifies both ship the WebUI and that the installed wheel serves
it with the graph API (`scripts/verify-release.py`), and publishes the
artifacts with the generated OpenAPI documents. The installed Agent serves the
packaged WebUI at `/`; `ZEROPOINT_WEBUI_DIST` overrides it, and in a source
checkout its own `webui/dist` (found relative to the package, never the working
directory) takes precedence during development.

Stale WebUI bundles cannot ship. The WebUI build writes `build-info.json`: a
fingerprint of its inputs (`webui/build-inputs.json`, including the OpenAPI
schema) and the SHA-256 of every emitted file. `stage-webui.py` refuses a
`webui/dist` built from other sources, `verify-release.py artifacts` checks the
wheel and sdist bundles against the current checkout, and the smoke test checks
the installed Agent serves exactly those files. Bundle files are
content-hashed and `index.html` is served `Cache-Control: no-cache`, so
browsers never keep an old bundle after an upgrade. Rebuild the WebUI after
changing the version or API (`pip install -e .` first in a development
environment, so the generated schema carries the new version).

To reproduce a release build locally:

```bash
(cd webui && npm ci && npm run build)
python scripts/stage-webui.py
python -m build
python scripts/verify-release.py artifacts dist 3.0.2
```

