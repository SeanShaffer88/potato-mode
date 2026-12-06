from __future__ import annotations

import os
import resource
import signal
import subprocess
import sys
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from threading import Lock, Thread
from typing import BinaryIO, Deque, Dict, List, Optional, Sequence

from potato_mode.limiter import (
    AppliedLimit,
    CgroupSession,
    DutyCycleThrottler,
    apply_rlimit_as,
    cpu_max_quota,
    duty_fraction,
    host_cpu_count,
    host_mhz,
    pick_cpus,
    rlimit_as_preexec,
    run_with_affinity,
    taskset_available,
)
from potato_mode.profiles import Profile

CAPTURE_TAIL_BYTES = 64 * 1024
CAPTURE_READ_BYTES = 64 * 1024


class _TailBuffer:
    def __init__(self, limit: int):
        self._limit = limit
        self._chunks: Deque[bytes] = deque()
        self._size = 0
        self._lock = Lock()

    def append(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self._lock:
            if len(chunk) >= self._limit:
                self._chunks.clear()
                self._chunks.append(chunk[-self._limit:])
                self._size = self._limit
                return
            self._chunks.append(chunk)
            self._size += len(chunk)
            while self._size > self._limit:
                removed = self._chunks.popleft()
                self._size -= len(removed)

    def getvalue(self) -> bytes:
        with self._lock:
            return b"".join(self._chunks)


def _drain_pipe(stream: BinaryIO, buffer: _TailBuffer) -> None:
    try:
        while True:
            chunk = stream.read(CAPTURE_READ_BYTES)
            if not chunk:
                return
            buffer.append(chunk)
    finally:
        stream.close()


@dataclass
class RunReport:
    profile: str
    command: List[str]
    exit_code: Optional[int]
    timed_out: bool
    wall_seconds: float
    cpu_seconds: float
    peak_rss_mb: float
    limits: List[AppliedLimit] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    stdout_tail: str = ""
    stderr_tail: str = ""
    dry_run: bool = False

    def to_dict(self) -> dict:
        return {
            "profile": self.profile,
            "command": self.command,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "wall_seconds": round(self.wall_seconds, 3),
            "cpu_seconds": round(self.cpu_seconds, 3),
            "peak_rss_mb": round(self.peak_rss_mb, 1),
            "limits": [limit.to_dict() for limit in self.limits],
            "warnings": list(self.warnings),
            "stdout_tail": self.stdout_tail,
            "stderr_tail": self.stderr_tail,
            "dry_run": self.dry_run,
        }


@dataclass
class LimitPlan:
    cores: int
    cpus: List[int]
    fraction: float
    use_cgroup: bool
    ram_method: str
    clock_method: str
    preexec: Optional[object]
    limits: List[AppliedLimit]
    warnings: List[str]


def _plan_limits(profile: Profile) -> LimitPlan:
    warnings: List[str] = []

    host_cpus = host_cpu_count()
    host_clock = host_mhz()

    cores = min(profile.cores, host_cpus)
    if profile.cores > host_cpus:
        warnings.append(
            f"requested {profile.cores} cores but host has {host_cpus}; clamped to {cores}"
        )
    cpus = pick_cpus(cores)

    fraction = duty_fraction(profile.mhz, host_clock)
    if host_clock is None:
        warnings.append("host clock speed unknown; clock cap applied as duty-cycle fraction of wall time only")
    elif profile.mhz >= host_clock:
        warnings.append(
            f"requested {profile.mhz} MHz >= host {host_clock:.0f} MHz; no clock cap applied"
        )

    use_cgroup = CgroupSession.probe()
    if use_cgroup:
        ram_method = "cgroup memory.max"
        clock_method = "cgroup cpu.max"
    else:
        ram_method = "rlimit RLIMIT_AS"
        clock_method = "duty-cycle SIGSTOP/SIGCONT"
        warnings.append("cgroup v2 not writable (need root); using RLIMIT_AS and duty-cycle fallbacks")

    preexec = None
    if not use_cgroup:
        preexec = rlimit_as_preexec(profile.ram_mb * 1024 * 1024)

    limits = [
        AppliedLimit("cpu_cores", f"{profile.cores} cores", "taskset/affinity",
                     f"pinned to CPUs {cpus}"),
        AppliedLimit("ram", f"{profile.ram_mb} MB", ram_method),
        AppliedLimit("cpu_clock", f"{profile.mhz} MHz", clock_method,
                     f"duty fraction {fraction:.3f} of host"
                     if fraction < 1.0 else "host speed sufficient"),
    ]
    return LimitPlan(
        cores=cores,
        cpus=cpus,
        fraction=fraction,
        use_cgroup=use_cgroup,
        ram_method=ram_method,
        clock_method=clock_method,
        preexec=preexec,
        limits=limits,
        warnings=warnings,
    )


def _set_limit_method(
    plan: LimitPlan,
    resource_name: str,
    method: str,
    detail: str = "",
) -> None:
    for index, limit in enumerate(plan.limits):
        if limit.resource == resource_name:
            plan.limits[index] = AppliedLimit(
                resource=resource_name,
                requested=limit.requested,
                method=method,
                detail=detail,
            )
            return


def _use_fallback_limits(plan: LimitPlan, profile: Profile, reason: str) -> None:
    plan.use_cgroup = False
    plan.ram_method = "rlimit RLIMIT_AS"
    plan.clock_method = "duty-cycle SIGSTOP/SIGCONT"
    plan.preexec = rlimit_as_preexec(profile.ram_mb * 1024 * 1024)
    _set_limit_method(plan, "ram", plan.ram_method)
    _set_limit_method(
        plan,
        "cpu_clock",
        plan.clock_method,
        f"duty fraction {plan.fraction:.3f} of host"
        if plan.fraction < 1.0 else "host speed sufficient",
    )
    plan.warnings.append(reason)


def _rusage_snapshot() -> tuple:
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime, usage.ru_maxrss


def _rss_mb(value: float) -> float:
    # Linux and most BSDs report KiB; macOS reports bytes.
    divisor = 1024.0 * 1024.0 if sys.platform == "darwin" else 1024.0
    return max(0.0, value) / divisor


def _wait_for_process(
    proc: subprocess.Popen,
    timeout: Optional[float],
) -> Optional[object]:
    wait4 = getattr(os, "wait4", None)
    if wait4 is None or timeout is not None:
        proc.wait(timeout=timeout)
        return None

    try:
        _, status, usage = wait4(proc.pid, 0)
    except (ChildProcessError, OSError):
        proc.wait(timeout=timeout)
        return None

    waitstatus_to_exitcode = getattr(os, "waitstatus_to_exitcode", None)
    if waitstatus_to_exitcode is not None:
        proc.returncode = waitstatus_to_exitcode(status)
    elif os.WIFEXITED(status):
        proc.returncode = os.WEXITSTATUS(status)
    elif os.WIFSIGNALED(status):
        proc.returncode = -os.WTERMSIG(status)
    else:
        proc.returncode = status
    return usage


def run_under_profile(
    profile: Profile,
    command: Sequence[str],
    timeout: Optional[float] = None,
    capture: bool = False,
    cwd: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    dry_run: bool = False,
) -> RunReport:
    profile.validate()
    command = [str(part) for part in command]
    if not command and not dry_run:
        raise ValueError("no command provided")

    plan = _plan_limits(profile)

    if dry_run:
        return RunReport(
            profile=profile.name,
            command=command,
            exit_code=None,
            timed_out=False,
            wall_seconds=0.0,
            cpu_seconds=0.0,
            peak_rss_mb=0.0,
            limits=plan.limits,
            warnings=plan.warnings,
            dry_run=True,
        )

    tag = uuid.uuid4().hex[:8]
    cgroup = None
    if plan.use_cgroup:
        try:
            cgroup = CgroupSession.try_create(tag)
        except OSError:
            cgroup = None
    if plan.use_cgroup and cgroup is None:
        _use_fallback_limits(
            plan,
            profile,
            "cgroup setup failed; using RLIMIT_AS and duty-cycle fallbacks",
        )
    elif cgroup is not None:
        try:
            cgroup.set_memory_max(profile.ram_mb)
        except OSError:
            plan.ram_method = "rlimit RLIMIT_AS"
            plan.preexec = rlimit_as_preexec(profile.ram_mb * 1024 * 1024)
            _set_limit_method(plan, "ram", plan.ram_method)
            plan.warnings.append(
                "cgroup memory.max unavailable; using RLIMIT_AS fallback"
            )
        if plan.fraction < 1.0:
            try:
                cgroup.set_cpu_max(cpu_max_quota(plan.fraction, plan.cores))
            except OSError:
                plan.clock_method = "duty-cycle SIGSTOP/SIGCONT"
                _set_limit_method(
                    plan,
                    "cpu_clock",
                    plan.clock_method,
                    f"duty fraction {plan.fraction:.3f} of host",
                )
                plan.warnings.append(
                    "cgroup cpu.max unavailable; using duty-cycle fallback"
                )

    argv = run_with_affinity(command, plan.cpus)
    stdout = subprocess.PIPE if capture else None
    stderr = subprocess.PIPE if capture else None

    before = _rusage_snapshot()
    start = time.monotonic()
    try:
        proc = subprocess.Popen(
            argv,
            preexec_fn=plan.preexec,
            start_new_session=True,
            cwd=cwd,
            env=env,
            stdout=stdout,
            stderr=stderr,
        )
    except Exception:
        if cgroup is not None:
            cgroup.close()
        raise

    if cgroup is not None and not cgroup.attach(proc.pid):
        cleanup_ok = cgroup.close()
        cgroup = None
        _use_fallback_limits(
            plan,
            profile,
            "cgroup attachment failed; using RLIMIT_AS and duty-cycle fallbacks",
        )
        if not cleanup_ok:
            plan.warnings.append(
                "cgroup cleanup incomplete after attachment failure"
            )
        if not apply_rlimit_as(proc.pid, profile.ram_mb * 1024 * 1024):
            _set_limit_method(plan, "ram", "unavailable")
            plan.warnings.append(
                "could not apply RLIMIT_AS to the running child after cgroup attachment failed"
            )

    if not taskset_available():
        try:
            os.sched_setaffinity(proc.pid, set(plan.cpus))
        except (AttributeError, OSError) as exc:
            plan.warnings.append(f"could not pin child to {len(plan.cpus)} cores: {exc}")

    stdout_buffer = _TailBuffer(CAPTURE_TAIL_BYTES)
    stderr_buffer = _TailBuffer(CAPTURE_TAIL_BYTES)
    capture_threads: List[Thread] = []
    if capture:
        for stream, buffer, name in (
            (proc.stdout, stdout_buffer, "potato-mode-stdout"),
            (proc.stderr, stderr_buffer, "potato-mode-stderr"),
        ):
            if stream is not None:
                reader = Thread(
                    target=_drain_pipe,
                    args=(stream, buffer),
                    daemon=True,
                    name=name,
                )
                reader.start()
                capture_threads.append(reader)

    throttler: Optional[DutyCycleThrottler] = None
    if plan.fraction < 1.0 and (cgroup is None or plan.clock_method != "cgroup cpu.max"):
        throttler = DutyCycleThrottler(proc.pid, plan.fraction)
        throttler.start()

    timed_out = False
    child_usage = None
    try:
        child_usage = _wait_for_process(proc, timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()
        child_usage = _wait_for_process(proc, None)
    finally:
        if throttler is not None:
            throttler.halt()
            throttler.join(timeout=2)
        for reader in capture_threads:
            reader.join(timeout=2)
            if reader.is_alive():
                plan.warnings.append(
                    "output capture stream did not close after the child exited"
                )
        if cgroup is not None and not cgroup.close():
            plan.warnings.append(
                "cgroup cleanup incomplete; descendant processes may still be attached"
            )

    wall = time.monotonic() - start
    after = _rusage_snapshot()
    if child_usage is not None:
        cpu_seconds = max(
            0.0,
            float(child_usage.ru_utime) + float(child_usage.ru_stime),
        )
        peak_rss_mb = _rss_mb(float(child_usage.ru_maxrss))
    else:
        cpu_seconds = max(0.0, after[0] - before[0])
        peak_rss_mb = _rss_mb(after[1])

    stdout_tail = stdout_buffer.getvalue().decode("utf-8", errors="replace")
    stderr_tail = stderr_buffer.getvalue().decode("utf-8", errors="replace")

    return RunReport(
        profile=profile.name,
        command=command,
        exit_code=proc.returncode,
        timed_out=timed_out,
        wall_seconds=wall,
        cpu_seconds=cpu_seconds,
        peak_rss_mb=peak_rss_mb,
        limits=plan.limits,
        warnings=plan.warnings,
        stdout_tail=stdout_tail,
        stderr_tail=stderr_tail,
    )
