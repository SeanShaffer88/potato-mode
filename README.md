# potato-mode

Artificially caps CPU cores, clock speeds, and available RAM to replicate lower-spec machines, allowing AI agents to run automated game compatibility and performance tests for bottlenecks or crashes.

`potato-mode` is a dependency-free Python CLI. It runs any command (a game, a benchmark, a test suite) inside artificial hardware limits and emits a machine-readable report (exit code, wall/CPU time, peak RSS, which limits were applied and how), so agents can detect bottlenecks and crashes on low-end hardware without owning one.

## Install

```bash
pip install .
```

or run without installing:

```bash
python -m potato_mode.cli --help
```

## Profiles

Built-in profiles (`potato-mode list`):

| Profile   | Cores | Clock   | RAM   |
|-----------|-------|---------|-------|
| `potato`  | 2     | 1200 MHz | 2 GB  |
| `handheld`| 4    | 1800 MHz | 4 GB  |
| `budget`  | 4     | 2200 MHz | 4 GB  |
| `entry`   | 4     | 3000 MHz | 8 GB  |

Custom profiles via JSON (`POTATO_MODE_PROFILES` env var or `--profiles FILE`):

```json
{
  "toaster": { "cores": 1, "mhz": 800, "ram_mb": 1024, "description": "minimum viable" }
}
```

## Usage

```bash
# Run a game/benchmark under the potato profile, JSON report on stdout
potato-mode run --profile potato --json --capture -- ./my-game --benchmark

# Ad-hoc limits
potato-mode run --cores 2 --mhz 1000 --ram-mb 2048 --json -- ./my-game

# Kill a hung run after 300 s
potato-mode run --profile budget --timeout 300 -- ./my-game

# Preview the limits a profile would apply, without running anything
potato-mode run --profile potato --dry-run
potato-mode run --cores 2 --mhz 1000 --ram-mb 2048 --dry-run --json

# Inspect a profile
potato-mode show handheld --json
```

The process exit code mirrors the child's exit code, so CI and agents can gate on it directly. Human-readable summaries go to stderr; `--json` puts the full report on stdout.

Report fields: `exit_code`, `timed_out`, `wall_seconds`, `cpu_seconds`, `peak_rss_mb`, `limits` (resource, requested value, enforcement method), `warnings`, and (with `--capture`) `stdout_tail` / `stderr_tail`.

## How limits are enforced (Linux)

- **CPU cores** — `taskset`/sched affinity pins the child to the first N CPUs.
- **RAM** — cgroup v2 `memory.max` when writable (run as root for full effect); otherwise `RLIMIT_AS`.
- **Clock speed** — cgroup v2 `cpu.max` bandwidth quota scaled by `profile MHz / host MHz`; otherwise a duty-cycle throttler (SIGSTOP/SIGCONT, cpulimit-style) on the child process group.

Without root, cgroup limits fall back automatically and the report records which method was used.

## Development

```bash
python -m unittest discover -s tests -v
```

## License

MIT
