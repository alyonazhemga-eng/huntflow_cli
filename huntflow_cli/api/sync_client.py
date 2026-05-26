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