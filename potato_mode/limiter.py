from __future__ import annotations

import os
import resource
import shutil
import signal
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Set

CGROUP_ROOT = Path("/sys/fs/cgroup")
CGROUP_PREFIX = "potato-mode"
MIB = 1024 * 1024
PERIOD_US = 100_000


def host_cpu_count() -> int:
    return os.cpu_count() or 1


def host_mhz() -> Optional[float]:
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.lower().startswith("cpu mhz"):
                return float(line.split(":", 1)[1].strip())
    except OSError:
        pass
    return None


def current_affinity() -> Set[int]:
    try:
        return set(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        return set(range(host_cpu_count()))


def pick_cpus(n: int) -> List[int]:
    available = sorted(current_affinity())
    return available[: max(1, min(n, len(available)))]


def duty_fraction(mhz: int, host: Optional[float]) -> float:
    if host is None or host <= 0 or mhz >= host:
        return 1.0
    return max(0.01, min(1.0, mhz / host))


def cpu_max_quota(fraction: float, cores: int) -> int:
    return max(1, int(PERIOD_US * fraction * cores))


@dataclass
class AppliedLimit:
    resource: str
    requested: str
    method: str
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "resource": self.resource,
            "requested": self.requested,
            "method": self.method,
            "detail": self.detail,
        }


class DutyCycleThrottler(threading.Thread):
    def __init__(self, pgid: int, fraction: float, hz: int = 20):
        super().__init__(daemon=True, name="potato-mode-throttle")
        self.pgid = pgid
        self.fraction = fraction
        self.period = 1.0 / hz
        self._halt = threading.Event()

    def halt(self) -> None:
        self._halt.set()

    def run(self) -> None:
        run_for = self.period * self.fraction
        idle_for = self.period - run_for
        while not self._halt.is_set():
            try:
                os.killpg(self.pgid, signal.SIGCONT)
            except (ProcessLookupError, PermissionError):
                return
            if run_for > 0:
                self._halt.wait(run_for)
            if self._halt.is_set():
                break
            try:
                os.killpg(self.pgid, signal.SIGSTOP)
            except (ProcessLookupError, PermissionError):
                return
            if idle_for > 0:
                self._halt.wait(idle_for)


class CgroupSession:
    def __init__(self, path: Path):
        self.path = path
        self.attached = False
        self.attach_error: Optional[OSError] = None

    @classmethod
    def probe(cls) -> bool:
        if not CGROUP_ROOT.is_dir():
            return False
        try:
            controllers = (CGROUP_ROOT / "cgroup.controllers").read_text()
        except OSError:
            return False
        if "memory" not in controllers or "cpu" not in controllers:
            return False
        return os.access(CGROUP_ROOT, os.W_OK)

    @classmethod
    def try_create(cls, tag: str) -> Optional["CgroupSession"]:
        if not CGROUP_ROOT.is_dir():
            return None
        try:
            controllers = (CGROUP_ROOT / "cgroup.controllers").read_text()
        except OSError:
            return None
        if "memory" not in controllers or "cpu" not in controllers:
            return None

        path = CGROUP_ROOT / f"{CGROUP_PREFIX}-{tag}"
        created = False
        try:
            path.mkdir(exist_ok=False)
            created = True
            (CGROUP_ROOT / "cgroup.subtree_control").write_text("+cpu +memory")
        except OSError:
            if created:
                try:
                    path.rmdir()
                except OSError:
                    pass
            return None
        return cls(path)

    def _write(self, name: str, value: str) -> None:
        (self.path / name).write_text(value)

    def set_memory_max(self, ram_mb: int) -> None:
        self._write("memory.max", str(ram_mb * MIB))
        try:
            self._write("memory.swap.max", "0")
        except OSError:
            pass

    def set_cpu_max(self, quota_us: int) -> None:
        self._write("cpu.max", f"{quota_us} {PERIOD_US}")

    def attach(self, pid: int) -> bool:
        try:
            self._write("cgroup.procs", str(pid))
            self.attached = True
            self.attach_error = None
            return True
        except OSError as exc:
            self.attach_error = exc
            return False

    def close(self) -> bool:
        try:
            self.path.rmdir()
            return True
        except FileNotFoundError:
            return True
        except OSError:
            return False


def rlimit_as_preexec(ram_bytes: int):
    def _apply() -> None:
        resource.setrlimit(resource.RLIMIT_AS, (ram_bytes, ram_bytes))
    return _apply


def apply_rlimit_as(pid: int, ram_bytes: int) -> bool:
    prlimit = getattr(resource, "prlimit", None)
    if prlimit is None:
        return False
    try:
        prlimit(pid, resource.RLIMIT_AS, (ram_bytes, ram_bytes))
    except (OSError, ValueError):
        return False
    return True


def taskset_available() -> bool:
    return shutil.which("taskset") is not None


def run_with_affinity(command: List[str], cpus: List[int]) -> List[str]:
    if taskset_available():
        mask = ",".join(str(c) for c in cpus)
        return ["taskset", "-c", mask, *command]
    return command
