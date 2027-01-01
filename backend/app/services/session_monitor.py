"""Low frequency, read-only upstream checks; persistent per-session observations.

Single backend process. Unknown responses never mark a session invalid.
"""
import asyncio
import hashlib
import json
import logging
from datetime import datetime, timezone

import httpx
from sqlalchemy import select, update

from ..core.database import AsyncSessionLocal
from ..models.config import SystemConfig
from ..models.user import User
from ..services.login_service import LoginService
from ..utils import notify

logger = logging.getLogger(__name__)
INTERVAL_SECONDS = 300
_lock = asyncio.Lock()


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def session_key(user):
    # Internal change detector only; never exposed in the API or notifications.
    return hashlib.sha256((str(user.login_time) + '\n' + (user.session_data or '')).encode()).hexdigest()


def empty_state():
    return dict(status='pending', checked_at=None, last_valid_at=None,
                first_invalid_at=None, last_error_at=None, reason='', interval_seconds=INTERVAL_SECONDS)


def parse_state(value):
    try:
        data = json.loads(value or '{}')
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


async def get_state(db, user):
    row = await db.scalar(select(SystemConfig).where(SystemConfig.key == f'session_monitor:{user.id}'))
    state = parse_state(row.value) if row else {}
    if state.get('_session_key') != session_key(user):
        return empty_state()
    return {key: state.get(key, default) for key, default in empty_state().items()}


async def probe(raw_session):
    """Return valid/invalid/unknown without changing authentication or placing orders."""
    if not raw_session:
        return 'invalid', '本地会话为空'
    try:
        data = json.loads(raw_session)
        cookies = data.get('cookies', data)
        if not isinstance(cookies, dict) or not cookies:
            return 'unknown', '本地会话格式异常'
        async with httpx.AsyncClient(cookies=cookies, headers=LoginService.HEADERS,
                                     verify=True, follow_redirects=True, timeout=20) as client:
            response = await client.post(LoginService.USER_INFO_URL, data={'_json_att': ''})
            response.raise_for_status()
            path = response.url.path.rstrip('/')
            if path in ('/otn/passport', '/otn/login/init') or 'login.html' in path:
                return 'invalid', '12306 重定向至登录页'
            result = response.json()
            if isinstance(result, dict):
                if result.get('status') is False:
                    return 'invalid', '12306 明确返回未登录状态'
                if result.get('status') is True and isinstance(result.get('data'), dict) and result['data']:
                    return 'valid', '12306 用户信息验证成功'
            return 'unknown', '上游响应未明确确认登录状态'
    except Exception:
        # No response bodies, URLs, cookie values, usernames or raw exceptions in logs.
        return 'unknown', '网络或上游响应异常，保留最后已知登录状态'


async def send_alert(config, state):
    enabled = config.get('ENABLE_TELEGRAM', True)
    if enabled is not True and str(enabled).lower() not in ('true', '1'):
        return 'disabled'
    if not config.get('TG_BOT_TOKEN') or not config.get('TG_USER_ID'):
        return 'not_configured'
    allowed = ('TG_BOT_TOKEN', 'TG_USER_ID', 'TG_API_HOST', 'TG_PROXY_HOST', 'TG_PROXY_PORT', 'TG_PROXY_AUTH')
    tg = {key: config[key] for key in allowed if key in config}
    try:
        await asyncio.to_thread(notify.telegram_bot, '12306 会话已失效',
            f"最后验证有效（UTC）：{state.get('last_valid_at') or '尚无记录'}\n"
            f"首次发现失效（UTC）：{state['first_invalid_at']}\n"
            '请返回网站重新扫码，并在官方 APP 确认。监控未创建或修改购票任务。', tg)
        return 'sent'
    except Exception:
        logger.warning('会话监控：Telegram 通知失败；不自动重试以避免重复投递')
        return 'failed'


async def check_user(uid):
    async with AsyncSessionLocal() as db:
        user = await db.get(User, uid)
        if not user or not user.is_active or not user.session_data:
            return
        raw, generation = user.session_data, session_key(user)
    status, reason = await probe(raw)
    stamp = now_iso()
    should_alert = False
    async with AsyncSessionLocal() as db:
        user = await db.get(User, uid)
        if not user or not user.is_active or session_key(user) != generation:
            return  # A late response must not overwrite a newer login/logout.
        # Conditional UPDATE takes the SQLite write lock and rechecks the session snapshot.
        result = await db.execute(update(User).where(User.id == uid, User.is_active == True,
            User.session_data == raw, User.login_time == user.login_time).values(
                is_logged_in=(status == 'valid') if status != 'unknown' else User.is_logged_in))
        if result.rowcount != 1:
            await db.rollback()
            return
        row = await db.scalar(select(SystemConfig).where(SystemConfig.key == f'session_monitor:{uid}'))
        state = parse_state(row.value) if row else {}
        if state.get('_session_key') != generation:
            state = empty_state()
            state['_session_key'] = generation
        state.update(status=status, checked_at=stamp, reason=reason)
        if status == 'valid':
            state['last_valid_at'] = stamp
        elif status == 'invalid':
            if not state.get('first_invalid_at'):
                state['first_invalid_at'] = stamp
            if not state.get('_alert_attempted_at'):
                should_alert = True
                state['_alert_attempted_at'] = stamp
                state['_alert_result'] = 'attempting'
        else:
            state['last_error_at'] = stamp
        if not row:
            row = SystemConfig(key=f'session_monitor:{uid}', description='会话有效性观测（UTC）')
            db.add(row)
        row.value = json.dumps(state, ensure_ascii=False)
        config_row = await db.scalar(select(SystemConfig).where(SystemConfig.key == 'notification_settings'))
        config = parse_state(config_row.value) if config_row else {}
        await db.commit()
    if should_alert:
        # Check again before sending; report observations without account identifiers.
        async with AsyncSessionLocal() as db:
            user = await db.get(User, uid)
            if not user or not user.is_active or session_key(user) != generation:
                return
        outcome = await send_alert(config, state)
        async with AsyncSessionLocal() as db:
            row = await db.scalar(select(SystemConfig).where(SystemConfig.key == f'session_monitor:{uid}'))
            latest = parse_state(row.value) if row else {}
            if row and latest.get('_session_key') == generation:
                latest['_alert_result'] = outcome
                row.value = json.dumps(latest, ensure_ascii=False)
                await db.commit()
    logger.info('会话监控完成：状态=%s', status)


async def run_checks():
    if _lock.locked():
        return
    async with _lock:
        async with AsyncSessionLocal() as db:
            ids = list((await db.scalars(select(User.id).where(User.is_active == True, User.session_data.is_not(None)))).all())
        for uid in ids:
            try:
                await check_user(uid)
            except Exception:
                logger.warning('会话监控本轮异常，等待下轮检查')
