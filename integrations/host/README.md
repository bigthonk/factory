# Worker host pressure

Run from the repository root with Python 3.9 or newer. The default preview
and tests are synthetic. They need no accounts, services or network.

```sh
python3 -m unittest discover -s examples/replay
python3 -m unittest discover -s scheduling/pressure
python3 -m unittest discover -s integrations/host
python3 -m integrations.host
```

The preview sends a fictional reading with 512 MiB free through the existing
[pressure gate](../../scheduling/pressure/README.md). Expect
`active_builds: null`, `gate_percent: 100`, `reason: host_pressure` and
`next_evaluation: 22`. To replace just the host reading with one **local**
observation, run this on the worker with its own trusted workspace directory.

```sh
python3 -B -m integrations.host --local .
```

Keep local output private. The preview always uses an empty fictional fleet,
zero CI wait, one pending review and one proposed build. The local reading
still reports an unknown build count. Neither command dispatches work.

## Join the existing workflow

Use this with the planner in shadow mode on a single worker host. Keep the
same gate across polls. Supply trusted, complete fleet and queue observations
from the same minute. For example, given the planner's ordered `proposals`
and the gate's tuples of `Work` and claims, a poll looks like this.

```python
from time import time
from integrations.host.sampler import sample

reading = sample(workspace, running=running)
snapshot = reading.snapshot(ci_wait=ci_wait, pending_reviews=pending_reviews,
                            running=running, reserved=reserved, claims=claims)
result = gate.poll(int(time() // 60), snapshot, proposals)
```

- `observed` is the Unix minute at collection start. Use one unchanged
  snapshot per minute. Poll with current time even on reuse. The gate rejects
  future, conflicting and stale observations (over three minutes old by
  default) and owns cooldown and retry timing. Don't mix simulation and wall
  clocks or refresh timestamps on cached readings.
- Only a trusted tuple of distinct running attempts (up to 65,536) supplies
  `active_builds`. Count each `build` once, excluding reservations, claims
  and other kinds. Pass `()` for known empty or omit `running` when unknown.
  No process scan can reliably identify attempts. Counts alone can't replace
  slot identities. Defer scheduling if complete fleet or queue data is
  unavailable. The sample contains no work identifiers, paths, process
  arguments, usernames or environment values.
- `host_percent` is the largest CPU, memory or disk percentage, rounded up.
  An unknown resource makes it `null`. The adapter supplies 100 in that
  case to block builds. Other work still follows normal gate rules. An
  unknown build count never fabricates a running tuple.

## Measurements and limits

- Linux CPU capacity is the number of CPUs in the sampler's affinity mask,
  capped by each visible finite cgroup v2 quota in cores. CPU pressure takes
  the higher of busy time across allowed CPUs (two `/proc/stat` reads about
  250 ms apart, treating idle and I/O wait together as available time)
  and usage over each quota's
  budget for the elapsed interval. This estimates available CPU from
  capacity and utilization. Short bursts and quota period boundaries can
  affect it.
- Memory pressure uses the fraction unavailable from `MemAvailable` and
  `MemTotal`, raised to reflect the estimated working set against each visible
  finite `memory.max` and `memory.high`. Subtract `inactive_file` in
  `memory.stat` from `memory.current`, flooring at zero. This accounts for
  potentially reclaimable cache but cannot guarantee reclaim. Shared
  ancestors include sibling usage.
- Disk free bytes are available to the caller on the workspace filesystem.
  Disk pressure is 100 below a local 1 GiB build-space floor and zero when
  that space is available. This lets a mostly full volume with ample free
  bytes pass cooldown. The floor cannot predict build size or account for
  every filesystem quota. Supply a string or path-like workspace argument.
- Run in the worker's own affinity and cgroup context. The sampler assumes
  standard procfs and a unified hierarchy rooted at `/sys/fs/cgroup`.
  It checks the visible root and up to 32 path components, including
  limits shared with siblings. Hidden ancestors and nonstandard mounts
  cannot be reliably detected. Legacy and hybrid memberships, inaccessible
  or malformed required counters and unsupported platforms yield unknown
  fields. No elevated access or fallback to process inspection is needed.
- One read-only probe per process at a time. Reads are capped at 16 KiB
  per counter file (1 MiB for CPU ticks). The caller waits up to two
  seconds for the probe. A blocked filesystem call can outlive that wait
  in a daemon thread. Timeout or an overlapping call yields unknown
  resource fields until the probe returns. There is no polling service.
