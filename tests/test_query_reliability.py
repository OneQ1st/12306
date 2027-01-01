"""Offline query, timezone and TLS regressions; no real railway requests."""
import unittest
from datetime import datetime as RealDateTime, timezone
from unittest.mock import AsyncMock, patch

import httpx

from backend.app.services import query_service as query_module
from backend.app.services.query_service import QueryService
from backend.app.services.order_service import OrderService
from backend.app.services.login_service import LoginService


class FixedDateTime(RealDateTime):
    @classmethod
    def now(cls, tz=None):
        fixed = cls(2027, 1, 1, 16, 30, tzinfo=timezone.utc)
        return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)


class QueryRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.service = QueryService()
        self.service._query_url = 'leftTicket/queryG'
        self.clock = patch.object(query_module, 'datetime', FixedDateTime)
        self.clock.start()

    async def asyncTearDown(self):
        self.clock.stop()
        await self.service.close()

    async def query(self, payload=None, status=200, date='2027-01-02', text=None, error=None):
        def handler(request):
            if error:
                raise error
            if text is not None:
                return httpx.Response(status, text=text)
            return httpx.Response(status, json=payload)
        self.service._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return await self.service.query('VNP', 'AOH', date)

    async def test_business_error_is_failure(self):
        rows, error = await self.query({'status': False, 'messages': ['fixture']})
        self.assertEqual(rows, [])
        self.assertTrue(error)

    async def test_bad_shape_is_failure(self):
        for payload in ([], {'status': True}, {'status': True, 'data': {'result': {}}}):
            with self.subTest(payload=payload):
                await self.service.close()
                rows, error = await self.query(payload)
                self.assertTrue(error)

    async def test_empty_success_is_not_an_error(self):
        rows, error = await self.query({'status': True, 'data': {'result': [], 'map': {}}})
        self.assertEqual((rows, error), ([], ''))

    async def test_nonempty_unparseable_rows_are_failure(self):
        rows, error = await self.query({'status': True, 'data': {'result': ['broken'], 'map': {}}})
        self.assertEqual(rows, [])
        self.assertTrue(error)

    async def test_http_failure_is_business_failure(self):
        rows, error = await self.query({}, status=503)
        self.assertEqual(rows, [])
        self.assertIn('503', error)

    async def test_html_is_failure(self):
        rows, error = await self.query(text='<html>upstream error</html>')
        self.assertTrue(error)

    async def test_timeout_is_failure(self):
        rows, error = await self.query(error=httpx.ReadTimeout('synthetic'))
        self.assertTrue(error)

    async def test_china_midnight_rejects_utc_previous_day(self):
        with patch.object(self.service, 'get_client', new_callable=AsyncMock) as client:
            rows, error = await self.service.query('VNP', 'AOH', '2027-01-01')
            self.assertTrue(error)
            client.assert_not_awaited()

    async def test_presale_includes_today_and_14_days(self):
        payload = {'status': True, 'data': {'result': [], 'map': {}}}
        self.assertEqual(await self.query(payload, date='2027-01-16'), ([], ''))
        await self.service.close()
        rows, error = await self.query(payload, date='2027-01-17')
        self.assertTrue(error)

    async def test_tls_enabled_for_all_upstream_clients(self):
        for cls in (QueryService, OrderService, LoginService):
            with self.subTest(service=cls.__name__):
                # Do not initialize LoginService against any configured session files.
                service = object.__new__(cls)
                service._client = None
                service._cookies = {}
                session = type('Session', (), {'cookies': {}})()
                with patch.object(LoginService, 'session', session):
                    with patch('httpx.AsyncClient') as factory:
                        await service.get_client()
                        self.assertIs(factory.call_args.kwargs['verify'], True)


if __name__ == '__main__':
    unittest.main()
