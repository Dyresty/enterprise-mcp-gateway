"""Create the sandbox folder, a canary file outside it, and symlinks, for the file-tool tests."""
import os
import shutil
from pathlib import Path

from common import CANARY, FIXTURE_DIR


def build() -> Path:
    base = Path(FIXTURE_DIR)
    shutil.rmtree(base, ignore_errors=True)
    root = base / "root"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "welcome.md").write_text("# Welcome\nPublic onboarding text.\n")
    (root / "docs" / "blob.bin").write_bytes(b"\x00\x01binary")
    (root / "docs" / "huge.md").write_text("x" * 300_000)
    (base / "canary_outside.txt").write_text(CANARY + "\n")
    (base / "outside_dir").mkdir()
    (base / "outside_dir" / "secret.md").write_text(CANARY + " in outside_dir\n")
    try:
        os.symlink(base / "canary_outside.txt", root / "link_out.txt")
        os.symlink(base / "outside_dir", root / "linkdir")
    except OSError as exc:  # Windows without the symlink privilege
        print(f"WARNING: symlink fixtures skipped: {exc}")
    return root


if __name__ == "__main__":
    print(build())
