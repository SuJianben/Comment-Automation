"""Isolated tests for store credentials and data separation."""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from product_sync import store_secrets
from product_sync.cache import ProductCache
from product_sync.store_registry import StoreRegistry, shop_config
from product_sync.sync import sync_products
from product_sync.workflow_store import WorkflowStore, utc_now


class FakeShop:
    def __init__(self, title):
        self.title = title
    def products(self, query):
        return iter([{"id": "gid://shopify/Product/1", "title": self.title,
                      "descriptionHtml": "", "tags": [], "status": "ACTIVE",
                      "updatedAt": "2026-12-03T00:00:00Z"}])


class MultiStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "stores.sqlite3"
        self.env = patch.dict(os.environ, {"SYNC_DB_PATH": str(self.path), "SHOPIFY_API_VERSION": "2026-07"})
        self.env.start()
        self.registry = StoreRegistry(self.path)

    def tearDown(self):
        self.registry.close()
        self.env.stop()
        self.tmp.cleanup()

    def test_credentials_and_data_are_isolated(self):
        self.registry.add("first.myshopify.com", "First", "secret-first", "judge-first")
        self.registry.add("second.myshopify.com", "Second", "secret-second", "judge-second")
        first, second = self.registry.get("first.myshopify.com"), self.registry.get("second.myshopify.com")
        self.assertEqual((first.shopify_token, first.judgeme_token), ("secret-first", "judge-first"))
        self.assertEqual((second.shopify_token, second.judgeme_token), ("secret-second", "judge-second"))
        raw = self.registry.db.execute("SELECT shopify_token,judgeme_token FROM managed_stores").fetchall()
        self.assertNotIn(b"secret-first", b"".join(v for row in raw for v in row))
        sync_products(shop_config(first), client=FakeShop("商品一"))
        sync_products(shop_config(second), client=FakeShop("商品二"))
        cache = ProductCache(self.path)
        try:
            self.assertEqual(cache.list_products(first.domain)[0]["title"], "商品一")
            self.assertEqual(cache.list_products(second.domain)[0]["title"], "商品二")
        finally:
            cache.close()
        workflow = WorkflowStore(self.path)
        try:
            workflow.insert_test_drafts(first.domain, utc_now())
            self.assertEqual(len(workflow.list_by_status(first.domain, ["pending_review"])), 2)
            self.assertEqual(len(workflow.list_by_status(second.domain, ["pending_review"])), 0)
        finally:
            workflow.close()

    def test_update_validation_and_no_overwrite_on_bootstrap(self):
        self.registry.add("first.myshopify.com", "First", "original", "judge")
        self.registry.update("first.myshopify.com", "Renamed")
        self.assertEqual(self.registry.get("first.myshopify.com").shopify_token, "original")
        self.registry.update("first.myshopify.com", "Renamed", "updated")
        with patch.dict(os.environ, {"SHOPIFY_STORE_DOMAIN": "first.myshopify.com", "SHOPIFY_API_TOKEN": "legacy"}):
            self.registry.bootstrap()
        self.assertEqual(self.registry.get("first.myshopify.com").shopify_token, "updated")
        with self.assertRaises(ValueError):
            self.registry.add("https://wrong.example", "Bad", "x", "")
        with self.assertRaises(ValueError):
            self.registry.add("first.myshopify.com", "Duplicate", "x", "")

    def test_windows_protection_roundtrip(self):
        encrypted = store_secrets.protect("测试凭据")
        self.assertNotIn("测试凭据".encode(), encrypted)
        self.assertEqual(store_secrets.unprotect(encrypted), "测试凭据")


if __name__ == "__main__":
    unittest.main()
