"""
Синхронный клиент — для быстрых setup-вызовов:
аккаунты, список вакансий, этапы воронки.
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
        """
        Возвращает ВСЕ вакансии аккаунта: открытые, закрытые, архивные.
        Обходит отдельно каждый статус, чтобы гарантированно получить архивные.
        """
        out: list[dict] = []
        seen_ids: set[int] = set()

        for state in ("OPEN", "CLOSED", "ARCHIVED"):
            page = 1
            while True:
                data = self._get(
                    f"/accounts/{account_id}/vacancies",
                    {"count": 30, "page": page, "state": state},
                )
                items = data.get("items", [])
                if not items:
                    break

                for v in items:
                    vid = v["id"]
                    if vid not in seen_ids:
                        seen_ids.add(vid)
                        out.append(v)

                # Если количество полученных записей меньше запрошенного — последняя страница
                if len(items) < 30:
                    break
                page += 1

        return out

    def pipeline_stages(self, account_id: int) -> list[dict]:
        """Этапы воронки найма (applicant statuses)."""
        try:
            return self._get(
                f"/accounts/{account_id}/applicant/statuses"
            ).get("items", [])
        except Exception:
            return []