import io
import sys
import types
import unittest
from datetime import datetime, timezone

try:
    import keyring  # noqa: F401
except ModuleNotFoundError:
    keyring_stub = types.ModuleType("keyring")
    keyring_stub.errors = types.SimpleNamespace(PasswordDeleteError=Exception)
    sys.modules["keyring"] = keyring_stub

from rich.console import Console

from huntflow_cli.cli import _print_candidate_preview, _print_candidate_table
from huntflow_cli.hire_tagging import HireCandidate


class CandidatePreviewTests(unittest.TestCase):
    def setUp(self):
        self.candidates = [
            HireCandidate(
                applicant_id=86711059,
                last_name="Шевелева",
                first_name="Дарья",
                changed_at=datetime(2026, 11, 5, 20, 0, tzinfo=timezone.utc),
                vacancy_ids=(123,),
                existing_tag_ids=(456,),
            ),
            HireCandidate(
                applicant_id=83976649,
                last_name="Большеглазов",
                first_name="Максим",
                changed_at=datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc),
                vacancy_ids=(124,),
                existing_tag_ids=(),
            ),
        ]

    def test_preview_shows_id_surname_first_name_and_transition_time(self):
        output = io.StringIO()
        console = Console(file=output, force_terminal=False, color_system=None, width=140)

        _print_candidate_preview(self.candidates, console)
        rendered = output.getvalue()

        for expected in (
            "Кандидаты для назначения метки (2)",
            "86711059",
            "Шевелева",
            "Дарья",
            "83976649",
            "Большеглазов",
            "Максим",
            "2026-11-05 20:00:00",
            "2026-11-05 21:00:00",
        ):
            self.assertIn(expected, rendered)

    def test_already_tagged_candidates_have_separate_preview_table(self):
        output = io.StringIO()
        console = Console(file=output, force_terminal=False, color_system=None, width=140)

        _print_candidate_table(
            [self.candidates[0]],
            console,
            title="Кандидаты с уже установленной меткой — будут пропущены",
            empty_message="Таких кандидатов нет.",
        )
        rendered = output.getvalue()

        for expected in (
            "Кандидаты с уже установленной меткой — будут пропущены (1)",
            "86711059",
            "Шевелева",
            "Дарья",
            "2026-11-05 20:00:00",
        ):
            self.assertIn(expected, rendered)
        self.assertNotIn("83976649", rendered)

    def test_empty_preview_is_informative(self):
        output = io.StringIO()
        console = Console(file=output, force_terminal=False, color_system=None)

        _print_candidate_preview([], console)

        self.assertIn("Список кандидатов для назначения пуст", output.getvalue())

    def test_empty_already_tagged_list_is_informative(self):
        output = io.StringIO()
        console = Console(file=output, force_terminal=False, color_system=None)

        _print_candidate_table(
            [],
            console,
            title="Кандидаты с уже установленной меткой — будут пропущены",
            empty_message="Таких кандидатов нет.",
        )

        self.assertIn("Таких кандидатов нет", output.getvalue())


if __name__ == "__main__":
    unittest.main()
