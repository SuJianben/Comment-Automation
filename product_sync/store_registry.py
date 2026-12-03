"""Per-shop configuration stored separately from shop products and reviews."""
import os
import logging
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from .config import Config, DEFAULT_SHOPIFY_STORE_DOMAIN
from . import store_secrets


log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Store:
    domain: str
    name: str
    shopify_token: str
    judgeme_token: str


class StoreRegistry:
    def __init__(self, path, *, secrets=store_secrets):
        self.secrets = secrets
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30)
        self.db.execute("""CREATE TABLE IF NOT EXISTS managed_stores (
            domain TEXT PRIMARY KEY, name TEXT NOT NULL,
            shopify_token BLOB NOT NULL, judgeme_token BLOB NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        self.db.commit()

    def close(self):
        self.db.close()

    def bootstrap(self):
        domain = os.getenv("SHOPIFY_STORE_DOMAIN", DEFAULT_SHOPIFY_STORE_DOMAIN).strip().lower()
        if self.db.execute("SELECT 1 FROM managed_stores WHERE domain=?", (domain,)).fetchone():
            return
        shopify = os.getenv("SHOPIFY_API_TOKEN", "").strip()
        if shopify:
            try:
                self.add(domain, domain, shopify, os.getenv("JUDGEME_PRIVATE_API_TOKEN", "").strip())
            except ValueError:
                if not self.db.execute("SELECT 1 FROM managed_stores WHERE domain=?", (domain,)).fetchone():
                    raise

    def list(self):
        return self.db.execute("SELECT domain, name FROM managed_stores ORDER BY name COLLATE NOCASE, domain").fetchall()

    def get(self, domain):
        row = self.db.execute("SELECT domain,name,shopify_token,judgeme_token FROM managed_stores WHERE domain=?", (domain,)).fetchone()
        if not row:
            raise ValueError("店铺不存在")
        return Store(row[0], row[1], self.secrets.unprotect(row[2]), self.secrets.unprotect(row[3]))

    @staticmethod
    def _validate(domain, name, shopify):
        domain = domain.strip().lower()
        name = name.strip()
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.myshopify\.com", domain):
            raise ValueError("请输入有效的 myshopify.com 店铺域名")
        if not name:
            raise ValueError("请输入店铺名称")
        if not shopify.strip():
            raise ValueError("请输入 Shopify API Token")
        return domain, name

    def add(self, domain, name, shopify, judgeme):
        domain, name = self._validate(domain, name, shopify)
        try:
            with self.db:
                self.db.execute("INSERT INTO managed_stores (domain,name,shopify_token,judgeme_token) VALUES (?,?,?,?)",
                    (domain, name, self.secrets.protect(shopify.strip()), self.secrets.protect(judgeme.strip())))
        except sqlite3.IntegrityError as exc:
            raise ValueError("该店铺已存在") from exc
        log.info("store_added domain=%s", domain)

    def update(self, domain, name, shopify="", judgeme=""):
        old = self.get(domain)
        shopify = shopify.strip() or old.shopify_token
        judgeme = judgeme.strip() or old.judgeme_token
        _, name = self._validate(domain, name, shopify)
        with self.db:
            self.db.execute("UPDATE managed_stores SET name=?,shopify_token=?,judgeme_token=?,updated_at=CURRENT_TIMESTAMP WHERE domain=?",
                (name, self.secrets.protect(shopify), self.secrets.protect(judgeme), domain))
        log.info("store_updated domain=%s", domain)


def shop_config(store):
    """Construct a shop-scoped configuration without changing process environment."""
    version = os.getenv("SHOPIFY_API_VERSION", "2026-07").strip()
    if not re.fullmatch(r"20\d\d-(01|04|07|10)", version):
        raise ValueError("SHOPIFY_API_VERSION 格式错误")
    hour, minute = int(os.getenv("SYNC_HOUR", "3")), int(os.getenv("SYNC_MINUTE", "0"))
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ValueError("定时小时或分钟超出范围")
    return Config(store.domain, store.shopify_token, version, Path(os.getenv("SYNC_DB_PATH", "data/products.sqlite3")), hour, minute, os.getenv("SYNC_TIMEZONE", "Asia/Shanghai"))
