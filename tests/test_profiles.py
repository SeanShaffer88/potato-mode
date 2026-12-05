import json
import os
import tempfile
import unittest

from potato_mode.profiles import (
    BUILTIN_PROFILES,
    Profile,
    get_profile,
    load_profiles,
)


class TestBuiltinProfiles(unittest.TestCase):
    def test_expected_profiles_exist(self):
        for name in ("potato", "handheld", "budget", "entry"):
            self.assertIn(name, BUILTIN_PROFILES)

    def test_builtin_profiles_are_valid(self):
        for profile in BUILTIN_PROFILES.values():
            profile.validate()

    def test_potato_is_the_strictest(self):
        potato = BUILTIN_PROFILES["potato"]
        for other in BUILTIN_PROFILES.values():
            if other is potato:
                continue
            self.assertLessEqual(potato.cores, other.cores)
            self.assertLessEqual(potato.mhz, other.mhz)
            self.assertLessEqual(potato.ram_mb, other.ram_mb)


class TestValidation(unittest.TestCase):
    def test_rejects_zero_cores(self):
        with self.assertRaises(ValueError):
            Profile("bad", cores=0, mhz=1000, ram_mb=1024).validate()

    def test_rejects_zero_ram(self):
        with self.assertRaises(ValueError):
            Profile("bad", cores=1, mhz=1000, ram_mb=0).validate()


class TestCustomProfiles(unittest.TestCase):
    def _write(self, payload) -> str:
        fd, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w") as handle:
            json.dump(payload, handle)
        self.addCleanup(os.unlink, path)
        return path

    def test_custom_profile_overrides_builtin(self):
        path = self._write({"potato": {"cores": 1, "mhz": 800, "ram_mb": 1024}})
        profiles = load_profiles(path)
        self.assertEqual(profiles["potato"].cores, 1)
        self.assertEqual(profiles["potato"].mhz, 800)

    def test_custom_profile_added(self):
        path = self._write({"toaster": {"cores": 1, "mhz": 500, "ram_mb": 512,
                                        "description": "minimum viable"}})
        profiles = load_profiles(path)
        self.assertEqual(profiles["toaster"].description, "minimum viable")

    def test_missing_field_rejected(self):
        path = self._write({"broken": {"cores": 2}})
        with self.assertRaises(ValueError):
            load_profiles(path)

    def test_missing_file_rejected(self):
        with self.assertRaises(FileNotFoundError):
            load_profiles("/nonexistent/profiles.json")

    def test_env_var_used_when_no_arg(self):
        path = self._write({"envbox": {"cores": 3, "mhz": 1500, "ram_mb": 2048}})
        os.environ["POTATO_MODE_PROFILES"] = path
        self.addCleanup(os.environ.pop, "POTATO_MODE_PROFILES")
        self.assertIn("envbox", load_profiles())

    def test_unknown_profile_lists_available(self):
        with self.assertRaises(ValueError) as ctx:
            get_profile("nope")
        self.assertIn("potato", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
