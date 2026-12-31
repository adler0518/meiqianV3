"""实例工作目录布局与权限。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_ACTIVE_DIR = Path.home() / ".usvisa_v3" / "active"
REPO_ROOT = Path(__file__).resolve().parent.parent


def ensure_dir(path: Path, mode: int = 0o700) -> Path:
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, mode)
    return path


def ensure_private_file(path: Path) -> Path:
    path = Path(path)
    if path.exists():
        os.chmod(path, 0o600)
    return path


@dataclass(frozen=True)
class Layout:
    workdir: Path
    instance_id: str = "default"

    @property
    def state_dir(self) -> Path:
        return self.workdir / "state"

    @property
    def runs_dir(self) -> Path:
        return self.workdir / "runs"

    @property
    def probes_dir(self) -> Path:
        return self.workdir / "probes"

    @property
    def profiles_dir(self) -> Path:
        return self.workdir / "profiles"

    @property
    def persistent_profile(self) -> Path:
        return self.profiles_dir / "persistent"

    @property
    def state_file(self) -> Path:
        return self.state_dir / "state.json"

    @property
    def release_state_file(self) -> Path:
        return self.state_dir / "release_state.json"

    @property
    def run_lock(self) -> Path:
        return self.state_dir / "run.lock"

    def probe_file(self, number: int) -> Path:
        return self.probes_dir / f"P-{number}.json"

    def prepare(self) -> None:
        ensure_dir(self.workdir)
        for directory in (self.state_dir, self.runs_dir, self.probes_dir, self.profiles_dir):
            ensure_dir(directory)


@dataclass(frozen=True)
class InstancePaths:
    master_dir: Path
    instance_id: str
    config: Path
    secrets: Path
    workdir: Path

    @property
    def layout(self) -> Layout:
        return Layout(self.workdir, self.instance_id)


def safe_realpath(path: str | os.PathLike) -> Path:
    return Path(os.path.realpath(os.path.expanduser(str(path))))


def validate_private_mode(path: Path, label: str) -> None:
    st = os.stat(path)
    if not os.path.isfile(path) or os.path.islink(path):
        raise ValueError(f"{label} 必须是普通文件: {path}")
    if st.st_mode & 0o077:
        raise ValueError(f"{label} 权限过宽，请 chmod 600: {path}")
