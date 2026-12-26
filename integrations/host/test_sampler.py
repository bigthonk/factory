"""Synthetic Linux counter recordings. Never inspect the test machine."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import patch

from integrations.host import sampler
from integrations.host.__main__ import preview
from scheduling.pressure.gate import Gate, Policy, Work


GIB = 1024**3
BUILD = Work("orchard", "index", "blue", "build")
LIGHT = Work("grove", "guide", "green", "light")


class HostTest(unittest.TestCase):
    def replace(self, target, name, value):
        change = patch.object(target, name, value, create=True)
        change.start()
        self.addCleanup(change.stop)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        home = patch.dict(os.environ, HOME=temp.name)
        home.start()
        self.addCleanup(home.stop)
        self.proc = self.root / "proc"
        (self.proc / "self").mkdir(parents=True)
        self.groups = self.root / "groups"
        self.groups.mkdir()
        self.replace(sampler, "PROC", self.proc)
        self.replace(sampler, "CGROUP", self.groups)
        self.replace(sampler.sys, "platform", "linux")
        self.replace(sampler.os, "sched_getaffinity", lambda pid: {0, 1})
        self.replace(sampler.shutil, "disk_usage", lambda workspace: self.disk[Path(workspace)])
        self.disk = {self.root: (10 * GIB, 4 * GIB, 6 * GIB)}
        self.replace(sampler, "time", lambda: 1201)
        self.replace(sampler, "monotonic", lambda: self.clock)
        self.replace(sampler, "sleep", self.advance)
        self.clock = 10
        self.after = {}
        (self.proc / "self/cgroup").write_text("0::/\n")
        (self.groups / "cgroup.controllers").write_text("cpu memory\n")
        (self.proc / "meminfo").write_text("MemTotal: 1000 kB\nMemAvailable: 700 kB\n")
        (self.proc / "stat").write_text(
            "cpu0 10 0 0 90 0 0 0 0 0 0\ncpu1 10 0 0 90 0 0 0 0 0 0\n")
        self.after[self.proc / "stat"] = (
            "cpu0 15 0 0 100 10 0 0 0 5 0\ncpu1 15 0 0 100 10 0 0 0 5 0\n")

    def advance(self, seconds):
        self.clock += seconds
        for path, data in self.after.items():
            path.write_text(data)

    def group(self, path, quota="max", memory="max", high="max", used=0, usage=0, inactive=0):
        group = self.groups / path
        group.mkdir(exist_ok=True)
        (group / "cpu.max").write_text(f"{quota} 100000\n")
        (group / "cpu.stat").write_text("usage_usec 1000\n")
        self.after[group / "cpu.stat"] = f"usage_usec {1000 + usage}\n"
        (group / "memory.max").write_text(f"{memory}\n")
        (group / "memory.high").write_text(f"{high}\n")
        (group / "memory.current").write_text(f"{used}\n")
        (group / "memory.stat").write_text(f"inactive_file {inactive}\n")
        return group

    def reason(self, reading, now=20):
        return preview(reading, now)["synthetic_fleet_preview"]["reason"]

    def test_idle_and_iowait_are_available_guest_is_not_double_counted(self):
        reading = sampler.sample(self.root)
        self.assertEqual(reading, sampler.Sample(20, None, 2, 20, 30, 6 * GIB, 0))
        self.assertEqual(self.reason(reading), "admitted")
        self.assertEqual(self.reason(reading, 24), "stale_sample")
        self.assertEqual(self.reason(reading, 19), "future_sample")

    def test_affinity_saturation(self):
        self.replace(sampler.os, "sched_getaffinity", lambda pid: {1})
        self.after[self.proc / "stat"] = (
            "cpu0 10 0 0 115 0 0 0 0\ncpu1 35 0 0 90 0 0 0 0\n")
        reading = sampler.sample(self.root)
        self.assertEqual((reading.cpu_capacity, reading.cpu_percent), (1, 100))
        self.assertEqual(self.reason(reading), "host_pressure")

    def test_iowait_can_shift_to_idle(self):
        self.replace(sampler.os, "sched_getaffinity", lambda pid: {0})
        (self.proc / "stat").write_text("cpu0 10 0 0 90 10 0 0 0\n")
        self.after[self.proc / "stat"] = "cpu0 15 0 0 115 5 0 0 0\n"
        self.assertEqual(sampler.sample(self.root).cpu_percent, 20)

    def test_low_disk_absolute_floor_even_on_small_volume(self):
        self.disk[self.root] = (GIB, GIB // 2, GIB // 2)
        reading = sampler.sample(self.root)
        self.assertEqual(reading.disk_free_bytes, GIB // 2)
        self.assertEqual(reading.disk_percent, 100)
        self.assertEqual(self.reason(reading), "host_pressure")

    def test_ample_free_space_allows_cooldown_after_cpu_spike(self):
        self.disk[self.root] = (1000 * GIB, 700 * GIB, 300 * GIB)
        gate = Gate(Policy(cap=5))
        self.replace(sampler.os, "sched_getaffinity", lambda pid: {0})
        for minute, expected in ((20, "host_pressure"), (22, "cooldown"),
                                 (24, "cooldown"), (26, "admitted")):
            self.replace(sampler, "time", lambda: minute * 60)
            (self.proc / "stat").write_text("cpu0 10 0 0 90 0 0 0 0\n")
            busy = 25 if minute == 20 else 0
            self.after[self.proc / "stat"] = f"cpu0 {10 + busy} 0 0 {115 - busy} 0 0 0 0\n"
            reading = sampler.sample(self.root, running=())
            self.assertEqual(reading.disk_percent, 0)
            snapshot = reading.snapshot(ci_wait=0, pending_reviews=0, running=(),
                                        reserved=(), claims=())
            self.assertEqual(gate.poll(minute, snapshot, (BUILD,)).decisions[0].reason, expected)

    def test_host_memory(self):
        (self.proc / "meminfo").write_text("MemTotal: 1000 kB\nMemAvailable: 100 kB\n")
        reading = sampler.sample(self.root)
        self.assertEqual(reading.memory_percent, 90)
        self.assertEqual(self.reason(reading), "host_pressure")

    def test_parent_quota_and_shared_usage_with_unlimited_child(self):
        (self.proc / "self/cgroup").write_text("0::/batch/work\n")
        self.group("batch", quota=50000, usage=120000, memory=1000, used=890)
        self.group("batch/work")
        reading = sampler.sample(self.root)
        self.assertEqual(reading.cpu_capacity, 0.5)
        self.assertEqual(reading.cpu_percent, 96)
        self.assertEqual(reading.memory_percent, 89)
        self.assertEqual(self.reason(reading), "host_pressure")

    def test_namespace_root_and_memory_high(self):
        self.group("", quota=100000, usage=50000, memory=2000, high=1000, used=950)
        reading = sampler.sample(self.root)
        self.assertEqual(reading.cpu_capacity, 1)
        self.assertEqual(reading.memory_percent, 95)
        self.assertEqual(self.reason(reading), "host_pressure")

    def test_inactive_files_do_not_latch_memory_pressure(self):
        group = self.group("", memory=8 * GIB, used=15 * GIB // 2, inactive=6 * GIB)
        reading = sampler.sample(self.root)
        self.assertEqual(reading.memory_percent, 30)  # host exceeds estimated working set
        self.assertEqual(self.reason(reading), "admitted")
        (group / "memory.stat").unlink()
        self.assertIsNone(sampler.sample(self.root).memory_percent)

    def test_disabled_leaf_controller_still_observes_parent(self):
        (self.proc / "self/cgroup").write_text("0::/batch/work\n")
        self.group("batch", quota=50000, usage=125000)
        group = self.group("batch/work")
        (group / "cpu.max").unlink()
        (group / "cgroup.controllers").write_text("memory\n")
        self.assertEqual(sampler.sample(self.root).cpu_percent, 100)

    def test_unsupported_cgroup_or_unsafe_path_never_assumes_host_limits(self):
        for membership in ("1:cpu:/batch", "0::/../batch", "0::/unavailable", "0::/" + "a/" * 33):
            with self.subTest(membership=membership):
                (self.proc / "self/cgroup").write_text(membership)
                reading = sampler.sample(self.root)
                self.assertIsNone(reading.cpu_percent)
                self.assertIsNone(reading.memory_percent)
                self.assertEqual(reading.disk_percent, 0)
                self.assertEqual(self.reason(reading), "host_pressure")

    def test_malformed_limit_and_missing_usage_are_unknown(self):
        group = self.group("", quota="invalid", memory=1000)
        (group / "memory.current").unlink()
        reading = sampler.sample(self.root)
        self.assertIsNone(reading.cpu_percent)
        self.assertIsNone(reading.memory_percent)
        self.assertIsNone(reading.host_percent)

    def test_missing_permissions_and_no_sensitive_output(self):
        read = sampler._read

        def denied(path, *args):
            if Path(path).name == "stat":
                raise PermissionError("synthetic detail")
            return read(path, *args)

        self.replace(sampler, "_read", denied)
        self.replace(sampler.shutil, "disk_usage", denied)
        reading = sampler.sample(self.root / "stat")
        self.assertIsNone(reading.disk_free_bytes)
        self.assertIsNone(reading.cpu_percent)
        self.assertEqual(reading.memory_percent, 30)
        report = preview(reading, 20)
        self.assertIsNone(report["sample"]["host_percent"])
        self.assertEqual(report["synthetic_fleet_preview"]["gate_percent"], 100)
        for value in ("synthetic detail", str(self.root), "orchard", "blue"):
            self.assertNotIn(value, json.dumps(report))

    def test_missing_memory_and_reset_cpu(self):
        (self.proc / "meminfo").write_text("MemTotal: 1000 kB\n")
        self.after[self.proc / "stat"] = (
            "cpu0 5 0 0 120 0 0 0 0\ncpu1 15 0 0 110 0 0 0 0\n")
        reading = sampler.sample(self.root)
        self.assertIsNone(reading.memory_percent)
        self.assertIsNone(reading.cpu_percent)
        self.assertEqual(self.reason(reading), "host_pressure")

    def test_unsupported_platform_does_not_probe(self):
        self.replace(sampler.sys, "platform", "unsupported")
        self.replace(sampler, "_read", lambda *args: self.fail("unexpected read"))
        reading = sampler.sample(self.root, running=())
        self.assertEqual(reading, sampler.Sample(20, 0))
        self.assertEqual(self.reason(reading), "host_pressure")

    def test_known_builds_and_complete_work_preserved(self):
        running = (BUILD, LIGHT)
        reading = sampler.sample(self.root, running=running)
        self.assertEqual(reading.active_builds, 1)
        snapshot = reading.snapshot(ci_wait=1, pending_reviews=2, running=running,
                                    reserved=(BUILD,), claims=(LIGHT.identity,))
        self.assertEqual(snapshot.running, running)
        self.assertEqual(snapshot.claims, (LIGHT.identity,))
        decision = Gate(Policy(cap=5)).poll(20, snapshot, (BUILD,)).decisions[0]
        self.assertEqual(decision.reason, "already_occupied")
        with self.assertRaises(ValueError):
            reading.snapshot(ci_wait=0, pending_reviews=0, running=(), reserved=(), claims=())
        with self.assertRaises(ValueError):
            sampler.sample(self.root, running=(BUILD, BUILD))

    def test_oversize_counter(self):
        (self.proc / "meminfo").write_text("MemTotal: 1 kB\nMemAvailable: 1 kB\n" + " " * 16384)
        self.assertIsNone(sampler.sample(self.root).memory_percent)

    def test_invalid_workspace_rejected_before_probe(self):
        with self.assertRaises(TypeError):
            sampler.sample(None)
        self.assertEqual(self.clock, 10)

    def test_stalled_disk_returns_unknown_and_prevents_overlapping_probes(self):
        entered, release = Event(), Event()

        def stalled(workspace):
            entered.set()
            release.wait(2)
            return self.disk[Path(workspace)]

        self.replace(sampler.shutil, "disk_usage", stalled)
        self.replace(sampler, "TIMEOUT", 0.05)
        try:
            self.assertEqual(sampler.sample(self.root), sampler.Sample(20, None))
            self.assertTrue(entered.wait(1))
            self.assertEqual(sampler.sample(self.root), sampler.Sample(20, None))
        finally:
            release.set()
            with sampler._in_progress:
                pass
