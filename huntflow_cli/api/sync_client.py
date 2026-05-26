"""
Синхронный клиент — для быстрых setup-вызовов:
аккаунты, список вакансий (открытые/закрытые), получение одной вакансии.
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

    def vacancies(self, account_id: int) -> list[dict]:
        """Все открытые и закрытые вакансии аккаунта (с пагинацией)."""
        out, page = [], 1
        while True:
            data = self._get(
                f"/accounts/{account_id}/vacancies",
                {"count": 30, "page": page},
            )
            items = data.get("items", [])
            out.extend(items)
            if len(out) >= data.get("total", 0) or not items:
                break
            page += 1
        return out

    def get_vacancy(self, account_id: int, vacancy_id: int) -> dict | None:
        """
        Возвращает данные конкретной вакансии по её ID.
        Если вакансия не найдена (404), возвращает None.
        """
        try:
            return self._get(f"/accounts/{account_id}/vacancies/{vacancy_id}")
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                return None
            raise  # другие ошибки пробрасываем

    def pipeline_stages(self, account_id: int) -> list[dict]:
        """Этапы воронки найма (applicant statuses)."""
        try:
            return self._get(
                f"/accounts/{account_id}/applicant/statuses"
            ).get("items", [])
        except Exception:
            return []