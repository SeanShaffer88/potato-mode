from __future__ import annotations

import argparse
import json
import sys
from typing import List, Optional

from potato_mode import __version__
from potato_mode.profiles import Profile, get_profile, load_profiles
from potato_mode.runner import run_under_profile


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="potato-mode",
        description="Cap CPU cores, clock speed, and RAM to simulate low-spec hardware, "
                    "then run a command (e.g. a game or benchmark) under those limits.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--profiles",
        metavar="FILE",
        help="JSON file with custom profiles (or set POTATO_MODE_PROFILES).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="List available hardware profiles")

    show = sub.add_parser("show", help="Show one profile")
    show.add_argument("name")
    show.add_argument("--json", action="store_true", help="Emit JSON")

    run = sub.add_parser("run", help="Run a command under a simulated low-spec profile")
    source = run.add_mutually_exclusive_group()
    source.add_argument("--profile", metavar="NAME", help="Named profile to apply")
    run.add_argument("--cores", type=int, help="Custom CPU core cap")
    run.add_argument("--mhz", type=int, help="Custom CPU clock cap (MHz)")
    run.add_argument("--ram-mb", type=int, help="Custom RAM cap (MB)")
    run.add_argument("--timeout", type=float, help="Kill the command after N seconds")
    run.add_argument("--capture", action="store_true",
                     help="Capture child stdout/stderr tails into the report")
    run.add_argument("--json", action="store_true", help="Print the run report as JSON to stdout")
    run.add_argument("--dry-run", action="store_true",
                     help="Preview the limits that would be applied without running the command")
    run.add_argument("cmd", nargs=argparse.REMAINDER,
                     help="Command to run (prefix with -- to separate from options)")

    return parser


def _resolve_profile(args: argparse.Namespace) -> Profile:
    custom_values = (args.cores, args.mhz, args.ram_mb)
    has_custom_limits = any(value is not None for value in custom_values)
    if args.profile:
        if has_custom_limits:
            raise ValueError(
                "run: --profile cannot be combined with --cores, --mhz, or --ram-mb"
            )
        return get_profile(args.profile, args.profiles)
    if not has_custom_limits:
        raise SystemExit("run: provide --profile NAME or at least one of --cores/--mhz/--ram-mb")
    profile = Profile(
        name="custom",
        cores=args.cores if args.cores is not None else 1,
        mhz=args.mhz if args.mhz is not None else 1,
        ram_mb=args.ram_mb if args.ram_mb is not None else 1,
        description="Ad-hoc limits from CLI flags",
    )
    profile.validate()
    return profile


def _cmd_list(args: argparse.Namespace) -> int:
    profiles = load_profiles(args.profiles)
    width = max(len(name) for name in profiles)
    for name in sorted(profiles):
        p = profiles[name]
        print(f"{name:<{width}}  {p.cores:>2} cores  {p.mhz:>5} MHz  {p.ram_mb:>6} MB  {p.description}")
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    profile = get_profile(args.name, args.profiles)
    if args.json:
        print(json.dumps(profile.to_dict(), indent=2))
    else:
        print(f"name:        {profile.name}")
        print(f"cores:       {profile.cores}")
        print(f"clock:       {profile.mhz} MHz")
        print(f"ram:         {profile.ram_mb} MB")
        print(f"description: {profile.description}")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    command: List[str] = args.cmd
    if command and command[0] == "--":
        command = command[1:]
    if not command and not args.dry_run:
        raise SystemExit("run: no command given after --")
    if args.timeout is not None and args.timeout <= 0:
        raise ValueError("run: --timeout must be greater than zero")
    profile = _resolve_profile(args)
    report = run_under_profile(
        profile,
        command,
        timeout=args.timeout,
        capture=args.capture or args.json,
        dry_run=args.dry_run,
    )
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    elif report.dry_run:
        print(f"[potato-mode] dry run: profile={report.profile}"
              + (f" command={' '.join(report.command)}" if report.command else ""))
        for limit in report.limits:
            line = f"  {limit.resource}: {limit.requested} via {limit.method}"
            if limit.detail:
                line += f" ({limit.detail})"
            print(line)
        for warning in report.warnings:
            print(f"[potato-mode] warning: {warning}")
    else:
        print(
            f"[potato-mode] profile={report.profile} exit={report.exit_code} "
            f"wall={report.wall_seconds:.2f}s cpu={report.cpu_seconds:.2f}s "
            f"peak_rss={report.peak_rss_mb:.0f}MB"
            + (" TIMEOUT" if report.timed_out else ""),
            file=sys.stderr,
        )
        for warning in report.warnings:
            print(f"[potato-mode] warning: {warning}", file=sys.stderr)
    if report.dry_run:
        return 0
    return report.exit_code if report.exit_code is not None else 1


def main(argv: Optional[List[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    handlers = {"list": _cmd_list, "show": _cmd_show, "run": _cmd_run}
    try:
        return handlers[args.command](args)
    except (ValueError, FileNotFoundError) as exc:
        print(f"potato-mode: error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
