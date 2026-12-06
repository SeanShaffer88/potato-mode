import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from potato_mode.limiter import CgroupSession, duty_fraction, host_cpu_count, pick_cpus
from potato_mode.profiles import BUILTIN_PROFILES, Profile
from potato_mode.runner import CAPTURE_TAIL_BYTES, _rss_mb, run_under_profile

PY = sys.executable


def py_code(code: str) -> list:
    return [PY, "-c", code]


class TestDutyFraction(unittest.TestCase):
    def test_capped_below_host(self):
        self.assertAlmostEqual(duty_fraction(1000, 2000.0), 0.5)

    def test_no_cap_at_or_above_host(self):
        self.assertEqual(duty_fraction(3000, 2000.0), 1.0)
        self.assertEqual(duty_fraction(2000, 2000.0), 1.0)

    def test_unknown_host_means_no_cap(self):
        self.assertEqual(duty_fraction(1000, None), 1.0)


class TestPickCpus(unittest.TestCase):
    def test_picks_requested_count(self):
        cpus = pick_cpus(2)
        self.assertEqual(len(cpus), min(2, host_cpu_count()))

    def test_clamps_to_host(self):
        cpus = pick_cpus(host_cpu_count() + 10)
        self.assertLessEqual(len(cpus), host_cpu_count())


class TestReportMetrics(unittest.TestCase):
    def test_linux_rss_is_converted_from_kib(self):
        with patch("potato_mode.runner.sys.platform", "linux"):
            self.assertEqual(_rss_mb(1024), 1.0)

    def test_macos_rss_is_converted_from_bytes(self):
        with patch("potato_mode.runner.sys.platform", "darwin"):
            self.assertEqual(_rss_mb(1024 * 1024), 1.0)


class TestCgroupFallbacks(unittest.TestCase):
    def test_failed_cgroup_creation_is_cleaned_up(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "cgroup.controllers").write_text("cpu memory")
            (root / "cgroup.subtree_control").mkdir()
            with patch("potato_mode.limiter.CGROUP_ROOT", root):
                session = CgroupSession.try_create("cleanup-test")
            self.assertIsNone(session)
            self.assertFalse((root / "potato-mode-cleanup-test").exists())

    def test_setup_failure_uses_reported_fallbacks(self):
        with patch.object(CgroupSession, "probe", return_value=True), \
                patch.object(CgroupSession, "try_create", return_value=None):
            report = run_under_profile(
                BUILTIN_PROFILES["potato"], py_code("pass"), capture=True
            )
        methods = {limit.resource: limit.method for limit in report.limits}
        self.assertEqual(methods["ram"], "rlimit RLIMIT_AS")
        self.assertEqual(methods["cpu_clock"], "duty-cycle SIGSTOP/SIGCONT")
        self.assertTrue(any("cgroup setup failed" in warning for warning in report.warnings))

    def test_cgroup_factory_error_uses_reported_fallbacks(self):
        with patch.object(CgroupSession, "probe", return_value=True), \
                patch.object(CgroupSession, "try_create", side_effect=OSError("test failure")):
            report = run_under_profile(
                BUILTIN_PROFILES["potato"], py_code("pass"), capture=True
            )
        self.assertEqual(report.limits[1].method, "rlimit RLIMIT_AS")
        self.assertTrue(any("cgroup setup failed" in warning for warning in report.warnings))

    def test_attachment_failure_uses_running_child_fallback(self):
        fake_cgroup = Mock()
        fake_cgroup.attach.return_value = False
        fake_cgroup.close.return_value = True
        with patch.object(CgroupSession, "probe", return_value=True), \
                patch.object(CgroupSession, "try_create", return_value=fake_cgroup), \
                patch("potato_mode.runner.apply_rlimit_as", return_value=True):
            report = run_under_profile(
                BUILTIN_PROFILES["potato"], py_code("pass"), capture=True
            )
        methods = {limit.resource: limit.method for limit in report.limits}
        self.assertEqual(methods["ram"], "rlimit RLIMIT_AS")
        self.assertEqual(methods["cpu_clock"], "duty-cycle SIGSTOP/SIGCONT")
        self.assertTrue(any("attachment failed" in warning for warning in report.warnings))

    def test_cleanup_failure_is_reported(self):
        fake_cgroup = Mock()
        fake_cgroup.attach.return_value = True
        fake_cgroup.close.return_value = False
        with patch.object(CgroupSession, "probe", return_value=True), \
                patch.object(CgroupSession, "try_create", return_value=fake_cgroup):
            report = run_under_profile(
                BUILTIN_PROFILES["potato"], py_code("pass"), capture=True
            )
        self.assertTrue(any("cleanup incomplete" in warning for warning in report.warnings))


