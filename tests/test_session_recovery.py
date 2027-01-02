"""Offline cookie-only recovery tests; no network or database access."""
import copy
import json
import unittest
from urllib.parse import parse_qs
from unittest.mock import patch

import httpx

from backend.app.services import session_recovery as recovery


_DEFAULT = object()


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.raw = {
            'cookies': {'retained': 'original', 'rotate': 'old',
                        'RAIL_DEVICEID': 'existing-device', 'RAIL_EXPIRATION': 'existing-exp'},
            'login_time': '2026-12-31T00:00:00', 'username': 'original-name',
            'uamtk': 'original-uamtk', 'custom': {'preserved': True},
        }

    async def exercise(self, responses, raw=_DEFAULT):
        real_client = httpx.AsyncClient
        self.requests = []
        self.options = None
        queue = list(responses)

        def handler(request):
            self.requests.append(request)
            if not queue:
                self.fail('Unexpected extra HTTP request (recovery must not loop)')
            response = queue.pop(0)
            if isinstance(response, Exception):
                raise response
            return response

        def factory(**kwargs):
            self.options = kwargs
            return real_client(transport=httpx.MockTransport(handler), **kwargs)

        original = copy.deepcopy(self.raw if raw is _DEFAULT else raw)
        with patch.object(recovery.httpx, 'AsyncClient', side_effect=factory):
            observed = await recovery.inspect_session(original)
        self.assertEqual(original, self.raw if raw is _DEFAULT else raw)
        self.assertFalse(queue, 'Not all expected HTTP requests consumed')
        if self.options:
            self.assertIs(self.options['verify'], True)
            self.assertEqual(self.options['timeout'], 20)
        self.assertLessEqual(sum(str(r.url) == recovery.LoginService.UAMTK_URL
                                 for r in self.requests), 1)
        self.assertLessEqual(sum(str(r.url) == recovery.LoginService.UAMAUTHCLIENT_URL
                                 for r in self.requests), 1)
        if observed.status != 'valid':
            self.assertIsNone(observed.session_data)
            self.assertFalse(observed.refreshed)
        return observed

    @staticmethod
    def valid(**kwargs):
        return httpx.Response(200, json={'status': True, 'data': {'user': True}}, **kwargs)

    @staticmethod
    def invalid(**kwargs):
        return httpx.Response(200, json={'status': False}, **kwargs)

    @staticmethod
    def ticket(**kwargs):
        return httpx.Response(200, json={'result_code': '0', 'newapptk': 'new-ticket'}, **kwargs)

    @staticmethod
    def accepted(**kwargs):
        return httpx.Response(200, json={'result_code': 0}, **kwargs)

    async def test_tuple_contract_and_valid_cookie_rotation(self):
        result = await self.exercise([self.valid(headers={
            'set-cookie': 'rotate=rotated; Path=/; Secure'})], json.dumps(self.raw))
        self.assertIsInstance(result, tuple)
        self.assertEqual(len(result), 2)
        status, reason = result
        self.assertEqual(status, 'valid')
        self.assertTrue(reason)
        self.assertFalse(result.refreshed)
        stored = json.loads(result.session_data)
        self.assertEqual(stored['cookies']['rotate'], 'rotated')
        for key in self.raw:
            if key != 'cookies':
                self.assertEqual(stored[key], self.raw[key])
        self.assertEqual(stored['cookies']['retained'], 'original')
        self.assertEqual(len(self.requests), 1)

    async def test_otn_invalid_passport_valid_recovers_once(self):
        result = await self.exercise([
            self.invalid(headers={'set-cookie': 'initial=one; Path=/'}),
            self.ticket(headers={'set-cookie': 'passport=two; Path=/'}),
            self.accepted(headers={'set-cookie': 'otn=three; Path=/'}),
            self.valid(headers={'set-cookie': 'rotate=final; Path=/'}),
        ])
        self.assertEqual(result.status, 'valid')
        self.assertTrue(result.refreshed)
        stored = json.loads(result.session_data)
        self.assertEqual(stored['apptk'], 'new-ticket')
        for key in ('login_time', 'username', 'uamtk', 'custom'):
            self.assertEqual(stored[key], self.raw[key])
        for key, value in {'initial': 'one', 'passport': 'two', 'otn': 'three',
                           'rotate': 'final', 'retained': 'original',
                           'RAIL_DEVICEID': 'existing-device',
                           'RAIL_EXPIRATION': 'existing-exp'}.items():
            self.assertEqual(stored['cookies'][key], value)
        self.assertEqual([str(r.url) for r in self.requests], [
            recovery.LoginService.USER_INFO_URL, recovery.LoginService.UAMTK_URL,
            recovery.LoginService.UAMAUTHCLIENT_URL, recovery.LoginService.USER_INFO_URL])
        self.assertEqual(parse_qs(self.requests[1].content.decode()), {'appid': ['otn']})
        self.assertEqual(parse_qs(self.requests[2].content.decode()), {'tk': ['new-ticket']})
        self.assertIn('passport=two', self.requests[2].headers['cookie'])
        self.assertTrue(all(r.method == 'POST' for r in self.requests))

    async def test_login_redirect_triggers_one_exchange(self):
        for path in ('/otn/passport', '/otn/login/init', '/otn/resources/login.html',
                     'https://kyfw.12306.cn/passport/web/login'):
            with self.subTest(path=path):
                result = await self.exercise([
                    httpx.Response(302, headers={'location': path}), self.ticket(),
                    self.accepted(), self.valid()])
                self.assertEqual(result.status, 'valid')
                self.assertTrue(result.refreshed)

    async def test_passport_reject_requires_rescan_and_discards_rotation(self):
        for code in (1, '2', '-1'):
            with self.subTest(code=code):
                result = await self.exercise([self.invalid(), httpx.Response(
                    200, json={'result_code': code}, headers={'set-cookie': 'rotate=bad'})])
                self.assertEqual(result.status, 'invalid')
                self.assertIn('重新扫码', result.reason)
                self.assertEqual(len(self.requests), 2)

    async def test_http_html_timeout_and_ambiguous_unknown_no_exchange(self):
        cases = [httpx.Response(503, headers={'set-cookie': 'rotate=bad'}),
                 httpx.Response(401), httpx.Response(200, text='<html>maintenance</html>'),
                 httpx.ReadTimeout('private-data-not-for-output'),
                 httpx.ConnectError('private-data-not-for-output'),
                 httpx.Response(302, headers={'location': '/maintenance'}),
                 *[httpx.Response(200, json=p) for p in
                   ({}, [], {'status': 'false'}, {'status': True, 'data': {}})]]
        for response in cases:
            with self.subTest(response=type(response).__name__):
                result = await self.exercise([response])
                self.assertEqual(result.status, 'unknown')
                self.assertEqual(len(self.requests), 1)
                self.assertNotIn('private-data', result.reason)

    async def test_exchange_reject(self):
        result = await self.exercise([self.invalid(), self.ticket(),
                                     httpx.Response(200, json={'result_code': 1})])
        self.assertEqual(result.status, 'invalid')
        self.assertIn('重新扫码', result.reason)
        self.assertEqual(len(self.requests), 3)

    async def test_postexchange_unknown_never_commits(self):
        for response in (httpx.Response(200, json={}), httpx.Response(502),
                         httpx.Response(200, text='<html>busy</html>'),
                         httpx.ReadTimeout('fixture')):
            with self.subTest(response=type(response).__name__):
                result = await self.exercise([self.invalid(), self.ticket(), self.accepted(), response])
                self.assertEqual(result.status, 'unknown')
                self.assertEqual(len(self.requests), 4)

    async def test_postexchange_explicit_invalid_does_not_retry(self):
        for response in (self.invalid(), httpx.Response(302, headers={'location': '/otn/passport'})):
            result = await self.exercise([self.invalid(), self.ticket(), self.accepted(), response])
            self.assertEqual(result.status, 'invalid')
            self.assertEqual(len(self.requests), 4)

    async def test_passport_unknown_never_exchanges(self):
        for response in (httpx.Response(503), httpx.Response(200, text='html'),
                         httpx.ReadTimeout('fixture'),
                         *[httpx.Response(200, json=p) for p in (
                             {}, [], {'result_code': False}, {'result_code': '0'},
                             {'result_code': 0, 'newapptk': 123},
                             {'result_code': 'ambiguous'})]):
            result = await self.exercise([self.invalid(), response])
            self.assertEqual(result.status, 'unknown')

    async def test_exchange_unknown_never_verifies_or_commits(self):
        for response in (httpx.Response(500), httpx.Response(200, text='html'),
                         httpx.ReadTimeout('fixture'), httpx.Response(200, json={})):
            result = await self.exercise([self.invalid(), self.ticket(), response])
            self.assertEqual(result.status, 'unknown')

    async def test_legacy_flat_json_becomes_nested(self):
        result = await self.exercise([self.valid()], json.dumps({'legacy_cookie': 'value'}))
        self.assertEqual(json.loads(result.session_data), {'cookies': {'legacy_cookie': 'value'}, 'is_logged_in': True})
        result = await self.exercise([self.invalid(), self.ticket(), self.accepted(), self.valid()],
                                     {'legacy_cookie': 'value'})
        self.assertEqual(json.loads(result.session_data), {
            'cookies': {'legacy_cookie': 'value'}, 'is_logged_in': True, 'apptk': 'new-ticket'})

    async def test_malformed_local_session_is_unknown_without_requests(self):
        for raw in ('{', 'null', '[]', None, {}, {'cookies': {}},
                    {'cookies': {'bad': 123}}, {'cookies': []}):
            result = await self.exercise([], raw)
            self.assertEqual(result.status, 'unknown')
            self.assertEqual(self.requests, [])


if __name__ == '__main__':
    unittest.main()
