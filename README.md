# potato-mode

Run a command with lower CPU and memory limits to see how it behaves with fewer resources.

**On this page:** [Start here](#start-here) · [Guide](#help-and-reference)

## Start here

Install the Python package using the steps below. Available limits vary by system. It does not change the real CPU clock or emulate another computer.

[Downloads](https://github.com/SeanShaffer88/potato-mode/releases)

Runs a command with lower CPU and memory limits. It does not change the actual processor clock speed or emulate hardware.

`potato-mode` is a dependency-free Python CLI. It runs any command (a game, a benchmark, a test suite) inside artificial hardware limits and emits a machine-readable report (exit code, wall/CPU time, peak RSS, which limits were applied and how), so agents can detect bottlenecks and crashes on low-end hardware without owning one.

## Install

```bash
pip install .
```

or run without installing:

```bash
python -m potato_mode.cli --help
```

## Help and reference

<details>
<summary>Usage and troubleshooting</summary>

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

Report fields: `exit_code`, `timed_out`, `wall_seconds`, `cpu_seconds`, `peak_rss_mb`, `limits` (resource, requested value, enforcement method), `warnings`, and (with `--capture`) `stdout_tail` / `stderr_tail`. Captured output is drained continuously and bounded to the final 64 KiB per stream.

Custom limits must be at least 1. `--profile` cannot be combined with ad-hoc limit flags, and `--timeout` must be greater than zero. If cgroup setup or attachment fails, the runner switches to RLIMIT/duty-cycle fallbacks and records the actual method and warning in the report.

## How limits are enforced (Linux)

- **CPU cores** — `taskset`/sched affinity pins the child to the first N CPUs.
- **RAM** — cgroup v2 `memory.max` when writable (run as root for full effect); otherwise `RLIMIT_AS`.
- **Clock speed** — cgroup v2 `cpu.max` bandwidth quota scaled by `profile MHz / host MHz`; otherwise a duty-cycle throttler (SIGSTOP/SIGCONT, cpulimit-style) on the child process group.

Without root, or when cgroup setup/attachment fails, cgroup limits fall back automatically and the report records the actual method used plus a warning. The RAM fallback uses virtual-address-space `RLIMIT_AS`, not a resident-memory cgroup limit.

## Releases

Releases are driven by version tags. Update both `pyproject.toml` and `potato_mode/__init__.py`, commit the matching version, and push a tag such as `v0.1.2`. The release workflow validates the versions, builds a wheel and source distribution, generates `SHA256SUMS`, checks the distributions with `twine`, and attaches the artifacts to the GitHub release.

## License

MIT

</details>

<details>
<summary>Build, tests and automation</summary>

## Development

```bash
python -m unittest discover -s tests -v
```

</details>
