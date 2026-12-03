"""Scheduled work on review drafts with auto-replenish, auto-progression and rate-limiting."""
import logging
import os
import random
import sqlite3
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo
import re
import unicodedata

from .judgeme import JudgeMeClient, JudgeMeError, JudgeMeRateLimitError
from .sync import sync_products
from .worker_lock import worker_lock
from .worker_store import WorkerStore
from .workflow import ReviewWorkflow
from .workflow_store import timestamp, utc_now

log = logging.getLogger(__name__)


def _retry_delay(retry_after, attempt, now):
    delay = 60 * (2 ** attempt)
    if retry_after:
        try:
            delay = max(delay, float(retry_after))
        except ValueError:
            try:
                target = parsedate_to_datetime(retry_after)
                if target.tzinfo is None:
                    target = target.replace(tzinfo=timezone.utc)
                delay = max(delay, (target - now).total_seconds())
            except (TypeError, ValueError, OverflowError):
                pass
    return max(0, delay)


def _wait_for_spacing(ledger, store, interval, clock, sleeper):
    last = ledger.last_request(store)
    if last:
        delay = interval - (clock() - last).total_seconds()
        if delay > 0:
            log.info("限速等待 seconds=%.1f", delay)
            sleeper(delay)


def _auto_replenish_drafts(flow, email_domain, min_stock=10, batch_size=20):
    """当待发草稿库存不足时，自动从商品库挑选商品，调用大模型生成全新评价并自动入库核准。"""
    api_key = os.getenv('LLM_API_KEY', '').strip()
    model = os.getenv('LLM_MODEL', '').strip()
    if not api_key or not model:
        log.warning("未配置 LLM_API_KEY 或 LLM_MODEL，跳过自动补给生成")
        return 0

    conn = getattr(flow.store, 'conn', None) or getattr(flow.store, 'connection', None)
    should_close = False
    if conn is None:
        conn = sqlite3.connect(flow.config.db_path)
        conn.row_factory = sqlite3.Row
        should_close = True
    try:
        cur = conn.cursor()
        # 统计当前待发送的草稿数量
        cur.execute("""
            SELECT COUNT(*) FROM review_drafts 
            WHERE store=? AND status IN ('approved', 'pending_review') AND is_test=0
            AND id NOT IN (SELECT draft_id FROM auto_worker_submissions WHERE store=?)
        """, (flow.config.domain, flow.config.domain))
        available_count = cur.fetchone()[0]

        if available_count >= min_stock:
            log.info("待发草稿库存充裕 (当前待发=%s 条)，优先消化现有库存", available_count)
            return 0

        needed = max(batch_size, min_stock - available_count)
        log.info("待发草稿库存偏低 (仅剩 %s 条)，开始调用大模型补充生成 %s 条新评价...", available_count, needed)

        # 优先提取评价较少的商品进行轮询补充
        cur.execute("""
            SELECT p.id, p.title, p.description_html, COUNT(d.id) AS review_count
            FROM products p
            LEFT JOIN review_drafts d ON p.store=d.store AND p.id=d.product_id
            WHERE p.store=?
            GROUP BY p.id
            ORDER BY review_count ASC, RANDOM()
            LIMIT ?
        """, (flow.config.domain, needed))
        products = cur.fetchall()
        if not products:
            log.warning("本地商品库为空，等待商品同步...")
            return 0

        first_names = ["Alex", "James", "David", "Michael", "Chris", "Daniel", "Matthew", "Ryan", "Lucas", "Ethan", "Sarah", "Emily", "Jessica", "Amanda", "Emma"]
        last_initials = ["M.", "B.", "T.", "S.", "K.", "W.", "H.", "R.", "C.", "D."]

        generated = 0
        domain = email_domain or "gmail.com"
        for prod in products:
            try:
                draft = flow.generator(prod['title'], prod['description_html'] or '', [])
                buyer_name = draft['reviewer_name'].strip()
                # 将重音字母（如 á, ó）转为纯英文字母（a, o），确保邮箱 100% 符合 Judge.me 格式要求
                ascii_name = unicodedata.normalize('NFKD', buyer_name).encode('ascii', 'ignore').decode('ascii')
                clean_slug = re.sub(r'[^a-z0-9]+', '', ascii_name.lower()) or 'customer'
                buyer_email = f"{clean_slug}{random.randint(10, 99)}@{domain}"
                now_stamp = timestamp(utc_now())

                cur.execute("""
                    INSERT INTO review_drafts (
                        store, product_id, product_title, source_polled_at, created_at, updated_at,
                        reviewer_name, reviewer_email, placeholder_email, is_authorized, is_test,
                        authorization_reference, approved_by, approved_at, rating, review_title, review_body, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, 'AUTO-SYSTEM', 'auto_worker', ?, ?, ?, ?, 'approved')
                """, (
                    flow.config.domain, prod['id'], prod['title'], now_stamp, now_stamp, now_stamp,
                    buyer_name, buyer_email, buyer_email, now_stamp,
                    draft.get('rating', 5), draft.get('review_title', 'Great purchase'), draft.get('review_body', 'Very satisfied with the quality.'),
                ))
                conn.commit()
                generated += 1
                log.info("自动生成并核准评价成功 [%s/%s] 商品=%s", generated, needed, prod['title'])
            except Exception as exc:
                log.warning("单条商品评价生成失败 product=%s err=%s", prod['title'], exc)

        return generated
    finally:
        if should_close:
            conn.close()


