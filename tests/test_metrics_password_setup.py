import hashlib
import io
import runpy
import shutil
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts.setup_metrics_password import setup


class MetricsPasswordSetupTests(unittest.TestCase):
    def test_setup_is_private_and_reuses_the_original_password(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            password_file = root / "operator" / "stats-password"
            env_file = root / ".env-metrics"
            setup(password_file, env_file)
            password = password_file.read_text().strip()
            self.assertEqual(len(password), 32)
            self.assertEqual(stat.S_IMODE(password_file.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)
            digest = hashlib.sha256(password.encode()).hexdigest()
            self.assertEqual(env_file.read_text(), f"LECTRO_METRICS_PASSWORD_SHA256={digest}\n")
            setup(password_file, env_file)
            self.assertEqual(password_file.read_text().strip(), password)

    def test_existing_configuration_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env_file = root / ".env-metrics"
            password_file = root / "operator" / "stats-password"
            env_file.write_text("existing configuration")
            with self.assertRaises(ValueError):
                setup(password_file, env_file)
            self.assertEqual(env_file.read_text(), "existing configuration")
            self.assertFalse(password_file.exists())

    def test_reviewer_cli_preserves_owner_files_and_can_be_repeated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "scripts" / "setup_metrics_password.py"
            script.parent.mkdir()
            shutil.copyfile(Path(__file__).resolve().parents[1] / "scripts" / script.name, script)
            config = root / ".config" / "lectro"
            owner_file = config / "stats-password"
            owner_env = root / ".env-metrics"
            setup(owner_file, owner_env)
            original = (owner_file.read_bytes(), owner_env.read_bytes())
            output = io.StringIO()
            with patch.object(Path, "home", return_value=root), patch("sys.argv", [str(script), "--reviewer"]), redirect_stdout(output):
                runpy.run_path(str(script), run_name="__main__")
                review_file = config / "stats-password-review"
                password = review_file.read_text().strip()
                runpy.run_path(str(script), run_name="__main__")
            self.assertEqual(review_file.read_text().strip(), password)
            self.assertNotEqual(review_file.read_bytes(), original[0])
            self.assertEqual(stat.S_IMODE(review_file.stat().st_mode), 0o600)
            self.assertEqual((owner_file.read_bytes(), owner_env.read_bytes()), original)
            digest = hashlib.sha256(password.encode()).hexdigest()
            self.assertEqual((root / ".env-metrics-review").read_text(), f"LECTRO_METRICS_REVIEW_PASSWORD_SHA256={digest}\n")
            self.assertNotIn(password, output.getvalue())
