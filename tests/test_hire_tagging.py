import unittest
from datetime import datetime, timezone

from huntflow_cli.hire_tagging import find_recent_hires


class FindRecentHiresTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 2, 20, 0, tzinfo=timezone.utc)
        self.stage_id = 154970

    def test_finds_current_stage_changed_within_window(self):
        applicants = [{
            "id": 101,
            "last_name": "Иванов",
            "first_name": "Иван",
            "links": [{
                "status": self.stage_id,
                "vacancy": 500,
                "changed": "2026-11-02T19:30:00+00:00",
            }],
            "tags": [{"id": 9001, "tag": 700}],
        }]

        result = find_recent_hires(applicants, self.stage_id, hours=24, now=self.now)

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].applicant_id, 101)
        self.assertEqual(result[0].existing_tag_ids, (700,))
        self.assertEqual(result[0].vacancy_ids, (500,))

    def test_ignores_wrong_status_and_old_transition(self):
        applicants = [
            {
                "id": 101,
                "links": [{"status": 123, "changed": "2026-11-02T19:30:00+00:00"}],
                "tags": [],
            },
            {
                "id": 102,
                "links": [{"status": self.stage_id, "changed": "2026-11-01T19:59:59+00:00"}],
                "tags": [],
            },
        ]

        result = find_recent_hires(applicants, self.stage_id, hours=24, now=self.now)
        self.assertEqual(result, [])

    def test_reads_tag_ids_from_supported_shapes(self):
        applicants = [
            {
                "id": 105,
                "links": [{"status": self.stage_id, "changed": "2026-11-02T19:30:00+00:00"}],
                "tags": [{"tag": {"id": 701}}, {"id": 702, "name": "Existing"}],
            },
            {
                "id": 106,
                "links": [{"status": self.stage_id, "changed": "2026-11-02T19:30:00+00:00"}],
                "tags": [703, "704"],
            },
        ]

        result = find_recent_hires(applicants, self.stage_id, hours=24, now=self.now)

        self.assertEqual(result[0].existing_tag_ids, (701, 702))
        self.assertEqual(result[1].existing_tag_ids, (703, 704))

    def test_unknown_tags_are_marked_unsafe_to_update(self):
        applicants = [{
            "id": 103,
            "links": [{"status": self.stage_id, "changed": "2026-11-02T19:30:00+00:00"}],
        }]

        result = find_recent_hires(applicants, self.stage_id, hours=24, now=self.now)
        self.assertEqual(len(result), 1)
        self.assertFalse(result[0].tags_known)

    def test_duplicate_records_keep_known_tags_when_one_record_omits_tags(self):
        applicants = [
            {
                "id": 107,
                "links": [{"status": self.stage_id, "vacancy": 510, "changed": "2026-11-02T18:00:00+00:00"}],
            },
            {
                "id": 107,
                "links": [{"status": self.stage_id, "vacancy": 511, "changed": "2026-11-02T19:00:00+00:00"}],
                "tags": [{"tag": 700}],
            },
        ]

        result = find_recent_hires(applicants, self.stage_id, hours=24, now=self.now)

        self.assertEqual(len(result), 1)
        self.assertTrue(result[0].tags_known)
        self.assertEqual(result[0].existing_tag_ids, (700,))
        self.assertEqual(result[0].vacancy_ids, (510, 511))

    def test_deduplicates_applicants_and_collects_vacancies(self):
        applicants = [{
            "id": 104,
            "links": [
                {"status": self.stage_id, "vacancy": 501, "changed": "2026-11-02T18:00:00+00:00"},
                {"status": self.stage_id, "vacancy": 502, "changed": "2026-11-02T19:00:00+00:00"},
            ],
            "tags": [],
        }]

        result = find_recent_hires(applicants, self.stage_id, hours=24, now=self.now)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].vacancy_ids, (501, 502))
        self.assertEqual(result[0].changed_at, datetime(2026, 11, 2, 19, 0, tzinfo=timezone.utc))


if __name__ == "__main__":
    unittest.main()
