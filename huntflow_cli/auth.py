import sys

import httpx
import keyring
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt

BASE_URL = "https://api.huntflow.ru/v2"
_SERVICE = "huntflow_cli"
_KEY = "api_token"

console = Console()


def get_token() -> str:
    """Вернуть токен из Keychain или запросить у пользователя."""
    token = keyring.get_password(_SERVICE, _KEY)
    if token:
        return token
    return _prompt_and_save()


def clear_token() -> None:
    try:
        keyring.delete_password(_SERVICE, _KEY)
        console.print("[green]✓ Токен удалён из Keychain[/green]")
    except keyring.errors.PasswordDeleteError:
        console.print("[yellow]Токен не найден[/yellow]")


def _prompt_and_save() -> str:
    console.print(Panel(
        "[bold]Авторизация в Huntflow[/bold]\n\n"
        "Токен: Настройки → Интеграции → API\n"
        "[dim]Будет сохранён в macOS Keychain[/dim]",
        title="🔐 Авторизация",
        border_style="blue",
    ))
    token = Prompt.ask("API токен", password=True)
    _validate_or_exit(token)
    keyring.set_password(_SERVICE, _KEY, token)
    console.print("[green]✓ Токен сохранён в Keychain[/green]")
    return token


def _validate_or_exit(token: str) -> None:
    try:
        r = httpx.get(
            f"{BASE_URL}/accounts",
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        )
        r.raise_for_status()
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 401:
            console.print("[red]✗ Неверный токен[/red]")
            sys.exit(1)
        raise
