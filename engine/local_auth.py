"""Локальный автовход в АРМ: на своём компьютере токены из окружения (.env) не нужно вводить в браузере.

Включается только при одновременном выполнении условий:
- сервер слушает loopback-адрес (127.0.0.1, ::1, localhost), а не 0.0.0.0 или внешний интерфейс;
- запрос пришёл с loopback-адреса клиента;
- заголовок Host указывает на loopback-имя (защита от DNS rebinding);
- автовход не выключен (`PSB_LOCAL_AUTOLOGIN=0`).

При открытии страницы АРМ сервер ставит cookie HttpOnly, SameSite=Strict, Path=/. В cookie лежит не сам токен,
а производное значение HMAC(токен, метка), поэтому токен в браузер не попадает. На запросах API cookie
заменяет заголовок X-PSB-*-Token. Для изменяющих запросов (POST) cookie принимается только с заголовком
Origin, совпадающим с адресом самого сервера: другие локальные сайты на соседних портах той же машины
(для cookie они «тот же сайт») так изменить данные не могут. Docker и удалённые развёртывания, где сервер
слушает 0.0.0.0, по-прежнему требуют токены."""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os

ROLES = {  # роль: (имя cookie, переменная окружения, заголовок API)
    "admin": ("psb_local_admin", "PSB_ADMIN_TOKEN", "X-PSB-Admin-Token"),
    "manager": ("psb_local_manager", "PSB_MANAGER_TOKEN", "X-PSB-Manager-Token"),
}
_LOOPBACK_NAMES = {"localhost", "127.0.0.1", "::1"}


def _loopback(host: str | None) -> bool:
    host = (host or "").strip("[]").lower()
    if host in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _host_name(host_header: str | None) -> str:
    value = (host_header or "").strip().lower()
    if value.startswith("["):
        return value[1:value.find("]")] if "]" in value else value
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


def enabled(server_host: str, client_host: str, host_header: str | None) -> bool:
    if os.getenv("PSB_LOCAL_AUTOLOGIN", "1").strip() == "0":
        return False
    return _loopback(server_host) and _loopback(client_host) and _loopback(_host_name(host_header))


def _session(token: str) -> str:
    return hmac.new(token.encode(), b"psb-local-autologin-v1", hashlib.sha256).hexdigest()


def set_cookies() -> list[str]:
    """Set-Cookie для ролей, у которых задан токен в окружении."""
    out = []
    for cookie, env, _ in ROLES.values():
        token = os.getenv(env, "")
        if token:
            out.append(f"{cookie}={_session(token)}; Path=/; HttpOnly; SameSite=Strict")
    return out


def _cookies(header: str | None) -> dict:
    jar = {}
    for part in (header or "").split(";"):
        if "=" in part:
            key, value = part.strip().split("=", 1)
            jar[key] = value
    return jar


def apply(headers, method: str) -> None:
    """Подставить заголовок токена роли, если запрос несёт действительную локальную cookie.

    Вызывается только когда enabled(...) истинно. Явно переданный заголовок не перезаписывается."""
    jar = _cookies(headers.get("Cookie"))
    if method != "GET":
        origin = (headers.get("Origin") or "").rstrip("/").lower()
        own = f"http://{(headers.get('Host') or '').lower()}"
        if not origin or origin != own:
            return
    for cookie, env, header in ROLES.values():
        token = os.getenv(env, "")
        if not token or headers.get(header) or cookie not in jar:
            continue
        if hmac.compare_digest(jar[cookie], _session(token)):
            headers[header] = token
