import hashlib
import stat
import tempfile
import unittest
from pathlib import Path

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
