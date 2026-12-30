from pathlib import Path
import sys


def _runtime_paths() -> tuple[Path, Path]:
    if getattr(sys, "frozen", False):
        executable_dir = Path(sys.executable).resolve().parent
        resource_dir = executable_dir / "resources"
        data_dir = executable_dir / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        return resource_dir, data_dir
    project_dir = Path(__file__).resolve().parent
    return project_dir, project_dir


RESOURCE_DIR, DATA_DIR = _runtime_paths()