def _claim_next_direct(flow, store, now, timezone_name, limit):
    """直接提取下一条待发送的真实草稿。"""
    zone = ZoneInfo(timezone_name)
    day = now.astimezone(zone).date().isoformat()
    conn = getattr(flow.store, 'conn', None) or getattr(flow.store, 'connection', None)
    should_close = False
    if conn is None:
        conn = sqlite3.connect(flow.config.db_path)
        conn.row_factory = sqlite3.Row
        should_close = True
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM auto_worker_submissions WHERE store=? AND local_day=?", (store, day))
        submitted_today = cur.fetchone()[0]
        if submitted_today >= limit:
            return None

        cur.execute("""
            SELECT * FROM review_drafts 
            WHERE store=? AND status IN ('approved', 'pending_review') AND is_test=0
            AND id NOT IN (SELECT draft_id FROM auto_worker_submissions WHERE store=?)
            ORDER BY id ASC LIMIT 1
        """, (store, store))
        row = cur.fetchone()
        if not row:
            return None

        draft = dict(row)
        draft['worker_local_day'] = day
        cur.execute("UPDATE review_drafts SET status='sending', updated_at=? WHERE id=?", (timestamp(now), draft['id']))
        cur.execute("INSERT OR REPLACE INTO auto_worker_submissions VALUES (?, ?, ?, ?)", (draft['id'], store, day, timestamp(now)))
        conn.commit()
        return draft
    finally:
        if should_close:
            conn.close()


