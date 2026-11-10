"""
Синхронный клиент — для быстрых setup-вызовов:
аккаунты, список вакансий (с фильтром по состояниям), получение одной вакансии.
"""

import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

BASE_URL = "https://api.huntflow.ru/v2"
MAX_HTTP_RETRIES = 5
MIN_REQUEST_INTERVAL = 0.25  # Не более ~4 стартов запросов/с на экземпляр клиента
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


class HFClient:
    def __init__(self, token: str) -> None:
        self._headers = {"Authorization": f"Bearer {token}"}
        # Один экземпляр HFClient используется несколькими потоками при загрузке
        # карточек. Общий pacing/cooldown не даёт потокам одновременно
        # продолжать долбить API после ответа 429.
        self._request_lock = threading.Lock()
        self._next_request_at = 0.0
        self._cooldown_until = 0.0

    # ── internal ──────────────────────────────────────────────────────────────

    def _wait_for_request_slot(self) -> None:
        while True:
            with self._request_lock:
                now = time.monotonic()
                wait_until = max(self._next_request_at, self._cooldown_until)
                if wait_until <= now:
                    self._next_request_at = now + MIN_REQUEST_INTERVAL
                    return
                delay = wait_until - now
            # Не держим lock во время ожидания: полученный другим потоком 429
            # должен иметь возможность продлить cooldown немедленно.
            time.sleep(delay)

    @staticmethod
    def _retry_delay(response: httpx.Response, attempt: int) -> float:
        """Учитывает Retry-After; при его отсутствии использует backoff 1,2,4..."""
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                return max(0.5, min(float(retry_after), 60.0))
            except ValueError:
                try:
                    retry_at = parsedate_to_datetime(retry_after)
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=timezone.utc)
                    seconds = (retry_at - datetime.now(timezone.utc)).total_seconds()
                    return max(0.5, min(seconds, 60.0))
                except (TypeError, ValueError, OverflowError):
                    pass
        return min(2 ** attempt, 30.0)

    def _extend_cooldown(self, seconds: float) -> None:
        with self._request_lock:
            self._cooldown_until = max(
                self._cooldown_until, time.monotonic() + seconds
            )

    @staticmethod
    def _raise_for_status(response: httpx.Response) -> None:
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            # Текст ответа Huntflow часто содержит конкретную причину 400/403,
            # поэтому не теряем его в CLI-логе.
            detail = (response.text or "").strip()
            if detail:
                detail = detail[:1500]
                raise httpx.HTTPStatusError(
                    f"{exc} | response: {detail}",
                    request=exc.request,
                    response=response,
                ) from exc
            raise

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json: dict | None = None,
    ) -> dict:
        """HTTP-запрос с общим ограничением частоты и повторами 429/5xx.

        Повтор POST используется только для идемпотентного обновления полного
        списка меток одним и тем же payload.
        """
        url = f"{BASE_URL}{path}"
        for attempt in range(MAX_HTTP_RETRIES):
            self._wait_for_request_slot()
            try:
                response = httpx.request(
                    method,
                    url,
                    headers=self._headers,
                    params=params,
                    json=json,
                    timeout=30,
                )
            except httpx.TransportError:
                if attempt >= MAX_HTTP_RETRIES - 1:
                    raise
                self._extend_cooldown(min(2 ** attempt, 30.0))
                continue

            if response.status_code in RETRYABLE_STATUS_CODES:
                if attempt >= MAX_HTTP_RETRIES - 1:
                    self._raise_for_status(response)
                self._extend_cooldown(self._retry_delay(response, attempt))
                continue

            self._raise_for_status(response)
            if not response.content:
                return {}
            try:
                return response.json()
            except ValueError:
                return {}

        raise RuntimeError("HTTP retry loop завершился без ответа")

    def _get(self, path: str, params: dict | None = None) -> dict:
        return self._request_json("GET", path, params=params)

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

        POST перезаписывает список целиком, поэтому вызывающий код должен
        передавать объединение текущих меток и новой метки.
        """
        self._request_json(
            "POST",
            f"/accounts/{account_id}/applicants/{applicant_id}/tags",
            json={"tags": sorted(set(tag_ids))},
        )
