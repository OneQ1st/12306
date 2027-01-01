"""Offline session-monitor regressions.

Run: .venv/bin/python -m unittest discover -s tests -p test_session_monitor.py -v
All database writes use temporary SQLite; HTTP and notifications are mocked.
"""

import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.sql.dml import Update

from backend.app.core.database import Base
from backend.app.models.config import SystemConfig
from backend.app.models.user import User
from backend.app.services import session_monitor as monitor
from backend.app.services import session_recovery as recovery
from backend.app.services.session_recovery import Observation


class SessionMonitorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.url = 'sqlite+aiosqlite:///' + str(Path(self.directory.name) / 'monitor.db')
        self.engine = create_async_engine(self.url)
        self.addAsyncCleanup(self.dispose_engine)
        self.factory = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.enterContext(patch.object(monitor, 'AsyncSessionLocal', self.factory))
        self.probe = self.enterContext(patch.object(monitor, 'probe', new_callable=AsyncMock))
        self.alert = self.enterContext(patch.object(monitor, 'send_alert', new_callable=AsyncMock))
        self.alert.return_value = 'sent'
        self.clock = self.enterContext(patch.object(monitor, 'now_iso'))
        self.clock.return_value = '2027-01-01T01:00:00+00:00'
        self.raw = json.dumps({'cookies': {'fixture_cookie': 'old-session'}})
        async with self.factory() as db:
            user = User(username='monitor-fixture', is_active=True, is_logged_in=True,
                        session_data=self.raw, login_time=datetime(2027, 1, 1))
            db.add(user)
            db.add(SystemConfig(key='notification_settings', value=json.dumps({'ENABLE_TELEGRAM': True})))
            await db.commit()
            self.uid = user.id
            self.generation = monitor.session_key(user)

    async def dispose_engine(self):
        await self.engine.dispose()

    async def read(self):
        async with self.factory() as db:
            user = await db.get(User, self.uid)
            row = await db.scalar(select(SystemConfig).where(
                SystemConfig.key == f'session_monitor:{self.uid}'))
            return user, json.loads(row.value) if row else None

    async def check(self, status, stamp='2027-01-01T01:00:00+00:00', *, observation=None):
        self.probe.return_value = observation if observation is not None else (status, f'fixture-{status}')
        self.clock.return_value = stamp
        await monitor.check_user(self.uid)
        return await self.read()

    async def replace_session(self):
        async with self.factory() as db:
            user = await db.get(User, self.uid)
            user.session_data = json.dumps({'cookies': {'fixture_cookie': 'new-session'}})
            user.login_time += timedelta(hours=1)
            user.is_logged_in = True
            await db.commit()
            return monitor.session_key(user)

    async def test_valid_records_observation_and_repairs_flag(self):
        async with self.factory() as db:
            user = await db.get(User, self.uid)
            user.is_logged_in = False
            await db.commit()
        user, state = await self.check('valid')
        self.assertTrue(user.is_logged_in)
        self.assertEqual(state['status'], 'valid')
        self.assertEqual(state['checked_at'], self.clock.return_value)
        self.assertEqual(state['last_valid_at'], state['checked_at'])
        self.assertEqual(state['_session_key'], self.generation)
        self.assertIsNone(state['first_invalid_at'])
        self.assertEqual(state['reason'], 'fixture-valid')
        self.probe.assert_awaited_once_with(self.raw)
        self.alert.assert_not_awaited()

    async def test_invalid_retains_last_valid_and_deduplicates(self):
        _, valid = await self.check('valid')
        user, first = await self.check('invalid', '2027-01-01T02:00:00+00:00')
        self.assertFalse(user.is_logged_in)
        self.assertEqual(first['last_valid_at'], valid['last_valid_at'])
        self.assertEqual(first['first_invalid_at'], self.clock.return_value)
        self.assertEqual(first['_alert_attempted_at'], first['first_invalid_at'])
        self.assertEqual(first['_alert_result'], 'sent')
        self.alert.assert_awaited_once()
        config, alert_state = self.alert.await_args.args
        self.assertEqual(config, {'ENABLE_TELEGRAM': True})
        self.assertEqual(alert_state['first_invalid_at'], first['first_invalid_at'])
        _, second = await self.check('invalid', '2027-01-01T03:00:00+00:00')
        self.assertEqual(second['first_invalid_at'], first['first_invalid_at'])
        self.assertEqual(second['last_valid_at'], valid['last_valid_at'])
        self.assertNotEqual(second['checked_at'], first['checked_at'])
        self.alert.assert_awaited_once()

    async def test_alert_dedup_survives_new_engine_and_session_factory(self):
        _, first = await self.check('invalid')
        await self.engine.dispose()
        self.engine = create_async_engine(self.url)
        self.factory = async_sessionmaker(self.engine, expire_on_commit=False)
        # Discard the engine, sessions and notification mock to simulate process-local loss.
        fresh_alert = AsyncMock(return_value='sent')
        with patch.object(monitor, 'AsyncSessionLocal', self.factory), patch.object(monitor, 'send_alert', fresh_alert):
            user, second = await self.check('invalid', '2027-01-01T04:00:00+00:00')
        self.assertFalse(user.is_logged_in)
        self.assertEqual(second['first_invalid_at'], first['first_invalid_at'])
        self.assertEqual(second['_alert_attempted_at'], first['_alert_attempted_at'])
        self.assertEqual(second['_alert_result'], 'sent')
        fresh_alert.assert_not_awaited()

    async def test_failed_alert_is_not_retried(self):
        self.alert.return_value = 'failed'
        _, first = await self.check('invalid')
        self.assertEqual(first['_alert_result'], 'failed')
        await self.check('invalid', '2027-01-01T05:00:00+00:00')
        self.alert.assert_awaited_once()

    async def test_unknown_preserves_true_and_last_valid(self):
        _, valid = await self.check('valid')
        user, state = await self.check('unknown', '2027-01-01T02:00:00+00:00')
        self.assertTrue(user.is_logged_in)
        self.assertEqual(state['status'], 'unknown')
        self.assertEqual(state['last_valid_at'], valid['last_valid_at'])
        self.assertEqual(state['last_error_at'], self.clock.return_value)
        self.assertIsNone(state['first_invalid_at'])
        self.alert.assert_not_awaited()

    async def test_unknown_preserves_false_and_invalid_history(self):
        _, invalid = await self.check('invalid')
        user, state = await self.check('unknown', '2027-01-01T02:00:00+00:00')
        self.assertFalse(user.is_logged_in)
        self.assertEqual(state['status'], 'unknown')
        self.assertEqual(state['last_error_at'], self.clock.return_value)
        self.assertEqual(state['first_invalid_at'], invalid['first_invalid_at'])
        self.assertEqual(state['_alert_attempted_at'], invalid['_alert_attempted_at'])
        self.alert.assert_awaited_once()

    async def test_new_session_returns_pending_then_can_alert_again(self):
        _, old = await self.check('invalid')
        generation = await self.replace_session()
        async with self.factory() as db:
            user = await db.get(User, self.uid)
            public = await monitor.get_state(db, user)
        self.assertEqual(public, monitor.empty_state())
        user, new = await self.check('invalid', '2027-01-01T06:00:00+00:00')
        self.assertFalse(user.is_logged_in)
        self.assertEqual(new['_session_key'], generation)
        self.assertNotEqual(new['_session_key'], old['_session_key'])
        self.assertEqual(new['first_invalid_at'], self.clock.return_value)
        self.assertNotEqual(new['first_invalid_at'], old['first_invalid_at'])
        self.assertIsNone(new['last_valid_at'])
        self.assertIsNone(new['last_error_at'])
        self.assertEqual(self.alert.await_count, 2)

    async def test_session_replaced_during_probe_discards_late_invalid(self):
        started, finish = asyncio.Event(), asyncio.Event()

        async def delayed_probe(raw):
            self.assertEqual(raw, self.raw)
            started.set()
            await finish.wait()
            return 'invalid', 'late result'

        self.probe.side_effect = delayed_probe
        task = asyncio.create_task(monitor.check_user(self.uid))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            generation = await self.replace_session()
            finish.set()
            await asyncio.wait_for(task, timeout=5)
        finally:
            finish.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        user, state = await self.read()
        self.assertTrue(user.is_logged_in)
        self.assertEqual(monitor.session_key(user), generation)
        self.assertIsNone(state)
        self.alert.assert_not_awaited()

    async def test_valid_candidate_is_persisted_with_matching_state_key(self):
        candidate = json.dumps({'cookies': {'fixture_cookie': 'rotated-session'},
                                'apptk': 'verified-ticket', 'is_logged_in': True})
        original, _ = await self.read()
        user, state = await self.check('valid', observation=Observation(
            'valid', 'verified rotation', session_data=candidate))
        self.assertEqual(user.session_data, candidate)
        self.assertEqual(user.login_time, original.login_time)
        self.assertTrue(user.is_logged_in)
        self.assertNotEqual(monitor.session_key(user), self.generation)
        self.assertEqual(state['_session_key'], monitor.session_key(user))
        self.assertEqual(state['refresh_count'], 0)
        self.assertIsNone(state['last_refreshed_at'])
        async with self.factory() as db:
            persisted = await db.get(User, self.uid)
            public = await monitor.get_state(db, persisted)
        self.assertEqual(public['status'], 'valid')
        self.assertEqual(public['last_valid_at'], self.clock.return_value)
        # A following observation must use the committed cookies and retain history.
        _, following = await self.check('unknown', '2027-01-01T02:00:00+00:00')
        self.probe.assert_awaited_with(candidate)
        self.assertEqual(following['_session_key'], state['_session_key'])
        self.assertEqual(following['last_valid_at'], state['last_valid_at'])
        self.alert.assert_not_awaited()

    async def test_cookie_rotation_preserves_invalid_error_and_alert_history(self):
        await self.check('valid')
        _, invalid = await self.check('invalid', '2027-01-01T02:00:00+00:00')
        _, unknown = await self.check('unknown', '2027-01-01T03:00:00+00:00')
        candidate = json.dumps({'cookies': {'fixture_cookie': 'rotated-session'}})
        user, rotated = await self.check('valid', '2027-01-01T04:00:00+00:00',
            observation=Observation('valid', 'cookie rotation', candidate))
        self.assertEqual(user.session_data, candidate)
        self.assertEqual(rotated['_session_key'], monitor.session_key(user))
        for key in ('first_invalid_at', '_alert_attempted_at', '_alert_result', 'last_error_at'):
            self.assertEqual(rotated[key], unknown[key], key)
        self.assertEqual(rotated['last_valid_at'], self.clock.return_value)
        self.assertEqual(rotated['refresh_count'], 0)
        self.assertIsNone(rotated['last_refreshed_at'])
        _, following = await self.check('unknown', '2027-01-01T05:00:00+00:00')
        self.assertEqual(following['last_valid_at'], rotated['last_valid_at'])
        self.assertEqual(following['first_invalid_at'], invalid['first_invalid_at'])
        await self.check('invalid', '2027-01-01T06:00:00+00:00')
        self.alert.assert_awaited_once()

    async def test_recovery_counts_persist_without_login_time_change_or_alert(self):
        original, valid = await self.check('valid')
        _, unknown = await self.check('unknown', '2027-01-01T02:00:00+00:00')
        for count in (1, 2):
            candidate = json.dumps({'cookies': {'fixture_cookie': f'recovered-{count}'}})
            stamp = f'2027-01-01T0{count + 2}:00:00+00:00'
            user, state = await self.check('valid', stamp, observation=Observation(
                'valid', 'recovered and verified', candidate, refreshed=True))
            self.assertEqual(user.session_data, candidate)
            self.assertEqual(user.login_time, original.login_time)
            self.assertTrue(user.is_logged_in)
            self.assertEqual(state['_session_key'], monitor.session_key(user))
            self.assertEqual(state['refresh_count'], count)
            self.assertEqual(state['last_refreshed_at'], stamp)
            self.assertEqual(state['last_valid_at'], stamp)
            self.assertEqual(state['last_error_at'], unknown['last_error_at'])
            self.assertIsNone(state['first_invalid_at'])
            self.assertNotIn('_alert_attempted_at', state)
            async with self.factory() as db:
                public = await monitor.get_state(db, await db.get(User, self.uid))
            self.assertEqual(public['refresh_count'], count)
            self.assertEqual(public['last_refreshed_at'], stamp)
        self.assertNotEqual(state['last_valid_at'], valid['last_valid_at'])
        _, unchanged = await self.check('valid', '2027-01-01T05:00:00+00:00')
        self.assertEqual(unchanged['refresh_count'], 2)
        self.assertEqual(unchanged['last_refreshed_at'], state['last_refreshed_at'])
        self.alert.assert_not_awaited()

    async def test_session_replaced_during_candidate_probe_discards_old_cookies(self):
        _, prior = await self.check('valid')
        started, finish = asyncio.Event(), asyncio.Event()
        candidate = json.dumps({'cookies': {'fixture_cookie': 'stale-recovered'}})

        async def delayed_probe(raw):
            self.assertEqual(raw, self.raw)
            started.set()
            await finish.wait()
            return Observation('valid', 'late recovery', candidate, refreshed=True)

        self.probe.side_effect = delayed_probe
        task = asyncio.create_task(monitor.check_user(self.uid))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            generation = await self.replace_session()
            replacement, _ = await self.read()
            finish.set()
            await asyncio.wait_for(task, timeout=5)
        finally:
            finish.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        user, state = await self.read()
        self.assertEqual(user.session_data, replacement.session_data)
        self.assertNotEqual(user.session_data, candidate)
        self.assertEqual(user.login_time, replacement.login_time)
        self.assertEqual(monitor.session_key(user), generation)
        self.assertTrue(user.is_logged_in)
        self.assertEqual(state, prior)
        async with self.factory() as db:
            public = await monitor.get_state(db, await db.get(User, self.uid))
        self.assertEqual(public, monitor.empty_state())
        self.alert.assert_not_awaited()

    async def test_conditional_update_rejects_candidate_if_session_changes_after_read(self):
        _, prior = await self.check('valid')
        candidate = json.dumps({'cookies': {'fixture_cookie': 'stale-candidate'}})
        self.probe.return_value = Observation('valid', 'late recovery', candidate, refreshed=True)
        execute = AsyncSession.execute
        replacements = []
        update_counts = []

        async def execute_with_replacement(db, statement, *args, **kwargs):
            if isinstance(statement, Update) and statement.table.name == User.__tablename__:
                # Simulate a login after check_user's second snapshot, just before its CAS.
                if not replacements:
                    replacements.append(await self.replace_session())
                result = await execute(db, statement, *args, **kwargs)
                update_counts.append(result.rowcount)
                return result
            return await execute(db, statement, *args, **kwargs)

        with patch.object(AsyncSession, 'execute', new=execute_with_replacement):
            await monitor.check_user(self.uid)
        user, state = await self.read()
        self.assertEqual(update_counts, [0])
        self.assertEqual(monitor.session_key(user), replacements[0])
        self.assertEqual(json.loads(user.session_data)['cookies']['fixture_cookie'], 'new-session')
        self.assertEqual(user.login_time, datetime(2027, 1, 1, 1))
        self.assertTrue(user.is_logged_in)
        self.assertEqual(state, prior)
        self.alert.assert_not_awaited()

    async def test_get_state_only_exposes_public_fields(self):
        await self.check('invalid')
        async with self.factory() as db:
            user = await db.get(User, self.uid)
            state = await monitor.get_state(db, user)
        self.assertEqual(set(state), set(monitor.empty_state()))
        self.assertEqual(state['status'], 'invalid')
        self.assertNotIn('_session_key', state)
        self.assertNotIn('_alert_attempted_at', state)
        self.assertNotIn('_alert_result', state)
        self.assertNotIn(self.generation, json.dumps(state))

    async def test_get_state_without_observation_is_pending(self):
        async with self.factory() as db:
            user = await db.get(User, self.uid)
            self.assertEqual(await monitor.get_state(db, user), monitor.empty_state())


class ProbeTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, handler):
        # Save the constructor before patching the shared httpx module.
        real_client = httpx.AsyncClient
        requests = []

        async def transport_handler(request):
            requests.append(request)
            return handler(request)

        def client_factory(**kwargs):
            return real_client(transport=httpx.MockTransport(transport_handler), **kwargs)

        with patch.object(recovery.httpx, 'AsyncClient', side_effect=client_factory):
            result = await monitor.probe(json.dumps({'cookies': {'fixture_cookie': 'offline-value'}}))
        self.assertGreaterEqual(len(requests), 1)
        self.assertEqual(requests[0].method, 'POST')
        self.assertEqual(str(requests[0].url), monitor.LoginService.USER_INFO_URL)
        return result

    async def test_probe_delegates_and_preserves_observation_attributes(self):
        raw = json.dumps({'cookies': {'fixture_cookie': 'offline-value'}})
        expected = Observation('valid', 'verified', raw, refreshed=True)
        with patch.object(recovery, 'inspect_session', new_callable=AsyncMock,
                          return_value=expected) as inspect:
            observed = await monitor.probe(raw)
        inspect.assert_awaited_once_with(raw)
        self.assertIs(observed, expected)
        self.assertEqual(tuple(observed), ('valid', 'verified'))
        self.assertEqual(observed.session_data, raw)
        self.assertTrue(observed.refreshed)

    async def test_explicit_passport_redirect_is_invalid_after_passport_reject(self):
        paths = []

        def respond(request):
            paths.append(str(request.url))
            if str(request.url) == monitor.LoginService.UAMTK_URL:
                return httpx.Response(200, json={'result_code': 1})
            return httpx.Response(302, headers={'location': '/otn/passport'})

        observed = await self.exercise(respond)
        self.assertEqual(observed.status, 'invalid')
        self.assertIn('Passport', observed.reason)
        self.assertIsNone(observed.session_data)
        self.assertFalse(observed.refreshed)
        self.assertEqual(paths, [monitor.LoginService.USER_INFO_URL, monitor.LoginService.UAMTK_URL])

    async def test_generic_html_is_unknown_not_invalid(self):
        status, _ = await self.exercise(lambda request: httpx.Response(
            200, text='<html>upstream maintenance</html>', headers={'content-type': 'text/html'}))
        self.assertEqual(status, 'unknown')

    async def test_timeout_is_unknown_not_invalid(self):
        def respond(request):
            raise httpx.ReadTimeout('fixture timeout', request=request)

        status, _ = await self.exercise(respond)
        self.assertEqual(status, 'unknown')

    async def test_explicit_json_false_is_invalid_after_passport_reject(self):
        paths = []

        def respond(request):
            paths.append(str(request.url))
            if str(request.url) == monitor.LoginService.UAMTK_URL:
                return httpx.Response(200, json={'result_code': '1'})
            return httpx.Response(200, json={'status': False})

        observed = await self.exercise(respond)
        self.assertEqual(observed.status, 'invalid')
        self.assertIsNone(observed.session_data)
        self.assertFalse(observed.refreshed)
        self.assertEqual(paths, [monitor.LoginService.USER_INFO_URL, monitor.LoginService.UAMTK_URL])

    async def test_otn_invalid_with_ambiguous_passport_response_is_unknown(self):
        for payload in ({}, {'status': False}, {'result_code': None},
                        {'result_code': False}, {'result_code': 'unexpected'}, []):
            with self.subTest(passport=payload):
                paths = []

                def respond(request):
                    paths.append(str(request.url))
                    if str(request.url) == monitor.LoginService.UAMTK_URL:
                        return httpx.Response(200, json=payload)
                    return httpx.Response(200, json={'status': False})

                observed = await self.exercise(respond)
                self.assertEqual(observed.status, 'unknown')
                self.assertIsNone(observed.session_data)
                self.assertFalse(observed.refreshed)
                self.assertEqual(paths, [monitor.LoginService.USER_INFO_URL, monitor.LoginService.UAMTK_URL])

    async def test_nonempty_authenticated_json_is_valid(self):
        status, _ = await self.exercise(lambda request: httpx.Response(
            200, json={'status': True, 'data': {'fixture': True}}))
        self.assertEqual(status, 'valid')

    async def test_ambiguous_json_is_unknown(self):
        for payload in ({'status': True, 'data': {}}, {}, [], {'status': 'false'}):
            with self.subTest(payload=payload):
                status, _ = await self.exercise(lambda request: httpx.Response(200, json=payload))
                self.assertEqual(status, 'unknown')


if __name__ == '__main__':
    unittest.main()
