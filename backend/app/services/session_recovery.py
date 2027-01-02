"""Bounded cookie-only OTN session recovery; callers own persistence.

Only a verified user-info response commits candidate cookies. No fingerprint,
interactive login, database, or filesystem operations are performed here.
"""
import json
from urllib.parse import urlsplit

import httpx

from .login_service import LoginService


class Observation(tuple):
    """Backward-compatible ``(status, reason)`` with optional verified state."""

    session_data: str | None
    refreshed: bool

    def __new__(cls, status, reason, session_data=None, refreshed=False):
        instance = super().__new__(cls, (status, reason))
        instance.session_data = session_data
        instance.refreshed = refreshed
        return instance

    @property
    def status(self):
        return self[0]

    @property
    def reason(self):
        return self[1]


def _login_path(url):
    path = urlsplit(str(url)).path.lower().rstrip('/')
    return (path == '/passport' or path.startswith('/passport/')
            or path == '/otn/passport' or path.startswith('/otn/passport/')
            or path in ('/otn/login', '/otn/login/init')
            or path.endswith('/login.html'))


async def _verify(client):
    response = await client.post(LoginService.USER_INFO_URL, data={'_json_att': ''})
    # A login redirect is explicit evidence, unlike arbitrary HTML or HTTP errors.
    if 300 <= response.status_code < 400:
        if _login_path(response.headers.get('location', '')):
            return Observation('invalid', '12306 重定向至登录页')
    response.raise_for_status()
    if _login_path(response.url):
        return Observation('invalid', '12306 重定向至登录页')
    payload = response.json()
    if isinstance(payload, dict):
        if payload.get('status') is False:
            return Observation('invalid', '12306 明确返回未登录状态')
        if (payload.get('status') is True and isinstance(payload.get('data'), dict)
                and payload['data']):
            return Observation('valid', '12306 用户信息验证成功')
    return Observation('unknown', '上游响应未明确确认登录状态')


def _code(payload):
    if not isinstance(payload, dict):
        return None
    value = payload.get('result_code')
    # Booleans, nulls, arrays and objects are ambiguous, not result codes.
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    value = str(value).strip()
    return value if value and value.lstrip('-').isdigit() else None


def _snapshot(metadata, original_cookies, client, apptk=None, uamtk=None):
    merged = dict(original_cookies)
    # Iterate the jar rather than dict(client.cookies): scoped duplicate names
    # otherwise raise CookieConflict. Newer server entries override stored names.
    for cookie in client.cookies.jar:
        merged[cookie.name] = cookie.value
    updated = dict(metadata)
    updated['cookies'] = merged
    updated['is_logged_in'] = True
    if apptk is not None:
        updated['apptk'] = apptk
    if uamtk is not None:
        updated['uamtk'] = uamtk
    return json.dumps(updated, ensure_ascii=False)


async def inspect_session(raw) -> Observation:
    """Verify, optionally exchange once, and return only verified candidate state.

    ``refreshed`` denotes successful passport-to-OTN recovery, not mere cookie
    rotation. Invalid/unknown results always carry ``session_data=None``.
    Both nested session JSON and legacy flat cookie JSON are accepted.
    """
    try:
        data = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw
        if not isinstance(data, dict):
            return Observation('unknown', '本地会话格式异常')
        cookies = data.get('cookies', data)
        if (not isinstance(cookies, dict) or not cookies
                or any(not isinstance(k, str) or not isinstance(v, str)
                       for k, v in cookies.items())):
            return Observation('unknown', '本地会话格式异常')
        metadata = data if 'cookies' in data else {}
        async with httpx.AsyncClient(
            cookies=cookies, headers=LoginService.HEADERS,
            verify=True, timeout=20, follow_redirects=False,
        ) as client:
            observed = await _verify(client)
            if observed.status == 'valid':
                return Observation('valid', observed.reason,
                                   _snapshot(metadata, cookies, client))
            if observed.status != 'invalid':
                return observed

            passport = await client.post(LoginService.UAMTK_URL,
                                         data={'appid': LoginService.APP_ID})
            passport.raise_for_status()
            payload = passport.json()
            code = _code(payload)
            if code is None:
                return Observation('unknown', 'Passport 响应结构未明确确认认证状态')
            if int(code) != 0:
                return Observation('invalid', 'Passport 会话已失效，请重新扫码登录')
            ticket = payload.get('newapptk')
            if not isinstance(ticket, str) or not ticket.strip():
                return Observation('unknown', 'Passport 未返回有效业务票据')

            exchange = await client.post(LoginService.UAMAUTHCLIENT_URL,
                                         data={'tk': ticket})
            exchange.raise_for_status()
            exchanged = exchange.json()
            code = _code(exchanged)
            if code is None:
                return Observation('unknown', '业务认证响应结构未明确确认登录状态')
            if int(code) != 0:
                return Observation('invalid', '业务会话恢复未通过，请重新扫码登录')
            observed = await _verify(client)
            if observed.status != 'valid':
                return observed
            new_uamtk = payload.get('uamtk')
            if not isinstance(new_uamtk, str) or not new_uamtk:
                new_uamtk = None
            return Observation('valid', '12306 业务会话已恢复并验证成功',
                               _snapshot(metadata, cookies, client, ticket, new_uamtk),
                               refreshed=True)
    except (httpx.HTTPError, ValueError, TypeError):
        # Never expose response text, tickets, cookie values or exception details.
        return Observation('unknown', '网络或上游响应异常，保留最后已知登录状态')
