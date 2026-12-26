"""One read-only observation for the pressure gate. Times are Unix minutes."""
import math
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from queue import Empty, Queue
from threading import Lock, Thread
from time import monotonic, sleep, time
from typing import Optional

from scheduling.pressure.gate import Snapshot, Work

PROC = Path("/proc")
CGROUP = Path("/sys/fs/cgroup")
WINDOW = 0.25
TIMEOUT = 2
_DISK_FLOOR = 1024**3
_in_progress = Lock()


@dataclass(frozen=True)
class Sample:
    observed: int
    active_builds: Optional[int]
    cpu_capacity: Optional[float] = None
    cpu_percent: Optional[int] = None
    memory_percent: Optional[int] = None
    disk_free_bytes: Optional[int] = None
    disk_percent: Optional[int] = None

    @property
    def host_percent(self):
        values = self.cpu_percent, self.memory_percent, self.disk_percent
        return None if None in values else max(values)

    def snapshot(self, *, ci_wait, pending_reviews, running, reserved, claims):
        """Join complete, trusted observations for this minute. Never refresh age."""
        pressure = self.host_percent
        result = Snapshot(self.observed, 100 if pressure is None else pressure,
                          ci_wait, pending_reviews, running, reserved, claims)
        if self.active_builds is not None and self.active_builds != _builds(running):
            raise ValueError("inconsistent running build count")
        return result


def _builds(running):
    if not isinstance(running, tuple) or len(running) > 65536:
        raise ValueError("expected a bounded tuple of running work")
    if not all(isinstance(w, Work) for w in running) or len({w.identity for w in running}) != len(running):
        raise ValueError("expected distinct running work")
    return sum(work.kind == "build" for work in running)


def _read(path, limit=16384):
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("counter too large")
    return data.decode("ascii").removesuffix("\n")


def _number(text):
    if not text.isdecimal() or len(text) > 20:
        raise ValueError("invalid counter")
    return int(text)


def _field(text, key, unit=None):
    for line in text.splitlines():
        fields = line.split()
        if fields and fields[0] == key:
            if len(fields) < 2 or fields[2:] != ([] if unit is None else [unit]):
                break
            return _number(fields[1])
    raise ValueError("missing counter")


def _percent(used, total):
    if total <= 0 or used < 0:
        raise ValueError("invalid utilization")
    return min(100, math.ceil(100 * used / total))


def _groups():
    # Only the unified hierarchy at the standard mount is supported.
    entry = _read(PROC / "self/cgroup")
    if not entry.startswith("0::/") or "\n" in entry:
        raise ValueError("unsupported hierarchy")
    parts = entry[4:].split("/") if entry != "0::/" else []
    if len(parts) > 32 or any(p in ("", ".", "..") for p in parts):
        raise ValueError("invalid group path")
    group = CGROUP
    groups = [group]
    for part in parts:
        group = group / part
        groups.append(group)
    return groups


def _control(group, name):
    try:
        return _read(group / name)
    except FileNotFoundError:
        # A real hierarchy root lacks limit files. A namespace root can
        # itself be limited. Controllers need not be enabled at every level.
        if name.partition(".")[0] not in _read(group / "cgroup.controllers").split():
            return None
        if group == CGROUP:
            try:
                _read(group / "cgroup.type")
            except FileNotFoundError:
                return None
        raise


def _cpu_point():
    allowed = os.sched_getaffinity(0)
    ticks = {}
    for row in _read(PROC / "stat", 1024**2).splitlines():
        if not row.startswith("cpu") or not row[3:4].isdigit():
            continue
        key, *fields = row.split()
        cpu = _number(key[3:])
        if cpu in allowed:
            # guest and guest_nice are already included in user and nice.
            if len(fields) < 8 or cpu in ticks:
                raise ValueError("incomplete CPU counters")
            values = tuple(map(_number, fields[:8]))
            # Linux can reclassify I/O wait as idle between reads.
            ticks[cpu] = values[:3] + values[5:] + (values[3] + values[4],)
    if not allowed or ticks.keys() != allowed:
        raise ValueError("missing allowed CPU")

    limits = {}
    groups = _groups()
    for group in groups:
        limit = _control(group, "cpu.max")
        if limit is None:
            continue
        quota, period = limit.split()
        period = _number(period)
        if not period:
            raise ValueError("invalid CPU period")
        if quota != "max":
            cores = _number(quota) / period
            usage = _field(_read(group / "cpu.stat"), "usage_usec")
            limits[group] = (cores, usage, monotonic())
    return ticks, limits, groups


def _cpu():
    before, limits, groups = _cpu_point()
    sleep(WINDOW)
    after, current, end_groups = _cpu_point()
    if groups != end_groups or before.keys() != after.keys() or limits.keys() != current.keys():
        raise ValueError("CPU constraints changed")
    busy = total = 0
    for cpu, values in after.items():
        delta = [end - start for end, start in zip(values, before[cpu])]
        if min(delta) < 0 or not sum(delta):
            raise ValueError("unreliable CPU delta")
        total += sum(delta)
        busy += sum(delta[:-1])
    percent = _percent(busy, total)
    capacity = len(after)
    for group, (cores, usage, end) in current.items():
        previous, start_usage, start = limits[group]
        if previous != cores:
            raise ValueError("quota changed")
        capacity = min(capacity, cores)
        percent = max(percent, _percent(usage - start_usage, (end - start) * 1e6 * cores))
    return capacity, percent


def _memory():
    info = _read(PROC / "meminfo")
    total = _field(info, "MemTotal:", "kB")
    available = _field(info, "MemAvailable:", "kB")
    percent = _percent(total - available, total)
    for group in _groups():
        limit = _control(group, "memory.max")
        if limit is None:
            continue
        high = _read(group / "memory.high")
        bounds = [_number(bound) for bound in (limit, high) if bound != "max"]
        if bounds:
            size = min(bounds)
            used = _number(_read(group / "memory.current"))
            inactive = _field(_read(group / "memory.stat"), "inactive_file")
            working_set = max(0, used - inactive)
            percent = max(percent, _percent(working_set, size) if size else 100)
    return percent


def _disk(workspace):
    total, _, free = shutil.disk_usage(workspace)
    if total <= 0 or not 0 <= free <= total:
        raise ValueError("invalid free space")
    return free, 100 if free < _DISK_FLOOR else 0


def _try(read, default=None):
    try:
        return read()
    except (OSError, ValueError, AttributeError, NotImplementedError):
        return default


def _collect(workspace, empty, output):
    try:
        capacity, cpu = _try(_cpu, (None, None))
        memory = _try(_memory)
        free, disk = _try(lambda: _disk(workspace), (None, None))
        result = Sample(empty.observed, empty.active_builds, capacity, cpu, memory, free, disk)
    finally:
        _in_progress.release()
    output.put(result)


def sample(workspace, *, running=None):
    """Pass the current complete tuple of running Work if known, otherwise None."""
    workspace = os.fspath(workspace)
    empty = Sample(int(time() // 60), None if running is None else _builds(running))
    if sys.platform != "linux" or not _in_progress.acquire(blocking=False):
        return empty
    # A filesystem query can stall. Never accumulate abandoned threads.
    output = Queue()
    try:
        Thread(target=_collect, args=(workspace, empty, output), daemon=True).start()
    except RuntimeError:
        _in_progress.release()
        return empty
    try:
        return output.get(timeout=TIMEOUT)
    except Empty:
        return empty
