import unittest
from unittest.mock import patch

from huntflow_cli.api.sync_client import HFClient


class FakeResponse:
    status_code = 200

    def raise_for_status(self):
        return None


class HFClientHireTests(unittest.TestCase):
    def setUp(self):
        self.api = HFClient("test-token")

    def test_applicants_by_status_paginates_and_deduplicates(self):
        pages = [
            {"items": [{"id": 1}, {"id": 2}]},
            {"items": [{"id": 2}, {"id": 3}]},
            {"items": []},
        ]
        with patch.object(self.api, "_get", side_effect=pages) as get:
            result = self.api.applicants_by_status(10, 154970, count=2)

        self.assertEqual([item["id"] for item in result], [1, 2, 3])
        self.assertEqual(get.call_count, 3)
        self.assertEqual(get.call_args_list[0].args[0], "/accounts/10/applicants")
        self.assertEqual(
            get.call_args_list[0].kwargs["params"],
            {"status": 154970, "count": 2, "page": 1},
        )
        self.assertEqual(get.call_args_list[1].kwargs["params"]["page"], 2)


    def test_applicants_by_status_cursor_uses_official_endpoint_and_paginates(self):
        pages = [
            {"items": [{"id": 1}, {"id": 2}], "next_page_cursor": "cursor-2"},
            {"items": [{"id": 2}, {"id": 3}], "next_page_cursor": None},
        ]
        with patch.object(self.api, "_get", side_effect=pages) as get:
            result = self.api.applicants_by_status_cursor(10, 154970, count=2)

        self.assertEqual([item["id"] for item in result], [1, 2, 3])
        self.assertEqual(get.call_count, 2)
        self.assertEqual(
            get.call_args_list[0].args[0],
            "/accounts/10/applicants/search_by_cursor",
        )
        self.assertEqual(
            get.call_args_list[0].kwargs["params"],
            {"status": [154970], "count": 2, "only_current_status": False},
        )
        self.assertEqual(
            get.call_args_list[1].kwargs["params"]["next_page_cursor"],
            "cursor-2",
        )


    def test_applicants_by_status_respects_scan_limit_and_uses_full_list_endpoint(self):
        page = {
            "items": [
                {"id": 1, "links": [], "tags": []},
                {"id": 2, "links": [], "tags": []},
                {"id": 3, "links": [], "tags": []},
            ]
        }
        with patch.object(self.api, "_get", return_value=page) as get:
            result = self.api.applicants_by_status(10, 154970, scan_limit=2)

        self.assertEqual([item["id"] for item in result], [1, 2])
        self.assertEqual(get.call_count, 1)
        self.assertEqual(get.call_args.args[0], "/accounts/10/applicants")
        self.assertEqual(
            get.call_args.kwargs["params"],
            {"status": 154970, "count": 2, "page": 1},
        )

    def test_applicants_by_status_cursor_respects_scan_limit(self):
        page = {
            "items": [{"id": 1}, {"id": 2}, {"id": 3}],
            "next_page_cursor": "cursor-2",
        }
        with patch.object(self.api, "_get", return_value=page) as get:
            result = self.api.applicants_by_status_cursor(
                10, 154970, scan_limit=2
            )

        self.assertEqual([item["id"] for item in result], [1, 2])
        self.assertEqual(get.call_count, 1)
        self.assertEqual(get.call_args.kwargs["params"]["count"], 2)

    def test_scan_limit_must_be_positive(self):
        with self.assertRaises(ValueError):
            self.api.applicants_by_status(10, 154970, scan_limit=0)
        with self.assertRaises(ValueError):
            self.api.applicants_by_status_cursor(10, 154970, scan_limit=0)

    def test_applicant_profile_and_tag_catalog_endpoints(self):
        with patch.object(self.api, "_get", side_effect=[{"id": 12}, {"items": [{"id": 7, "name": "Наш сотрудник"}]}]) as get:
            applicant = self.api.get_applicant(10, 12)
            tags = self.api.account_tags(10)

        self.assertEqual(applicant["id"], 12)
        self.assertEqual(tags[0]["id"], 7)
        self.assertEqual(get.call_args_list[0].args[0], "/accounts/10/applicants/12")
        self.assertEqual(get.call_args_list[1].args[0], "/accounts/10/tags")

    def test_set_applicant_tags_sends_unique_sorted_tag_ids(self):
        with patch("huntflow_cli.api.sync_client.httpx.post", return_value=FakeResponse()) as post:
            self.api.set_applicant_tags(10, 123, [900, 700, 900])

        self.assertEqual(
            post.call_args.args[0],
            "https://api.huntflow.ru/v2/accounts/10/applicants/123/tags",
        )
        self.assertEqual(post.call_args.kwargs["json"], {"tags": [700, 900]})
        self.assertEqual(
            post.call_args.kwargs["headers"],
            {"Authorization": "Bearer test-token"},
        )

    def test_vacancies_fetches_requested_states(self):
        pages = [
            {"items": [{"id": 10, "state": "OPEN"}]},
            {"items": [{"id": 20, "state": "CLOSED"}]},
            {"items": [{"id": 30, "state": "HOLD"}]},
        ]
        with patch.object(self.api, "_get", side_effect=pages) as get:
            result = self.api.vacancies(10, states=["OPEN", "CLOSED", "HOLD"])

        self.assertEqual([item["id"] for item in result], [10, 20, 30])
        self.assertEqual(
            [call.args[1]["state"] for call in get.call_args_list],
            ["OPEN", "CLOSED", "HOLD"],
        )
        self.assertTrue(all(call.args[1]["count"] == 100 for call in get.call_args_list))

    def test_vacancies_uses_total_pages_even_if_page_is_short(self):
        first_page = {"items": [{"id": 10, "state": "CLOSED"}], "total_pages": 2}
        second_page = {"items": [{"id": 11, "state": "CLOSED"}], "total_pages": 2}
        with patch.object(self.api, "_get", side_effect=[first_page, second_page]) as get:
            result = self.api.vacancies(10, states=["CLOSED"])

        self.assertEqual([item["id"] for item in result], [10, 11])
        self.assertEqual([call.args[1]["page"] for call in get.call_args_list], [1, 2])

    def test_cursor_splits_large_vacancy_filter_into_batches(self):
        pages = [
            {"items": [{"id": 1}], "next_page_cursor": None},
            {"items": [{"id": 2}], "next_page_cursor": None},
        ]
        with patch.object(self.api, "_get", side_effect=pages) as get:
            result = self.api.applicants_by_status_cursor(
                10, 154970, vacancy_ids=list(range(1, 102))
            )

        self.assertEqual([item["id"] for item in result], [1, 2])
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args_list[0].kwargs["params"]["vacancy"], list(range(1, 101)))
        self.assertEqual(get.call_args_list[1].kwargs["params"]["vacancy"], [101])

    def test_applicants_by_status_cursor_sends_vacancy_array(self):
        page = {"items": [{"id": 99}], "next_page_cursor": None}
        with patch.object(self.api, "_get", return_value=page) as get:
            result = self.api.applicants_by_status_cursor(
                10, 154970, vacancy_ids=[501, 502]
            )

        self.assertEqual([item["id"] for item in result], [99])
        self.assertEqual(get.call_args.kwargs["params"]["vacancy"], [501, 502])


if __name__ == "__main__":
    unittest.main()