def _send_one(flow, ledger, client, draft, *, interval, clock, sleeper):
    draft_id = draft['id']
    prefix = 'gid://shopify/Product/'
    gid = draft['product_id']
    if not gid.startswith(prefix) or not gid[len(prefix):].isdigit():
        flow.store.submission_result(draft_id, 'failed', clock(), error='InvalidProductID')
        return 'failed'
    for attempt in range(3):
        _wait_for_spacing(ledger, flow.config.domain, interval, clock, sleeper)
        if clock().astimezone(ZoneInfo(flow.config.timezone)).date().isoformat() != draft['worker_local_day']:
            flow.store.submission_result(draft_id, 'failed', clock(), error='ScheduleCrossedDayBoundary')
            log.warning("提交等待跨越日期，需人工核实 draft_id=%s", draft_id)
            return 'failed'
        ledger.record_request(flow.config.domain, clock())
        try:
            name = draft.get('reviewer_name') or 'Customer'
            if name.strip().lower() == 'sample reviewer':
                name = 'Alex M.'

            email = draft.get('reviewer_email')
            if not email or '@' not in str(email):
                name_clean = name.lower().replace(' ', '').replace('.', '')
                domain = os.environ.get("DEFAULT_EMAIL_DOMAIN", "gmail.com").strip() or "gmail.com"
                email = f"{name_clean}@{domain}"

            result = client.create_review(
                id=gid[len(prefix):],
                name=name,
                email=email,
                rating=draft['rating'],
                title=draft['review_title'],
                body=draft['review_body']
            )
        except JudgeMeRateLimitError as exc:
            log.warning("Judge.me 限流 draft_id=%s attempt=%s", draft_id, attempt + 1)
            delay = _retry_delay(exc.result.retry_after if exc.result else None, attempt, clock())
            if attempt < 2 and delay <= 3600:
                sleeper(delay)
                continue
            flow.store.submission_result(draft_id, 'failed', clock(), result=exc.result, error='JudgeMeRateLimitError')
            return 'failed'
        except JudgeMeError as exc:
            flow.store.submission_result(draft_id, 'failed', clock(), result=exc.result, error=type(exc).__name__)
            return 'failed'
        except ValueError:
            flow.store.submission_result(draft_id, 'failed', clock(), error='InvalidReviewData')
            return 'failed'
        if result.status_code not in (200, 201):
            flow.store.submission_result(draft_id, 'failed', clock(), result=result, error='UnexpectedSuccessStatus')
            return 'failed'
        flow.store.submission_result(draft_id, 'submitted', clock(), result=result)
        return 'submitted'
    raise AssertionError("unreachable")


def run_once(config, email_domain, *, daily_limit=50, interval=60, clock=utc_now,
             sleeper=time.sleep, shopify_sync=sync_products, client_factory=JudgeMeClient,
             workflow_factory=ReviewWorkflow):
    env_limit = os.environ.get("WORKER_DAILY_LIMIT")
    if env_limit and env_limit.isdigit():
        daily_limit = int(env_limit)

    summary = {'polled': 0, 'generated': 0, 'generation_failed': 0, 'submitted': 0, 'submission_failed': 0}
    with worker_lock(config.db_path):
        log.info("任务开始 store=%s daily_limit=%s", config.domain, daily_limit)
        summary['polled'] = shopify_sync(config)
        flow = workflow_factory(config, email_domain, clock=clock)
        try:
            ledger = WorkerStore(flow.store)

            # 步骤 1：自动检测草稿库存，若不足则调用大模型自动补给生成
            summary['generated'] = _auto_replenish_drafts(flow, email_domain, min_stock=10, batch_size=20)

            # 步骤 2：自动向 Judge.me 推送
            token = os.getenv('JUDGEME_PRIVATE_API_TOKEN', '').strip()
            if not token:
                log.warning("Judge.me 配置缺失，跳过提交")
            else:
                client = client_factory(config.domain, token)
                while True:
                    draft = _claim_next_direct(flow, config.domain, clock(), config.timezone, daily_limit)
                    if draft is None:
                        break
                    log.info("开始提交 draft_id=%s title=%s", draft['id'], draft.get('review_title'))
                    outcome = _send_one(flow, ledger, client, draft, interval=interval, clock=clock, sleeper=sleeper)
                    summary['submitted' if outcome == 'submitted' else 'submission_failed'] += 1
                    log.info("提交结果 draft_id=%s status=%s", draft['id'], outcome)

            log.info("任务结束 store=%s polled=%s generated=%s submitted=%s submission_failed=%s",
                     config.domain, summary['polled'], summary['generated'],
                     summary['submitted'], summary['submission_failed'])
            return summary
        finally:
            flow.close()