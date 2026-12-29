"""state.private_dir: the companion's state folder (observations, replies, approval cards, audit log)
is readable by the user only, also when an older version created it open."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "daemon"))

from state import private_dir  # noqa: E402


class PrivateStateFolder(unittest.TestCase):
    def test_created_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = private_dir(Path(tmp) / "a" / "hermes-companion")
            self.assertEqual(folder.stat().st_mode & 0o777, 0o700)

    def test_an_open_folder_is_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "hermes-companion"
            folder.mkdir(mode=0o755)
            os.chmod(folder, 0o755)
            private_dir(folder)
            self.assertEqual(folder.stat().st_mode & 0o777, 0o700)


if __name__ == "__main__":
    unittest.main()
