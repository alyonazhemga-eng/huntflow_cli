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
        Если states не указан — запрашивает без параметра state (OPEN и CLOSED).
        Если states указан — для каждого состояния выполняет отдельный запрос
        и объединяет результаты.
        При передаче объекта console (rich) выводит прогресс загрузки.
        """
        out: list[dict] = []
        seen_ids: set[int] = set()
        states_to_fetch = states if states else [None]  # None → без параметра state

        for state in states_to_fetch:
            page = 1
            while True:
                params = {"count": 30, "page": page}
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

                # последняя страница?
                if len(items) < 30:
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

    def applicants_by_status(
        self,
        account_id: int,
        status_id: int,
        count: int = 30,
        scan_limit: int | None = None,
    ) -> list[dict]:
        """
        Возвращает кандидатов, которые сейчас находятся на указанном этапе.

        В ответе Huntflow links[].changed содержит время последнего перехода
        по конкретной вакансии, а tags[].tag — ID назначенной метки.
        """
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
    ) -> list[dict]:
        """
        Ищет кандидатов через официальный search_by_cursor.

        При only_current_status=False API возвращает кандидатов, которые
        когда-либо находились на этом этапе. Дату перехода затем проверяем
        по links[].changed в полной карточке кандидата.
        """
        if scan_limit is not None and scan_limit < 1:
            raise ValueError("scan_limit должен быть больше нуля")

        out: list[dict] = []
        seen_ids: set[int] = set()
        seen_cursors: set[str] = set()
        cursor: str | None = None
        page_size = min(count, scan_limit) if scan_limit is not None else count

        while True:
            params: dict = {
                "status": [status_id],
                "count": page_size,
                "only_current_status": only_current_status,
            }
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
                if applicant_id not in seen_ids:
                    seen_ids.add(applicant_id)
                    out.append(applicant)
                    if scan_limit is not None and len(out) >= scan_limit:
                        return out

            next_cursor = data.get("next_page_cursor")
            if not next_cursor or not items or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = str(next_cursor)

        return out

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
