from __future__ import annotations

import os
import resource
import signal
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

from potato_mode.limiter import (
    AppliedLimit,
    CgroupSession,
    DutyCycleThrottler,
    cpu_max_quota,
    duty_fraction,
    host_cpu_count,
    host_mhz,
    pick_cpus,
    rlimit_as_preexec,
    run_with_affinity,
)
from potato_mode.profiles import Profile

CAPTURE_TAIL_BYTES = 64 * 1024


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


def _rusage_snapshot() -> tuple:
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime, usage.ru_maxrss


def run_under_profile(
    profile: Profile,
    command: Sequence[str],
    timeout: Optional[float] = None,
    capture: bool = False,
    cwd: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    dry_run: bool = False,
) -> RunReport:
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
    cgroup = CgroupSession.try_create(tag) if plan.use_cgroup else None
    if cgroup is not None:
        try:
            cgroup.set_memory_max(profile.ram_mb)
        except OSError:
            plan.ram_method = "unavailable"
            plan.preexec = rlimit_as_preexec(profile.ram_mb * 1024 * 1024)
            plan.limits[1] = AppliedLimit("ram", f"{profile.ram_mb} MB", plan.ram_method)
        if plan.fraction < 1.0:
            try:
                cgroup.set_cpu_max(cpu_max_quota(plan.fraction, plan.cores))
            except OSError:
                plan.clock_method = "unavailable"
                plan.limits[2] = AppliedLimit("cpu_clock", f"{profile.mhz} MHz", plan.clock_method)

    argv = run_with_affinity(command, plan.cpus)
    stdout = subprocess.PIPE if capture else None
    stderr = subprocess.PIPE if capture else None

    before = _rusage_snapshot()
    start = time.monotonic()
    proc = subprocess.Popen(
        argv,
        preexec_fn=plan.preexec,
        start_new_session=True,
        cwd=cwd,
        env=env,
        stdout=stdout,
        stderr=stderr,
    )

    if cgroup is not None:
        cgroup.attach(proc.pid)
    else:
        try:
            os.sched_setaffinity(proc.pid, set(plan.cpus))
        except (AttributeError, OSError) as exc:
            plan.warnings.append(f"could not pin child to {len(plan.cpus)} cores: {exc}")

    throttler: Optional[DutyCycleThrottler] = None
    if plan.fraction < 1.0 and (cgroup is None or plan.clock_method != "cgroup cpu.max"):
        throttler = DutyCycleThrottler(proc.pid, plan.fraction)
        throttler.start()

    timed_out = False
    out = err = b""
    try:
        if capture:
            out, err = proc.communicate(timeout=timeout)
        else:
            proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()
        if capture:
            out, err = proc.communicate()
        else:
            proc.wait()
    finally:
        if throttler is not None:
            throttler.halt()
            throttler.join(timeout=2)
        if cgroup is not None:
            cgroup.close()

    wall = time.monotonic() - start
    after = _rusage_snapshot()

    stdout_tail = out[-CAPTURE_TAIL_BYTES:].decode("utf-8", errors="replace")
    stderr_tail = err[-CAPTURE_TAIL_BYTES:].decode("utf-8", errors="replace")

    return RunReport(
        profile=profile.name,
        command=command,
        exit_code=proc.returncode,
        timed_out=timed_out,
        wall_seconds=wall,
        cpu_seconds=max(0.0, after[0] - before[0]),
        peak_rss_mb=max(0.0, after[1]) / 1024.0,
        limits=plan.limits,
        warnings=plan.warnings,
        stdout_tail=stdout_tail,
        stderr_tail=stderr_tail,
    )
