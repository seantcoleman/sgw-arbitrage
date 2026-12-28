"""Reuse ShopGoodwill sessions instead of logging in on every call."""

import base64
import json
import threading
import time
import unittest

import sgw_client_cache as cache
import shopgoodwill


class FakeClient:
    def __init__(self, expires_at: float):
        self.logged_in = True
        self.session_expires_at = expires_at


class ClientCacheTests(unittest.TestCase):
    def setUp(self):
        cache.clear()

    def tearDown(self):
        cache.clear()

    def test_second_call_reuses_the_same_session(self):
        created = []

        def factory():
            client = FakeClient(time.time() + 600)
            created.append(client)
            return client

        first = cache.get_client("account:2", factory)
        second = cache.get_client("account:2", factory)
        self.assertIs(first, second)
        self.assertEqual(len(created), 1)

    def test_expired_session_logs_in_again(self):
        created = []

        def factory():
            client = FakeClient(time.time() + 600)
            created.append(client)
            return client

        first = cache.get_client("account:2", factory)
        first.session_expires_at = time.time() - 1
        cache._entries["account:2"] = (first, first.session_expires_at)
        second = cache.get_client("account:2", factory)
        self.assertIsNot(first, second)
        self.assertEqual(len(created), 2)

    def test_concurrent_misses_login_once(self):
        created = []
        started = threading.Barrier(4)

        def factory():
            time.sleep(0.05)
            client = FakeClient(time.time() + 600)
            created.append(client)
            return client

        results = []

        def worker():
            started.wait()
            results.append(cache.get_client("account:2", factory))

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(len(created), 1)
        self.assertTrue(all(client is created[0] for client in results))

    def test_jwt_expiry_is_read_from_the_token(self):
        payload = base64.urlsafe_b64encode(
            json.dumps({"exp": 2_000_000_000}).encode()
        ).decode().rstrip("=")
        token = f"aaa.{payload}.bbb"
        self.assertEqual(shopgoodwill.jwt_expiry(token), 2_000_000_000.0)
        self.assertIsNone(shopgoodwill.jwt_expiry("not-a-jwt"))


if __name__ == "__main__":
    unittest.main()
