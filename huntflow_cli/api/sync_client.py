"""
Синхронный клиент Huntflow с общим HTTP keep-alive pool и адаптивным rate limiter.

Один экземпляр HFClient рассчитан на совместное использование несколькими
потоками: HTTPX Client, ограничитель скорости и cooldown общие для всех запросов.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

BASE_URL = "https://api.huntflow.ru/v2"

# Rate limit: начинаем ниже документированного ограничения и постепенно
# поднимаемся к безопасному потолку. Оставляем небольшой запас до 10 req/s.
DEFAULT_INITIAL_RPS = 8.0
DEFAULT_MAX_RPS = 9.0
DEFAULT_MIN_RPS = 1.0
RATE_INCREASE_STEP = 0.25
RATE_INCREASE_AFTER_SUCCESSES = 20
RATE_DECREASE_FACTOR = 0.70

# До 15 повторов ПОСЛЕ первой попытки при 429 (максимум 16 HTTP-попыток).
MAX_RATE_LIMIT_RETRIES = 15
# Для временных сетевых ошибок и 5xx оставляем отдельный, более короткий retry budget.
MAX_TRANSIENT_RETRIES = 5
RETRYABLE_STATUS_CODES = {500, 502, 503, 504}


class AdaptiveRateLimiter:
    """Потокобезопасный глобальный pacing/cooldown для одного API-токена."""

    def __init__(
        self,
        *,
        initial_rps: float = DEFAULT_INITIAL_RPS,
        max_rps: float = DEFAULT_MAX_RPS,
        min_rps: float = DEFAULT_MIN_RPS,
        increase_step: float = RATE_INCREASE_STEP,
        increase_after_successes: int = RATE_INCREASE_AFTER_SUCCESSES,
        decrease_factor: float = RATE_DECREASE_FACTOR,
    ) -> None:
        if min_rps <= 0:
            raise ValueError("min_rps должен быть больше нуля")
        if max_rps < min_rps:
            raise ValueError("max_rps не может быть меньше min_rps")
        if not min_rps <= initial_rps <= max_rps:
            raise ValueError("initial_rps должен находиться между min_rps и max_rps")
        if increase_step <= 0 or increase_after_successes < 1:
            raise ValueError("Параметры восстановления скорости должны быть положительными")
        if not 0 < decrease_factor < 1:
            raise ValueError("decrease_factor должен быть между 0 и 1")

        self._min_rps = float(min_rps)
        self._max_rps = float(max_rps)
        self._current_rps = float(initial_rps)
        self._increase_step = float(increase_step)
        self._increase_after_successes = int(increase_after_successes)
        self._decrease_factor = float(decrease_factor)

        self._lock = threading.Lock()
        self._next_request_at = 0.0
        self._cooldown_until = 0.0
        self._success_streak = 0
        self._last_rate_decrease_at = float("-inf")

    @property
    def current_rps(self) -> float:
        with self._lock:
            return self._current_rps

    @property
    def cooldown_until(self) -> float:
        with self._lock:
            return self._cooldown_until

    def acquire(self) -> None:
        """Резервирует единый слот запроса с учётом pacing и глобального cooldown."""
        while True:
            with self._lock:
                now = time.monotonic()
                slot_at = max(self._next_request_at, self._cooldown_until)
                if slot_at <= now:
                    start_at = max(now, self._next_request_at, self._cooldown_until)
                    self._next_request_at = start_at + (1.0 / self._current_rps)
                    return
                delay = slot_at - now

            # Не держим lock во время sleep: другой поток должен иметь возможность
            # продлить cooldown после получения 429.
            time.sleep(delay)

    def record_success(self) -> None:
        """Постепенно повышает скорость после серии успешных ответов."""
        with self._lock:
            # Успешные ответы от запросов, запущенных до 429, не должны сразу
            # отменять активный cooldown и ускорять восстановление.
            if time.monotonic() < self._cooldown_until:
                return
            if self._current_rps >= self._max_rps:
                self._success_streak = 0
                return

            self._success_streak += 1
            if self._success_streak >= self._increase_after_successes:
                self._current_rps = min(
                    self._max_rps,
                    self._current_rps + self._increase_step,
                )
                self._success_streak = 0

    def record_rate_limit(self, cooldown_seconds: float) -> None:
        """Глобально ставит запросы на паузу и снижает скорость после 429."""
        now = time.monotonic()
        with self._lock:
            # Несколько запросов, уже находившихся в полёте, могут одновременно
            # вернуть 429. Не умножаем снижение скорости на каждый такой ответ.
            if now - self._last_rate_decrease_at >= 1.0:
                self._current_rps = max(
                    self._min_rps,
                    self._current_rps * self._decrease_factor,
                )
                self._last_rate_decrease_at = now

            self._success_streak = 0
            self._cooldown_until = max(
                self._cooldown_until,
                now + max(0.0, cooldown_seconds),
            )

    def extend_cooldown(self, cooldown_seconds: float) -> None:
        """Глобальная пауза для временной сетевой ошибки/5xx без rate penalty."""
        with self._lock:
            self._cooldown_until = max(
                self._cooldown_until,
                time.monotonic() + max(0.0, cooldown_seconds),
            )


class HFClient:
    def __init__(
        self,
        token: str,
        *,
        max_connections: int = 20,
        initial_rps: float = DEFAULT_INITIAL_RPS,
        max_rps: float = DEFAULT_MAX_RPS,
        min_rps: float = DEFAULT_MIN_RPS,
        max_rate_limit_retries: int = MAX_RATE_LIMIT_RETRIES,
        max_transient_retries: int = MAX_TRANSIENT_RETRIES,
    ) -> None:
        if max_connections < 1:
            raise ValueError("max_connections должен быть не меньше 1")
        if max_rate_limit_retries < 0 or max_transient_retries < 0:
            raise ValueError("Количество повторов не может быть отрицательным")

        self._headers = {"Authorization": f"Bearer {token}"}
        self._max_rate_limit_retries = max_rate_limit_retries
        self._max_transient_retries = max_transient_retries
        self._rate_limiter = AdaptiveRateLimiter(
            initial_rps=initial_rps,
            max_rps=max_rps,
            min_rps=min_rps,
        )
        self._closed = False
        self._close_lock = threading.Lock()

        # httpx.Client потокобезопасен для совместного использования и сохраняет
        # TCP/TLS-соединения между вызовами вместо нового соединения на каждый GET.
        limits = httpx.Limits(
            max_connections=max_connections,
            max_keepalive_connections=max_connections,
            keepalive_expiry=30.0,
        )
        self._http = httpx.Client(
            headers=self._headers,
            timeout=httpx.Timeout(30.0),
            limits=limits,
        )

    # ── lifecycle ─────────────────────────────────────────────────────────────

    def close(self) -> None:
        """Закрывает пул соединений. Повторный вызов безопасен."""
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            self._http.close()

    def __enter__(self) -> "HFClient":
        if self._closed:
            raise RuntimeError("HFClient уже закрыт")
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def __del__(self) -> None:
        # Явный close используется в tag-hires; финализатор — страховка для
        # остальных короткоживущих команд и интерактивного использования клиента.
        try:
            self.close()
        except Exception:
            pass

    @property
    def current_rps(self) -> float:
        return self._rate_limiter.current_rps

    @property
    def _cooldown_until(self) -> float:
        """Совместимость с диагностикой/тестами предыдущей реализации."""
        return self._rate_limiter.cooldown_until

    # ── internal ──────────────────────────────────────────────────────────────

    def _wait_for_request_slot(self) -> None:
        self._rate_limiter.acquire()

    @staticmethod
    def _retry_delay(response: httpx.Response, retry_number: int) -> float:
        """Retry-After имеет приоритет; без него задержка растёт 1, 2, ... 15 с."""
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                return max(0.0, float(retry_after))
            except ValueError:
                try:
                    retry_at = parsedate_to_datetime(retry_after)
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=timezone.utc)
                    seconds = (retry_at - datetime.now(timezone.utc)).total_seconds()
                    return max(0.0, seconds)
                except (TypeError, ValueError, OverflowError):
                    pass
        return float(retry_number)

    @staticmethod
    def _transient_retry_delay(retry_number: int) -> float:
        """Экспоненциальная пауза для сетевых ошибок и 5xx, максимум 30 секунд."""
        return min(2 ** (retry_number - 1), 30.0)

    def _extend_cooldown(self, seconds: float) -> None:
        self._rate_limiter.extend_cooldown(seconds)

    @staticmethod
    def _raise_for_status(response: httpx.Response) -> None:
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            # Сохраняем тело ответа Huntflow: оно часто содержит конкретную причину 400/403.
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
        """Выполняет запрос через общий keep-alive клиент с адаптивным rate limit.

        Для 429 допускается до 15 повторов после исходного запроса. При отсутствии
        Retry-After задержки составляют 1, 2, ... 15 секунд. Cooldown общий для
        всех потоков одного HFClient. Сетевые ошибки и 5xx имеют отдельный бюджет.
        """
        if self._closed:
            raise RuntimeError("Нельзя выполнять запрос: HFClient закрыт")

        url = f"{BASE_URL}{path}"
        rate_limit_retries = 0
        transient_retries = 0

        while True:
            self._wait_for_request_slot()
            try:
                response = self._http.request(
                    method,
                    url,
                    params=params,
                    json=json,
                )
            except httpx.TransportError:
                if transient_retries >= self._max_transient_retries:
                    raise
                transient_retries += 1
                self._extend_cooldown(
                    self._transient_retry_delay(transient_retries)
                )
                continue

            if response.status_code == 429:
                if rate_limit_retries >= self._max_rate_limit_retries:
                    self._raise_for_status(response)
                rate_limit_retries += 1
                delay = self._retry_delay(response, rate_limit_retries)
                self._rate_limiter.record_rate_limit(delay)
                continue

            if response.status_code in RETRYABLE_STATUS_CODES:
                if transient_retries >= self._max_transient_retries:
                    self._raise_for_status(response)
                transient_retries += 1
                self._extend_cooldown(
                    self._transient_retry_delay(transient_retries)
                )
                continue

            self._raise_for_status(response)
            self._rate_limiter.record_success()

            if not response.content:
                return {}
            try:
                payload = response.json()
            except ValueError:
                return {}
            return payload if isinstance(payload, dict) else {}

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
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return None
            raise

    def pipeline_stages(self, account_id: int) -> list[dict]:
        """Этапы воронки найма."""
        try:
            return self._get(f"/accounts/{account_id}/applicant/statuses").get("items", [])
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
