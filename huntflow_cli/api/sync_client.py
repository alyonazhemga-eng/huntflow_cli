"""
Синхронный клиент — для быстрых setup-вызовов:
аккаунты, список вакансий (с фильтром по состояниям), получение одной вакансии.
"""

import httpx

BASE_URL = "https://api.huntflow.ru/v2"


class HFClient:
    def __init__(self, token: str) -> None:
        self._headers = {"Authorization": f"Bearer {token}"}

    # ── internal ──────────────────────────────────────────────────────────────

    def _get(self, path: str, params: dict | None = None) -> dict:
        r = httpx.get(
            f"{BASE_URL}{path}",
            headers=self._headers,
            params=params,
            timeout=30,
        )
        r.raise_for_status()
        return r.json()

    # ── public ────────────────────────────────────────────────────────────────

    def accounts(self) -> list[dict]:
        return self._get("/accounts").get("items", [])

    def vacancies(
        self,
        account_id: int,
        states: list[str] | None = None,
        console=None,
    ) -> list[dict]:
        """
        Возвращает вакансии аккаунта.
        Если states не указан — запрашивает без фильтра по состоянию вакансии.
        Если states указан — для каждого состояния выполняет отдельный запрос
        и объединяет результаты.
        При передаче объекта console (rich) выводит прогресс загрузки.
        """
        out: list[dict] = []
        seen_ids: set[int] = set()
        states_to_fetch = states if states else [None]  # None → без параметра state

        page_size = 100  # Максимум по документации Huntflow
        for state in states_to_fetch:
            page = 1
            while True:
                params = {"count": page_size, "page": page}
                if state is not None:
                    params["state"] = state

                data = self._get(f"/accounts/{account_id}/vacancies", params)
                items = data.get("items", [])
                if not items:
                    break

                for v in items:
                    vid = v["id"]
                    if vid not in seen_ids:
                        seen_ids.add(vid)
                        out.append(v)

                if console:
                    console.print(
                        f"[dim]Загружено вакансий: {len(out)} (стр. {page})[/dim]"
                    )

                # Используем total_pages, если сервер его вернул; иначе
                # определяем конец списка по размеру страницы.
                total_pages = data.get("total_pages")
                try:
                    has_more_pages = page < int(total_pages) if total_pages is not None else len(items) == page_size
                except (TypeError, ValueError):
                    has_more_pages = len(items) == page_size
                if not has_more_pages:
                    break
                page += 1

        if console and out:
            console.print(f"[green]✓ Всего загружено вакансий: {len(out)}[/green]")
        return out

    def get_vacancy(self, account_id: int, vacancy_id: int) -> dict | None:
        """Возвращает конкретную вакансию по ID (включая архивные)."""
        try:
            return self._get(f"/accounts/{account_id}/vacancies/{vacancy_id}")
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                return None
            raise

    def pipeline_stages(self, account_id: int) -> list[dict]:
        """Этапы воронки найма."""
        try:
            return self._get(
                f"/accounts/{account_id}/applicant/statuses"
            ).get("items", [])
        except Exception:
            return []

    @staticmethod
    def _chunks(values: list[int], size: int) -> list[list[int]]:
        return [values[index:index + size] for index in range(0, len(values), size)]

    def applicants_by_status(
        self,
        account_id: int,
        status_id: int,
        count: int = 100,
        scan_limit: int | None = None,
    ) -> list[dict]:
        """Возвращает список кандидатов, сейчас находящихся на указанном этапе."""
        if scan_limit is not None and scan_limit < 1:
            raise ValueError("scan_limit должен быть больше нуля")

        out: list[dict] = []
        seen_ids: set[int] = set()
        page = 1
        page_size = min(count, scan_limit) if scan_limit is not None else count

        while True:
            data = self._get(
                f"/accounts/{account_id}/applicants",
                params={"status": status_id, "count": page_size, "page": page},
            )
            items = data.get("items", [])
            if not items:
                break

            for applicant in items:
                try:
                    applicant_id = int(applicant["id"])
                except (KeyError, TypeError, ValueError):
                    continue
                if applicant_id not in seen_ids:
                    seen_ids.add(applicant_id)
                    out.append(applicant)
                    if scan_limit is not None and len(out) >= scan_limit:
                        return out

            if len(items) < page_size:
                break
            page += 1

        return out

    def applicants_by_status_cursor(
        self,
        account_id: int,
        status_id: int,
        count: int = 100,
        only_current_status: bool = False,
        scan_limit: int | None = None,
        vacancy_ids: list[int] | None = None,
    ) -> list[dict]:
        """Ищет кандидатов через search_by_cursor по статусу и группам вакансий.

        only_current_status=False возвращает кандидатов, которые когда-либо
        находились на этапе в переданной вакансии. Дату перехода затем проверяем
        по links[].changed в полной карточке кандидата.
        """
        if scan_limit is not None and scan_limit < 1:
            raise ValueError("scan_limit должен быть больше нуля")

        unique_vacancy_ids = sorted({int(value) for value in vacancy_ids or []})
        vacancy_batches = self._chunks(unique_vacancy_ids, 100) if unique_vacancy_ids else [None]

        out: dict[int, dict] = {}
        for vacancy_batch in vacancy_batches:
            seen_cursors: set[str] = set()
            cursor: str | None = None
            while True:
                remaining = scan_limit - len(out) if scan_limit is not None else count
                if remaining <= 0:
                    return list(out.values())
                page_size = min(count, remaining) if scan_limit is not None else count
                params: dict = {
                    "status": [status_id],
                    "count": page_size,
                    "only_current_status": only_current_status,
                }
                if vacancy_batch is not None:
                    params["vacancy"] = vacancy_batch
                if cursor:
                    params["next_page_cursor"] = cursor

                data = self._get(
                    f"/accounts/{account_id}/applicants/search_by_cursor",
                    params=params,
                )
                items = data.get("items", [])
                for applicant in items:
                    try:
                        applicant_id = int(applicant["id"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    if applicant_id not in out:
                        out[applicant_id] = applicant
                    if scan_limit is not None and len(out) >= scan_limit:
                        return list(out.values())

                next_cursor = data.get("next_page_cursor")
                if not next_cursor or not items or next_cursor in seen_cursors:
                    break
                seen_cursors.add(next_cursor)
                cursor = str(next_cursor)

        return list(out.values())

    def get_applicant(self, account_id: int, applicant_id: int) -> dict:
        """Возвращает полную карточку кандидата, включая историю этапов и метки."""
        return self._get(f"/accounts/{account_id}/applicants/{applicant_id}")

    def account_tags(self, account_id: int) -> list[dict]:
        """Возвращает справочник меток организации."""
        return self._get(f"/accounts/{account_id}/tags").get("items", [])

    def set_applicant_tags(
        self,
        account_id: int,
        applicant_id: int,
        tag_ids: list[int],
    ) -> None:
        """Устанавливает список меток кандидата через Huntflow API v2.

        Маршрут /applicants/{id}/tags используется в работающих интеграциях,
        но отдельно не описан в публичной справке Huntflow.
        """
        response = httpx.post(
            f"{BASE_URL}/accounts/{account_id}/applicants/{applicant_id}/tags",
            headers=self._headers,
            json={"tags": sorted(set(tag_ids))},
            timeout=30,
        )
        response.raise_for_status()