class TestRunUnderProfile(unittest.TestCase):
    def test_successful_run_reports_metrics(self):
        report = run_under_profile(
            BUILTIN_PROFILES["potato"], py_code("print('ok')"), capture=True
        )
        self.assertEqual(report.exit_code, 0)
        self.assertFalse(report.timed_out)
        self.assertGreater(report.wall_seconds, 0)
        self.assertIn("ok", report.stdout_tail)
        self.assertEqual(len(report.limits), 3)
        methods = {limit.resource: limit.method for limit in report.limits}
        self.assertIn("cpu_cores", methods)
        self.assertIn("ram", methods)
        self.assertIn("cpu_clock", methods)

    def test_exit_code_propagates(self):
        report = run_under_profile(
            BUILTIN_PROFILES["budget"], py_code("import sys; sys.exit(7)")
        )
        self.assertEqual(report.exit_code, 7)

    def test_capture_retains_only_tails(self):
        report = run_under_profile(
            BUILTIN_PROFILES["potato"],
            py_code(
                "import sys; "
                f"sys.stdout.write('x' * ({CAPTURE_TAIL_BYTES} * 3)); "
                "sys.stdout.write('stdout-tail-marker'); "
                f"sys.stderr.write('y' * ({CAPTURE_TAIL_BYTES} * 3)); "
                "sys.stderr.write('stderr-tail-marker')"
            ),
            capture=True,
        )
        self.assertLessEqual(len(report.stdout_tail.encode()), CAPTURE_TAIL_BYTES)
        self.assertLessEqual(len(report.stderr_tail.encode()), CAPTURE_TAIL_BYTES)
        self.assertTrue(report.stdout_tail.endswith("stdout-tail-marker"))
        self.assertTrue(report.stderr_tail.endswith("stderr-tail-marker"))

    def test_empty_command_rejected(self):
        with self.assertRaises(ValueError):
            run_under_profile(BUILTIN_PROFILES["potato"], [])

    def test_invalid_profile_rejected_before_dry_run(self):
        with self.assertRaises(ValueError):
            run_under_profile(Profile("bad", cores=0, mhz=1000, ram_mb=1024), [], dry_run=True)

    def test_timeout_kills_long_command(self):
        report = run_under_profile(
            BUILTIN_PROFILES["potato"],
            py_code("import time; time.sleep(30)"),
            timeout=1.0,
        )
        self.assertTrue(report.timed_out)
        self.assertLess(report.wall_seconds, 15)

    def test_ram_cap_enforced(self):
        profile = Profile("tiny", cores=1, mhz=host_mhz_or_skip(), ram_mb=256)
        report = run_under_profile(
            profile,
            py_code("x = bytearray(2 * 1024 * 1024 * 1024); print(len(x))"),
            capture=True,
        )
        self.assertNotEqual(report.exit_code, 0)
        oom_kill = report.exit_code == -9
        self.assertTrue(oom_kill or "MemoryError" in report.stderr_tail)

    def test_core_affinity_applied(self):
        cores = min(2, host_cpu_count())
        profile = Profile("pin", cores=cores, mhz=host_mhz_or_skip(), ram_mb=4096)
        report = run_under_profile(
            profile,
            py_code("import os; print(len(os.sched_getaffinity(0)))"),
            capture=True,
        )
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(int(report.stdout_tail.strip().splitlines()[-1]), cores)

    def test_report_serializes_to_json(self):
        report = run_under_profile(
            BUILTIN_PROFILES["entry"], py_code("pass"), capture=True
        )
        payload = json.dumps(report.to_dict())
        self.assertIn('"profile": "entry"', payload)


