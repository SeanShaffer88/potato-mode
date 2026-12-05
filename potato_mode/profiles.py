from __future__ import annotations

import json
import os
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Dict, Mapping, Optional

ENV_PROFILES_FILE = "POTATO_MODE_PROFILES"


@dataclass(frozen=True)
class Profile:
    name: str
    cores: int
    mhz: int
    ram_mb: int
    description: str = ""

    def validate(self) -> None:
        if self.cores < 1:
            raise ValueError(f"profile '{self.name}': cores must be >= 1")
        if self.mhz < 1:
            raise ValueError(f"profile '{self.name}': mhz must be >= 1")
        if self.ram_mb < 1:
            raise ValueError(f"profile '{self.name}': ram_mb must be >= 1")

    def to_dict(self) -> dict:
        return asdict(self)


BUILTIN_PROFILES: Dict[str, Profile] = {
    p.name: p
    for p in [
        Profile("potato", cores=2, mhz=1200, ram_mb=2048,
                description="Absolute minimum: 2 cores @ 1.2 GHz, 2 GB RAM"),
        Profile("handheld", cores=4, mhz=1800, ram_mb=4096,
                description="Handheld-class: 4 cores @ 1.8 GHz, 4 GB RAM"),
        Profile("budget", cores=4, mhz=2200, ram_mb=4096,
                description="Budget desktop: 4 cores @ 2.2 GHz, 4 GB RAM"),
        Profile("entry", cores=4, mhz=3000, ram_mb=8192,
                description="Entry gaming PC: 4 cores @ 3.0 GHz, 8 GB RAM"),
    ]
}


def _profile_from_dict(name: str, data: Mapping) -> Profile:
    try:
        profile = Profile(
            name=name,
            cores=int(data["cores"]),
            mhz=int(data["mhz"]),
            ram_mb=int(data["ram_mb"]),
            description=str(data.get("description", "")),
        )
    except KeyError as exc:
        raise ValueError(f"profile '{name}': missing field {exc}") from exc
    except (TypeError, ValueError) as exc:
        raise ValueError(f"profile '{name}': invalid field values: {exc}") from exc
    profile.validate()
    return profile


def load_profiles(path: Optional[str] = None) -> Dict[str, Profile]:
    resolved = path or os.environ.get(ENV_PROFILES_FILE)
    profiles: Dict[str, Profile] = dict(BUILTIN_PROFILES)
    if not resolved:
        return profiles
    file_path = Path(resolved)
    if not file_path.is_file():
        raise FileNotFoundError(f"profiles file not found: {resolved}")
    data = json.loads(file_path.read_text(encoding="utf-8"))
    if not isinstance(data, Mapping):
        raise ValueError(f"profiles file {resolved} must contain a JSON object of profiles")
    for name, body in data.items():
        if not isinstance(body, Mapping):
            raise ValueError(f"profile '{name}' must be a JSON object")
        profiles[str(name)] = _profile_from_dict(str(name), body)
    return profiles


def get_profile(name: str, path: Optional[str] = None) -> Profile:
    profiles = load_profiles(path)
    try:
        return profiles[name]
    except KeyError:
        known = ", ".join(sorted(profiles))
        raise ValueError(f"unknown profile '{name}'. Available: {known}") from None
