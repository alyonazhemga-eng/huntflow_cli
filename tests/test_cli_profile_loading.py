import io
import sys
import threading
import time
import types
import unittest
from unittest.mock import Mock, patch

# keyring подключается командой CLI, но тесты загрузчика не обращаются к Keychain.
# В минимальном тестовом окружении подменяем только отсутствующий пакет.
try:
    import keyring  # noqa: F401
except ModuleNotFoundError:
    keyring_stub = types.ModuleType("keyring")
    keyring_stub.errors = types.SimpleNamespace(PasswordDeleteError=Exception)
    sys.modules["keyring"] = keyring_stub

from click.testing import CliRunner
from rich.console import Console

from huntflow_cli.cli import DEFAULT_PROFILE_WORKERS, _load_profiles_in_batches, tag_hires


class FakeAPI:
    current_rps = 8.0

    def __init__(self):
        self._lock = threading.Lock()
        self.active = 0
        self.max_active = 0

    def get_applicant(self, account_id: int, applicant_id: int) -> dict:
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            time.sleep(0.02)
            return {
                "id": applicant_id,
                "first_name": f"First{applicant_id}",
                "last_name": f"Last{applicant_id}",
            }
        finally:
            with self._lock:
                self.active -= 1


class ProfileLoadingTests(unittest.TestCase):
    def test_worker_count_limits_concurrent_profile_requests(self):
        api = FakeAPI()
        applicants = [{"id": applicant_id} for applicant_id in range(1, 10)]
        console = Console(file=io.StringIO(), quiet=True)

        profiles, errors = _load_profiles_in_batches(
            api, 10, applicants, console, workers=3
        )

        self.assertEqual(len(profiles), 9)
        self.assertEqual(errors, [])
        self.assertEqual(api.max_active, 3)

    def test_worker_is_refilled_without_waiting_for_slowest_task_in_old_batch(self):
        class HeadOfLineAPI:
            current_rps = 8.0

            def __init__(self):
                self.slow_finished = threading.Event()
                self.third_started_before_slow_finished = False

            def get_applicant(self, account_id: int, applicant_id: int) -> dict:
                if applicant_id == 1:
                    time.sleep(0.12)
                    self.slow_finished.set()
                else:
                    if applicant_id == 3 and not self.slow_finished.is_set():
                        self.third_started_before_slow_finished = True
                    time.sleep(0.015)
                return {"id": applicant_id}

        api = HeadOfLineAPI()
        applicants = [{"id": applicant_id} for applicant_id in range(1, 5)]
        _load_profiles_in_batches(
            api, 10, applicants, Console(file=io.StringIO(), quiet=True), workers=2
        )

        self.assertTrue(api.third_started_before_slow_finished)

    def test_worker_count_must_be_positive(self):
        with self.assertRaises(ValueError):
            _load_profiles_in_batches(
                FakeAPI(), 10, [{"id": 1}], Console(file=io.StringIO()), workers=0
            )

    def test_profile_workers_option_has_short_alias_and_default(self):
        option = next(param for param in tag_hires.params if param.name == "profile_workers")
        self.assertIn("--profile-workers", option.opts)
        self.assertIn("-w", option.opts)
        self.assertEqual(option.default, DEFAULT_PROFILE_WORKERS)
        self.assertEqual(option.default, 10)

    def test_profile_workers_option_is_present_in_cli_help(self):
        result = CliRunner().invoke(tag_hires, ["--help"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("--profile-workers", result.output)
        self.assertIn("-w", result.output)

    def test_tag_hires_closes_shared_client_even_when_workflow_fails(self):
        fake_api = Mock()
        with patch("huntflow_cli.cli.auth.get_token", return_value="token"), \
             patch("huntflow_cli.cli.HFClient", return_value=fake_api) as client_factory, \
             patch("huntflow_cli.cli._run_tag_hires", side_effect=RuntimeError("test failure")):
            with self.assertRaisesRegex(RuntimeError, "test failure"):
                tag_hires.callback(
                    tag_id=None,
                    stage_id=154970,
                    hours=24.0,
                    output=None,
                    limit=None,
                    scan_limit=None,
                    dry_run=True,
                    assume_yes=False,
                    current_only=False,
                    profile_workers=10,
                )

        client_factory.assert_called_once_with("token", max_connections=15)
        fake_api.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