class TestDryRun(unittest.TestCase):
    def test_dry_run_does_not_spawn(self):
        report = run_under_profile(
            BUILTIN_PROFILES["potato"],
            ["definitely-not-a-real-binary-xyz"],
            dry_run=True,
        )
        self.assertTrue(report.dry_run)
        self.assertIsNone(report.exit_code)
        self.assertEqual(report.wall_seconds, 0.0)
        self.assertEqual(len(report.limits), 3)

    def test_dry_run_allows_empty_command(self):
        report = run_under_profile(BUILTIN_PROFILES["budget"], [], dry_run=True)
        self.assertTrue(report.dry_run)
        self.assertEqual(report.command, [])

    def test_dry_run_report_serializes(self):
        report = run_under_profile(BUILTIN_PROFILES["entry"], [], dry_run=True)
        payload = json.loads(json.dumps(report.to_dict()))
        self.assertIs(payload["dry_run"], True)
        self.assertIsNone(payload["exit_code"])

    def test_real_run_still_requires_command(self):
        with self.assertRaises(ValueError):
            run_under_profile(BUILTIN_PROFILES["potato"], [])


def host_mhz_or_skip() -> int:
    from potato_mode.limiter import host_mhz
    value = host_mhz()
    if value is None:
        raise unittest.SkipTest("host clock unknown")
    return int(value)


class TestCli(unittest.TestCase):
    def _cli(self, *args: str) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
        return subprocess.run(
            [PY, "-m", "potato_mode.cli", *args],
            capture_output=True, text=True, env=env, timeout=60,
        )

    def test_list(self):
        result = self._cli("list")
        self.assertEqual(result.returncode, 0)
        self.assertIn("potato", result.stdout)

    def test_show_json(self):
        result = self._cli("show", "potato", "--json")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout)["name"], "potato")

    def test_run_json(self):
        result = self._cli("run", "--profile", "potato", "--json", "--capture", "--",
                           PY, "-c", "print('hello')")
        self.assertEqual(result.returncode, 0)
        report = json.loads(result.stdout)
        self.assertEqual(report["exit_code"], 0)
        self.assertIn("hello", report["stdout_tail"])

    def test_run_custom_flags(self):
        result = self._cli("run", "--cores", "1", "--mhz", "800", "--ram-mb", "1024",
                           "--json", "--", PY, "-c", "pass")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout)["profile"], "custom")

    def test_zero_custom_limit_errors(self):
        result = self._cli("run", "--cores", "0", "--dry-run")
        self.assertEqual(result.returncode, 2)
        self.assertIn("cores must be >= 1", result.stderr)

    def test_profile_and_custom_limits_conflict(self):
        result = self._cli("run", "--profile", "potato", "--ram-mb", "1024", "--dry-run")
        self.assertEqual(result.returncode, 2)
        self.assertIn("cannot be combined", result.stderr)

    def test_non_positive_timeout_errors(self):
        result = self._cli("run", "--profile", "potato", "--timeout", "0", "--dry-run")
        self.assertEqual(result.returncode, 2)
        self.assertIn("timeout must be greater than zero", result.stderr)

    def test_run_unknown_profile_errors(self):
        result = self._cli("run", "--profile", "nope", "--", PY, "-c", "pass")
        self.assertEqual(result.returncode, 2)
        self.assertIn("unknown profile", result.stderr)

    def test_dry_run_json_without_command(self):
        result = self._cli("run", "--profile", "potato", "--dry-run", "--json")
        self.assertEqual(result.returncode, 0)
        report = json.loads(result.stdout)
        self.assertIs(report["dry_run"], True)
        self.assertIsNone(report["exit_code"])
        self.assertEqual(len(report["limits"]), 3)

    def test_dry_run_human_output(self):
        result = self._cli("run", "--profile", "potato", "--dry-run")
        self.assertEqual(result.returncode, 0)
        self.assertIn("dry run", result.stdout)
        self.assertIn("cpu_clock", result.stdout)
        self.assertIn("ram", result.stdout)

    def test_dry_run_does_not_execute_command(self):
        marker = os.path.join(tempfile.gettempdir(), "potato-mode-dryrun-marker")
        if os.path.exists(marker):
            os.unlink(marker)
        result = self._cli("run", "--profile", "potato", "--dry-run", "--",
                           PY, "-c", f"open({marker!r}, 'w').write('x')")
        self.assertEqual(result.returncode, 0)
        self.assertFalse(os.path.exists(marker))


if __name__ == "__main__":
    unittest.main()
