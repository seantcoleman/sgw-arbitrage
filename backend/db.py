"""
Database layer — SQLite locally, Postgres (Supabase) when DATABASE_URL is set.
"""

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Union

from db_conn import get_conn, using_postgres

UserId = Union[str, int]

SNIPE_SECONDS_MIN = 6
SNIPE_SECONDS_MAX = 15
SNIPE_SECONDS_DEFAULT = 6


def clamp_snipe_seconds(value: Any) -> int:
    """Keep the lead inside 6–15 seconds. Missing or junk values become 6."""
    try:
        secs = int(value)
    except (TypeError, ValueError):
        return SNIPE_SECONDS_DEFAULT
    return max(SNIPE_SECONDS_MIN, min(SNIPE_SECONDS_MAX, secs))


def init_db():
    # Postgres schema is applied via supabase/migrations — only bootstrap SQLite.
    if using_postgres():
        with get_conn() as conn:
            # Ensure shared app_settings seed exists
            defaults = [
                ("scan_keywords", "[]"),
                ("scan_category_ids", "[]"),
                ("min_profit_usd", "20"),
                ("min_margin_pct", "30"),
                ("min_sold_comps", "5"),
                ("max_bid_cap", "300"),
                ("min_bid_floor", "3"),
                ("scan_interval_minutes", "120"),
                ("max_scan_items", "200"),
                ("auctions_only", "true"),
            ]
            for k, v in defaults:
                conn.execute(
                    "INSERT INTO app_settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO NOTHING",
                    (k, v),
                )
        return

    with get_conn() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS deals (
                item_id         INTEGER PRIMARY KEY,
                title           TEXT NOT NULL,
                sgw_url         TEXT,
                current_bid     REAL NOT NULL,
                shipping_est    REAL,
                end_time        TEXT,
                seller_id       INTEGER,
                image_url       TEXT,
                keyword         TEXT,
                ebay_median     REAL,
                ebay_low        REAL,
                ebay_high       REAL,
                ebay_sold_count INTEGER,
                ebay_search     TEXT,
                profit          REAL,
                margin          REAL,
                status          TEXT DEFAULT 'active',
                first_seen      TEXT DEFAULT (datetime('now')),
                last_updated    TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS watchlist (
                item_id     INTEGER PRIMARY KEY,
                title       TEXT NOT NULL,
                max_bid     REAL NOT NULL,
                current_bid REAL,
                end_time    TEXT,
                sgw_url     TEXT,
                image_url   TEXT,
                ebay_median REAL,
                profit      REAL,
                sniper_status TEXT DEFAULT 'scheduled',
                final_price REAL,
                final_shipping REAL,
                handling_price REAL,
                tax         REAL,
                order_id    INTEGER,
                tracking_number TEXT,
                shipper_name TEXT,
                due_date    TEXT,
                added_at    TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS scan_log (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at  TEXT,
                finished_at TEXT,
                items_scanned INTEGER DEFAULT 0,
                deals_found   INTEGER DEFAULT 0,
                error       TEXT
            );

            CREATE TABLE IF NOT EXISTS settings (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            INSERT OR IGNORE INTO settings (key, value) VALUES
                ('scan_keywords', '["sony headphones", "apple watch", "canon camera", "nintendo switch"]'),
                ('min_profit_usd', '20'),
                ('min_margin_pct', '30'),
                ('min_sold_comps', '5'),
                ('max_bid_cap', '300'),
                ('min_bid_floor', '3'),
                ('scan_interval_minutes', '15'),
                ('snipe_seconds_before', '6'),
                ('your_zip_code', '90210'),
                ('ebay_days_back', '90'),
                ('scan_category_ids', '[]'),
                ('ebay_fee_pct', '13'),
                ('ebay_resale_shipping', '7'),
                ('ebay_display_mode', '"net"'),
                ('auctions_only', 'true');
        """)
        # Seed resale-cost settings on DBs created before these keys existed
        conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('ebay_fee_pct', '13')")
        conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('ebay_resale_shipping', '7')")
        conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('ebay_display_mode', '\"net\"')")
        conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('auctions_only', 'true')")
        stored_lead = conn.execute(
            "SELECT value FROM settings WHERE key = 'snipe_seconds_before'"
        ).fetchone()
        if stored_lead:
            try:
                current_lead = json.loads(stored_lead["value"])
            except (json.JSONDecodeError, TypeError):
                current_lead = stored_lead["value"]
            clamped_lead = clamp_snipe_seconds(current_lead)
            if clamped_lead != current_lead:
                conn.execute(
                    "UPDATE settings SET value = ? WHERE key = 'snipe_seconds_before'",
                    (json.dumps(clamped_lead),),
                )
        # Migrate existing DBs that predate final_price / final_shipping columns
        existing = {r["name"] for r in conn.execute("PRAGMA table_info(watchlist)").fetchall()}
        for col, typedef in [
            ("final_price",    "REAL"),
            ("final_shipping", "REAL"),
            ("handling_price", "REAL"),
            ("tax",            "REAL"),
            ("order_id",       "INTEGER"),
            ("tracking_number","TEXT"),
            ("shipper_name",   "TEXT"),
            ("due_date",       "TEXT"),
            ("ebay_search",    "TEXT"),
            ("user_id",        "INTEGER"),
            ("sgw_account_id", "INTEGER"),
            ("bid_count",      "INTEGER"),
            ("note",           "TEXT"),
        ]:
            if col not in existing:
                conn.execute(f"ALTER TABLE watchlist ADD COLUMN {col} {typedef}")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS shipping_quotes (
                user_id TEXT NOT NULL,
                item_id INTEGER NOT NULL,
                zip     TEXT NOT NULL,
                amount  REAL NOT NULL,
                PRIMARY KEY (user_id, item_id, zip)
            )
        """)

        # Multi-tenant foundations (Phase 1 seeds a single local owner + env SGW account)
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                email      TEXT,
                created_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS sgw_accounts (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id         INTEGER NOT NULL,
                label           TEXT,
                auth_source     TEXT NOT NULL DEFAULT 'env',
                encrypted_username TEXT,
                encrypted_password TEXT,
                status          TEXT NOT NULL DEFAULT 'active',
                created_at      TEXT DEFAULT (datetime('now')),
                FOREIGN KEY (user_id) REFERENCES users(id)
            );

            CREATE TABLE IF NOT EXISTS snipe_jobs (
                id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                watchlist_item_id  INTEGER NOT NULL,
                user_id            INTEGER,
                sgw_account_id     INTEGER,
                max_bid            REAL NOT NULL,
                end_time           TEXT,
                snipe_at           TEXT NOT NULL,
                status             TEXT NOT NULL DEFAULT 'pending',
                lease_owner        TEXT,
                lease_until        TEXT,
                attempt_count      INTEGER NOT NULL DEFAULT 0,
                last_error         TEXT,
                updated_at         TEXT DEFAULT (datetime('now')),
                created_at         TEXT DEFAULT (datetime('now')),
                UNIQUE(watchlist_item_id)
            );

            CREATE INDEX IF NOT EXISTS idx_snipe_jobs_pending_at
                ON snipe_jobs(status, snipe_at);

            CREATE TABLE IF NOT EXISTS snipe_activity (
                id       INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id  TEXT,
                item_id  INTEGER,
                ts       TEXT DEFAULT (datetime('now')),
                line     TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_snipe_activity_user_ts
                ON snipe_activity(user_id, id DESC);
        """)

        # Seed default owner + env-backed SGW account
        row = conn.execute("SELECT id FROM users ORDER BY id LIMIT 1").fetchone()
        if not row:
            cur = conn.execute(
                "INSERT INTO users (email) VALUES (?)",
                ("owner@local",),
            )
            user_id = cur.lastrowid
        else:
            user_id = row["id"]

        acct = conn.execute(
            "SELECT id FROM sgw_accounts WHERE user_id = ? AND auth_source = 'env' LIMIT 1",
            (user_id,),
        ).fetchone()
        if not acct:
            cur = conn.execute(
                """
                INSERT INTO sgw_accounts (user_id, label, auth_source, status)
                VALUES (?, 'Default (env)', 'env', 'active')
                """,
                (user_id,),
            )
            account_id = cur.lastrowid
        else:
            account_id = acct["id"]

        conn.execute(
            """
            UPDATE watchlist
            SET user_id = COALESCE(user_id, ?),
                sgw_account_id = COALESCE(sgw_account_id, ?)
            """,
            (user_id, account_id),
        )

        # Backfill ebay_search onto watchlist from deals where missing
        conn.execute("""
            UPDATE watchlist
            SET ebay_search = (
                SELECT d.ebay_search FROM deals d WHERE d.item_id = watchlist.item_id
            )
            WHERE ebay_search IS NULL
              AND EXISTS (SELECT 1 FROM deals d WHERE d.item_id = watchlist.item_id AND d.ebay_search IS NOT NULL)
        """)

        # Migrate deals table to add skip_reason column
        deals_cols = {r["name"] for r in conn.execute("PRAGMA table_info(deals)").fetchall()}
        if "skip_reason" not in deals_cols:
            conn.execute("ALTER TABLE deals ADD COLUMN skip_reason TEXT")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS search_term_cache (
                cache_key    TEXT PRIMARY KEY,
                search_term  TEXT NOT NULL,
                source       TEXT DEFAULT 'auto',
                hit_count    INTEGER DEFAULT 1,
                last_used    TEXT DEFAULT (datetime('now')),
                created_at   TEXT DEFAULT (datetime('now'))
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS ebay_price_cache (
                cache_key   TEXT PRIMARY KEY,
                payload     TEXT NOT NULL,
                expires_at  TEXT NOT NULL,
                created_at  TEXT DEFAULT (datetime('now'))
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ebay_price_cache_expires "
            "ON ebay_price_cache (expires_at)"
        )

        # Seed cache from existing deal/watchlist search terms (once-ish; upsert is cheap)
        rows = conn.execute("""
            SELECT title, ebay_search FROM deals
            WHERE ebay_search IS NOT NULL AND trim(ebay_search) != '' AND title IS NOT NULL
            UNION
            SELECT title, ebay_search FROM watchlist
            WHERE ebay_search IS NOT NULL AND trim(ebay_search) != '' AND title IS NOT NULL
        """).fetchall()
        for row in rows:
            title, term = row["title"], row["ebay_search"]
            if not title or not term:
                continue
            tkey = "title:" + " ".join(title.lower().split())
            conn.execute("""
                INSERT INTO search_term_cache (cache_key, search_term, source, hit_count, last_used, created_at)
                VALUES (?, ?, 'seed', 1, datetime('now'), datetime('now'))
                ON CONFLICT(cache_key) DO NOTHING
            """, (tkey, term))
            # product fingerprint: brand+model-ish short terms only
            words = term.split()
            if 1 <= len(words) <= 3:
                pkey = "product:" + term.lower().strip()
                conn.execute("""
                    INSERT INTO search_term_cache (cache_key, search_term, source, hit_count, last_used, created_at)
                    VALUES (?, ?, 'seed', 1, datetime('now'), datetime('now'))
                    ON CONFLICT(cache_key) DO NOTHING
                """, (pkey, term))

        # Backfill durable snipe jobs for still-scheduled watchlist rows
        _backfill_snipe_jobs_conn(conn)


# ── Search term cache ──────────────────────────────────────────────────────

def upsert_search_term_cache(cache_key: str, search_term: str, source: str = "auto") -> None:
    with get_conn() as conn:
        conn.execute("""
            INSERT INTO search_term_cache (cache_key, search_term, source, hit_count, last_used, created_at)
            VALUES (?, ?, ?, 1, datetime('now'), datetime('now'))
            ON CONFLICT(cache_key) DO UPDATE SET
                search_term = excluded.search_term,
                source      = CASE
                    WHEN excluded.source = 'manual' THEN 'manual'
                    WHEN search_term_cache.source = 'manual' THEN search_term_cache.source
                    WHEN excluded.source = 'ai' THEN 'ai'
                    WHEN search_term_cache.source = 'ai' THEN search_term_cache.source
                    ELSE excluded.source
                END,
                hit_count   = search_term_cache.hit_count + 1,
                last_used   = datetime('now')
        """, (cache_key, search_term, source))


def get_search_term_cache(cache_key: str) -> Optional[Dict]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM search_term_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
        return dict(row) if row else None


def touch_search_term_cache(cache_key: str) -> None:
    with get_conn() as conn:
        conn.execute("""
            UPDATE search_term_cache
            SET hit_count = hit_count + 1, last_used = datetime('now')
            WHERE cache_key = ?
        """, (cache_key,))


# ── Deals ──────────────────────────────────────────────────────────────────

def upsert_deal(deal: Dict[str, Any]) -> None:
    with get_conn() as conn:
        conn.execute("""
            INSERT INTO deals (
                item_id, title, sgw_url, current_bid, shipping_est, end_time,
                seller_id, image_url, keyword, ebay_median, ebay_low, ebay_high,
                ebay_sold_count, ebay_search, profit, margin, status, last_updated
            ) VALUES (
                :item_id, :title, :sgw_url, :current_bid, :shipping_est, :end_time,
                :seller_id, :image_url, :keyword, :ebay_median, :ebay_low, :ebay_high,
                :ebay_sold_count, :ebay_search, :profit, :margin, 'active', datetime('now')
            )
            ON CONFLICT(item_id) DO UPDATE SET
                current_bid     = excluded.current_bid,
                end_time        = excluded.end_time,
                shipping_est    = excluded.shipping_est,
                ebay_median     = excluded.ebay_median,
                ebay_low        = excluded.ebay_low,
                ebay_high       = excluded.ebay_high,
                ebay_sold_count = excluded.ebay_sold_count,
                ebay_search     = excluded.ebay_search,
                profit          = excluded.profit,
                margin          = excluded.margin,
                skip_reason     = NULL,
                status          = 'active',
                last_updated    = datetime('now')
        """, deal)


def upsert_skipped(item: Dict[str, Any]) -> None:
    """Store analysis for items that were checked but didn't qualify as deals.

    Never overwrite an existing active deal — a later skip (e.g. bid-floor
    mismatch on a favorites re-scan) must not hide a previously found deal.
    """
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT status FROM deals WHERE item_id = ?", (item["item_id"],)
        ).fetchone()
        if existing and existing["status"] == "active":
            return
        conn.execute("""
            INSERT INTO deals (
                item_id, title, sgw_url, current_bid, shipping_est, end_time,
                seller_id, image_url, keyword, ebay_median, ebay_low, ebay_high,
                ebay_sold_count, ebay_search, profit, margin, status, skip_reason, last_updated
            ) VALUES (
                :item_id, :title, :sgw_url, :current_bid, :shipping_est, :end_time,
                :seller_id, :image_url, :keyword, :ebay_median, :ebay_low, :ebay_high,
                :ebay_sold_count, :ebay_search, :profit, :margin, 'skipped', :skip_reason, datetime('now')
            )
            ON CONFLICT(item_id) DO UPDATE SET
                title            = excluded.title,
                current_bid      = excluded.current_bid,
                shipping_est     = excluded.shipping_est,
                end_time         = excluded.end_time,
                image_url        = excluded.image_url,
                keyword          = excluded.keyword,
                ebay_median      = excluded.ebay_median,
                ebay_low         = excluded.ebay_low,
                ebay_high        = excluded.ebay_high,
                ebay_sold_count  = excluded.ebay_sold_count,
                ebay_search      = excluded.ebay_search,
                profit           = excluded.profit,
                margin           = excluded.margin,
                skip_reason      = excluded.skip_reason,
                status           = 'skipped',
                last_updated     = datetime('now')
        """, item)


# Favorites "Check eBay Prices" stores enrichment rows under this keyword.
# They must not appear on the Deals page or be wiped by keyword-scan stale marking.
FAVORITE_KEYWORD = "⭐ favorite"


def get_deals(
    min_profit: float = 0,
    min_margin: float = 0,
    status: str = "active",
    limit: int = 100,
    offset: int = 0,
) -> List[Dict]:
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT * FROM deals
            WHERE profit >= ? AND margin >= ? AND status = ?
              AND (keyword IS NULL OR keyword != ?)
            ORDER BY profit DESC
            LIMIT ? OFFSET ?
        """, (min_profit, min_margin, status, FAVORITE_KEYWORD, limit, offset)).fetchall()
    return [dict(r) for r in rows]


def get_shipping_quotes(user_id: UserId, zip_code: str, item_ids: List[int]) -> Dict[int, float]:
    """ZIP shipping estimates already fetched from ShopGoodwill."""
    if not item_ids or not zip_code:
        return {}
    placeholders = ",".join("?" * len(item_ids))
    params: List[Any] = [str(user_id), zip_code, *item_ids]
    with get_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT item_id, amount FROM shipping_quotes
            WHERE user_id = ? AND zip = ? AND item_id IN ({placeholders})
            """,
            params,
        ).fetchall()
    out: Dict[int, float] = {}
    for row in rows:
        try:
            out[int(row["item_id"])] = float(row["amount"])
        except (TypeError, ValueError, KeyError):
            continue
    return out


def save_shipping_quote(user_id: UserId, item_id: int, zip_code: str, amount: float) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO shipping_quotes (user_id, item_id, zip, amount)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (user_id, item_id, zip) DO UPDATE SET amount = excluded.amount
            """,
            (str(user_id), item_id, zip_code, amount),
        )


def get_deals_by_ids(item_ids: List[int]) -> List[Dict]:
    """Fetch deals/skipped records by item ID with no profit or status filter."""
    if not item_ids:
        return []
    placeholders = ",".join("?" * len(item_ids))
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM deals WHERE item_id IN ({placeholders})",
            item_ids,
        ).fetchall()
    return [dict(r) for r in rows]


def count_deals(
    min_profit: float = 0,
    min_margin: float = 0,
    status: str = "active",
) -> int:
    with get_conn() as conn:
        row = conn.execute("""
            SELECT COUNT(*) AS n FROM deals
            WHERE profit >= ? AND margin >= ? AND status = ?
              AND (keyword IS NULL OR keyword != ?)
        """, (min_profit, min_margin, status, FAVORITE_KEYWORD)).fetchone()
    return int(row["n"]) if row else 0


def mark_deals_stale(active_item_ids: List[int]) -> None:
    """Mark deals no longer in scan results as ended.

    Skips favorite-enrichment rows so a keyword/browse scan doesn't wipe
    Favorites page analysis. An empty active set ends every non-favorite
    deal — used when a user-triggered scan finds nothing / clears filters.
    """
    with get_conn() as conn:
        if not active_item_ids:
            conn.execute(
                """
                UPDATE deals SET status = 'ended'
                WHERE status = 'active'
                  AND (keyword IS NULL OR keyword != ?)
                """,
                (FAVORITE_KEYWORD,),
            )
            return
        placeholders = ",".join("?" * len(active_item_ids))
        conn.execute(f"""
            UPDATE deals SET status = 'ended'
            WHERE status = 'active'
              AND (keyword IS NULL OR keyword != ?)
              AND item_id NOT IN ({placeholders})
        """, [FAVORITE_KEYWORD, *active_item_ids])


def reactivate_prematurely_ended_deals() -> int:
    """Re-open deals marked ended while their auction is still live.

    Used to heal rows wiped by site-wide browse stale-marking (a sample of
    listings incorrectly treated as the full active inventory).
    """
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with get_conn() as conn:
        cur = conn.execute(
            """
            UPDATE deals
            SET status = 'active'
            WHERE status = 'ended'
              AND (keyword IS NULL OR keyword != ?)
              AND end_time IS NOT NULL
              AND REPLACE(REPLACE(end_time, ' ', 'T'), '+00:00', 'Z') > ?
            """,
            (FAVORITE_KEYWORD, now),
        )
        return cur.rowcount


def expire_past_deals() -> int:
    """Mark active deals whose end_time is in the past as ended."""
    with get_conn() as conn:
        # end_time is stored as ISO UTC (often with Z). Compare lexicographically
        # against current UTC ISO so we don't need SQLite datetime parsing quirks.
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        cur = conn.execute(
            """
            UPDATE deals
            SET status = 'ended'
            WHERE status = 'active'
              AND end_time IS NOT NULL
              AND REPLACE(REPLACE(end_time, ' ', 'T'), '+00:00', 'Z') <= ?
            """,
            (now,),
        )
        return cur.rowcount


def end_long_horizon_deals(max_days: int = 14) -> int:
    """End active deals whose end_time is farther out than a normal SGW auction.

    Pure Buy Now listings often carry 30–150+ day listing expiry dates. When
    auctions_only is on, drop those so Deals stays sniper-relevant.
    """
    cutoff = (
        datetime.now(timezone.utc) + timedelta(days=max_days)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    with get_conn() as conn:
        cur = conn.execute(
            """
            UPDATE deals
            SET status = 'ended'
            WHERE status = 'active'
              AND (keyword IS NULL OR keyword != ?)
              AND end_time IS NOT NULL
              AND REPLACE(REPLACE(end_time, ' ', 'T'), '+00:00', 'Z') > ?
            """,
            (FAVORITE_KEYWORD, cutoff),
        )
        return cur.rowcount


# ── Watchlist ───────────────────────────────────────────────────────────────

def add_to_watchlist(item: Dict[str, Any]) -> None:
    if using_postgres():
        user_id = item.get("user_id")
        if not user_id:
            raise ValueError("user_id required")
        sgw_account_id = item.get("sgw_account_id") or get_primary_sgw_account_id(user_id)
        with get_conn() as conn:
            conn.execute(
                """
                INSERT INTO watchlist (
                    user_id, item_id, sgw_account_id, title, max_bid, current_bid, end_time,
                    sgw_url, image_url, ebay_median, profit, ebay_search, bid_count
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                ON CONFLICT (user_id, item_id) DO UPDATE SET
                    max_bid = EXCLUDED.max_bid,
                    current_bid = EXCLUDED.current_bid,
                    end_time = EXCLUDED.end_time,
                    sgw_url = COALESCE(EXCLUDED.sgw_url, watchlist.sgw_url),
                    image_url = COALESCE(EXCLUDED.image_url, watchlist.image_url),
                    ebay_median = COALESCE(EXCLUDED.ebay_median, watchlist.ebay_median),
                    profit = COALESCE(EXCLUDED.profit, watchlist.profit),
                    ebay_search = COALESCE(EXCLUDED.ebay_search, watchlist.ebay_search),
                    sgw_account_id = COALESCE(EXCLUDED.sgw_account_id, watchlist.sgw_account_id),
                    bid_count = COALESCE(EXCLUDED.bid_count, watchlist.bid_count),
                    sniper_status = 'scheduled'
                """,
                (
                    str(user_id),
                    item["item_id"],
                    sgw_account_id,
                    item["title"],
                    item["max_bid"],
                    item.get("current_bid"),
                    item.get("end_time"),
                    item.get("sgw_url"),
                    item.get("image_url"),
                    item.get("ebay_median"),
                    item.get("profit"),
                    item.get("ebay_search"),
                    item.get("bid_count"),
                ),
            )
        return

    owner = get_default_owner()
    payload = {
        **item,
        "user_id": item.get("user_id") or owner["user_id"],
        "sgw_account_id": item.get("sgw_account_id") or owner["sgw_account_id"],
    }
    payload["bid_count"] = item.get("bid_count")
    with get_conn() as conn:
        conn.execute("""
            INSERT INTO watchlist (
                item_id, title, max_bid, current_bid, end_time,
                sgw_url, image_url, ebay_median, profit, ebay_search,
                user_id, sgw_account_id, bid_count
            ) VALUES (
                :item_id, :title, :max_bid, :current_bid, :end_time,
                :sgw_url, :image_url, :ebay_median, :profit, :ebay_search,
                :user_id, :sgw_account_id, :bid_count
            )
            ON CONFLICT(item_id) DO UPDATE SET
                title = excluded.title,
                max_bid = excluded.max_bid,
                current_bid = excluded.current_bid,
                end_time = excluded.end_time,
                sgw_url = COALESCE(excluded.sgw_url, watchlist.sgw_url),
                image_url = COALESCE(excluded.image_url, watchlist.image_url),
                ebay_median = COALESCE(excluded.ebay_median, watchlist.ebay_median),
                profit = COALESCE(excluded.profit, watchlist.profit),
                ebay_search = COALESCE(excluded.ebay_search, watchlist.ebay_search),
                user_id = excluded.user_id,
                sgw_account_id = COALESCE(excluded.sgw_account_id, watchlist.sgw_account_id),
                bid_count = COALESCE(excluded.bid_count, watchlist.bid_count),
                sniper_status = 'scheduled'
        """, payload)


def backfill_watchlist_from_deals() -> int:
    """Copy image/eBay fields from deals onto watchlist rows that are missing them."""
    with get_conn() as conn:
        cur = conn.execute("""
            UPDATE watchlist
            SET
                image_url = COALESCE(
                    watchlist.image_url,
                    (SELECT d.image_url FROM deals d WHERE d.item_id = watchlist.item_id)
                ),
                ebay_median = COALESCE(
                    watchlist.ebay_median,
                    (SELECT d.ebay_median FROM deals d WHERE d.item_id = watchlist.item_id)
                ),
                profit = COALESCE(
                    watchlist.profit,
                    (SELECT d.profit FROM deals d WHERE d.item_id = watchlist.item_id)
                ),
                ebay_search = COALESCE(
                    watchlist.ebay_search,
                    (SELECT d.ebay_search FROM deals d WHERE d.item_id = watchlist.item_id)
                )
            WHERE
                (image_url IS NULL OR ebay_median IS NULL OR profit IS NULL OR ebay_search IS NULL)
                AND EXISTS (SELECT 1 FROM deals d WHERE d.item_id = watchlist.item_id)
        """)
        return cur.rowcount


def sync_ebay_search_to_titles() -> int:
    """Fill empty ebay_search from the listing title. Never overwrite a custom term."""
    with get_conn() as conn:
        deals = conn.execute("""
            UPDATE deals
            SET ebay_search = TRIM(title)
            WHERE title IS NOT NULL AND TRIM(title) != ''
              AND (ebay_search IS NULL OR TRIM(ebay_search) = '')
        """)
        watch = conn.execute("""
            UPDATE watchlist
            SET ebay_search = TRIM(title)
            WHERE title IS NOT NULL AND TRIM(title) != ''
              AND (ebay_search IS NULL OR TRIM(ebay_search) = '')
        """)
        return (deals.rowcount or 0) + (watch.rowcount or 0)


def update_watchlist_pricing(
    item_id: int,
    ebay_median: float,
    profit: float,
    ebay_search: str,
) -> None:
    with get_conn() as conn:
        conn.execute(
            """UPDATE watchlist SET ebay_median = ?, profit = ?, ebay_search = ?
               WHERE item_id = ?""",
            (ebay_median, profit, ebay_search, item_id),
        )


def get_watchlist(user_id: Optional[UserId] = None) -> List[Dict]:
    with get_conn() as conn:
        if using_postgres() and user_id is not None:
            rows = conn.execute(
                """
                SELECT * FROM watchlist
                WHERE user_id = ?
                ORDER BY added_at DESC, item_id DESC
                """,
                (str(user_id),),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM watchlist ORDER BY added_at DESC, item_id DESC"
            ).fetchall()
    return [dict(r) for r in rows]


def remove_from_watchlist(item_id: int, user_id: Optional[UserId] = None) -> None:
    with get_conn() as conn:
        if using_postgres() and user_id is not None:
            wl = conn.execute(
                "SELECT id FROM watchlist WHERE user_id = ? AND item_id = ?",
                (str(user_id), item_id),
            ).fetchone()
            if wl:
                conn.execute(
                    """
                    UPDATE snipe_jobs
                    SET status = 'cancelled', updated_at = now(),
                        lease_owner = NULL, lease_until = NULL
                    WHERE watchlist_id = ? AND status IN ('pending', 'leased')
                    """,
                    (wl["id"],),
                )
                conn.execute(
                    "DELETE FROM watchlist WHERE id = ?",
                    (wl["id"],),
                )
            return
        conn.execute(
            """
            UPDATE snipe_jobs
            SET status = 'cancelled', updated_at = datetime('now'),
                lease_owner = NULL, lease_until = NULL
            WHERE watchlist_item_id = ? AND status IN ('pending', 'leased')
            """,
            (item_id,),
        )
        conn.execute("DELETE FROM watchlist WHERE item_id = ?", (item_id,))


def update_watchlist_max_bid(item_id: int, max_bid: float, user_id: Optional[UserId] = None) -> None:
    with get_conn() as conn:
        if using_postgres() and user_id is not None:
            conn.execute(
                "UPDATE watchlist SET max_bid = ? WHERE user_id = ? AND item_id = ?",
                (max_bid, str(user_id), item_id),
            )
            row = conn.execute(
                "SELECT id, end_time, user_id, sgw_account_id FROM watchlist WHERE user_id = ? AND item_id = ?",
                (str(user_id), item_id),
            ).fetchone()
        else:
            conn.execute(
                "UPDATE watchlist SET max_bid = ? WHERE item_id = ?",
                (max_bid, item_id),
            )
            row = conn.execute(
                "SELECT end_time, user_id, sgw_account_id FROM watchlist WHERE item_id = ?",
                (item_id,),
            ).fetchone()
    if row:
        upsert_snipe_job(
            item_id,
            max_bid,
            row["end_time"],
            user_id=row["user_id"],
            sgw_account_id=row.get("sgw_account_id"),
            watchlist_id=row.get("id"),
        )


def update_watchlist_live_bid(
    item_id: int,
    current_bid: float,
    end_time: Optional[str] = None,
) -> None:
    """Refresh the live auction price (and optionally end time) on a watchlist row."""
    with get_conn() as conn:
        if end_time is not None:
            conn.execute(
                "UPDATE watchlist SET current_bid = ?, end_time = ? WHERE item_id = ?",
                (current_bid, end_time, item_id),
            )
        else:
            conn.execute(
                "UPDATE watchlist SET current_bid = ? WHERE item_id = ?",
                (current_bid, item_id),
            )
        row = conn.execute(
            "SELECT max_bid, end_time, user_id, sgw_account_id, sniper_status FROM watchlist WHERE item_id = ?",
            (item_id,),
        ).fetchone()
    if row and (row["sniper_status"] or "scheduled").lower() == "scheduled":
        upsert_snipe_job(
            item_id,
            float(row["max_bid"]),
            row["end_time"],
            user_id=row["user_id"],
            sgw_account_id=row["sgw_account_id"],
        )


def update_watchlist_bid_count(
    item_id: int,
    bid_count: int,
    user_id: Optional[UserId] = None,
) -> None:
    with get_conn() as conn:
        if using_postgres() and user_id is not None:
            conn.execute(
                "UPDATE watchlist SET bid_count = ? WHERE user_id = ? AND item_id = ?",
                (bid_count, str(user_id), item_id),
            )
        else:
            conn.execute(
                "UPDATE watchlist SET bid_count = ? WHERE item_id = ?",
                (bid_count, item_id),
            )


def update_watchlist_note(
    item_id: int,
    note: Optional[str],
    user_id: Optional[UserId] = None,
) -> None:
    with get_conn() as conn:
        if using_postgres() and user_id is not None:
            conn.execute(
                "UPDATE watchlist SET note = ? WHERE user_id = ? AND item_id = ?",
                (note, str(user_id), item_id),
            )
        else:
            conn.execute(
                "UPDATE watchlist SET note = ? WHERE item_id = ?",
                (note, item_id),
            )


def update_watchlist_status(item_id: int, status: str, user_id: Optional[UserId] = None) -> None:
    with get_conn() as conn:
        if using_postgres() and user_id is not None:
            conn.execute(
                "UPDATE watchlist SET sniper_status = ? WHERE user_id = ? AND item_id = ?",
                (status, str(user_id), item_id),
            )
        else:
            conn.execute(
                "UPDATE watchlist SET sniper_status = ? WHERE item_id = ?",
                (status, item_id),
            )


def update_watchlist_result(
    item_id: int,
    status: str,
    final_price: Optional[float],
    final_shipping: Optional[float],
    user_id: Optional[UserId] = None,
) -> None:
    with get_conn() as conn:
        if using_postgres() and user_id is not None:
            conn.execute(
                """
                UPDATE watchlist
                SET sniper_status = ?, final_price = ?, final_shipping = ?
                WHERE user_id = ? AND item_id = ?
                """,
                (status, final_price, final_shipping, str(user_id), item_id),
            )
        else:
            conn.execute(
                "UPDATE watchlist SET sniper_status = ?, final_price = ?, final_shipping = ? WHERE item_id = ?",
                (status, final_price, final_shipping, item_id),
            )


def update_watchlist_order(
    item_id: int,
    status: str,
    order_id: Optional[int] = None,
    final_price: Optional[float] = None,
    final_shipping: Optional[float] = None,
    handling_price: Optional[float] = None,
    tax: Optional[float] = None,
    tracking_number: Optional[str] = None,
    shipper_name: Optional[str] = None,
    due_date: Optional[str] = None,
) -> None:
    with get_conn() as conn:
        conn.execute("""
            UPDATE watchlist SET
                sniper_status   = ?,
                order_id        = COALESCE(?, order_id),
                final_price     = COALESCE(?, final_price),
                final_shipping  = COALESCE(?, final_shipping),
                handling_price  = COALESCE(?, handling_price),
                tax             = COALESCE(?, tax),
                tracking_number = COALESCE(?, tracking_number),
                shipper_name    = COALESCE(?, shipper_name),
                due_date        = COALESCE(?, due_date)
            WHERE item_id = ?
        """, (status, order_id, final_price, final_shipping,
              handling_price, tax, tracking_number, shipper_name,
              due_date, item_id))


# ── Multi-tenant seed + durable snipe jobs ──────────────────────────────────

def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_end_time_utc(end_time_str: Optional[str]) -> Optional[datetime]:
    """Parse watchlist/job end times (UTC ISO or naive Pacific) to aware UTC."""
    if not end_time_str:
        return None
    raw = str(end_time_str).strip()
    try:
        if raw.endswith("Z") or "+" in raw[10:] or raw.endswith("-00:00"):
            return datetime.fromisoformat(raw.replace("Z", "+00:00"))
        # Naive → treat as America/Los_Angeles (SGW favorite style)
        from zoneinfo import ZoneInfo
        fmt = "%Y-%m-%dT%H:%M:%S"
        if "." in raw:
            fmt += ".%f"
        dt = datetime.strptime(raw, fmt).replace(tzinfo=ZoneInfo("America/Los_Angeles"))
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def compute_snipe_at(end_time_str: Optional[str], snipe_seconds_before: int) -> Optional[str]:
    end_dt = parse_end_time_utc(end_time_str)
    if end_dt is None:
        return None
    snipe_at = end_dt - timedelta(seconds=clamp_snipe_seconds(snipe_seconds_before))
    return snipe_at.strftime("%Y-%m-%dT%H:%M:%SZ")


def get_default_owner() -> Dict[str, int]:
    """Return the seeded local owner user_id + env sgw_account_id."""
    if using_postgres():
        raise RuntimeError("get_default_owner is SQLite-only; pass user_id on Postgres")
    with get_conn() as conn:
        user = conn.execute("SELECT id FROM users ORDER BY id LIMIT 1").fetchone()
        if not user:
            cur = conn.execute("INSERT INTO users (email) VALUES (?)", ("owner@local",))
            user_id = cur.lastrowid
        else:
            user_id = user["id"]
        acct = conn.execute(
            "SELECT id FROM sgw_accounts WHERE user_id = ? AND auth_source = 'env' LIMIT 1",
            (user_id,),
        ).fetchone()
        if not acct:
            cur = conn.execute(
                """
                INSERT INTO sgw_accounts (user_id, label, auth_source, status)
                VALUES (?, 'Default (env)', 'env', 'active')
                """,
                (user_id,),
            )
            account_id = cur.lastrowid
        else:
            account_id = acct["id"]
    return {"user_id": int(user_id), "sgw_account_id": int(account_id)}


def get_sgw_account(account_id: int) -> Optional[Dict]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM sgw_accounts WHERE id = ?", (account_id,)
        ).fetchone()
    return dict(row) if row else None


def _snipe_seconds_before_conn(conn) -> int:
    if using_postgres():
        row = conn.execute(
            """
            SELECT snipe_seconds_before
            FROM user_settings
            ORDER BY updated_at DESC NULLS LAST
            LIMIT 1
            """
        ).fetchone()
        if row and row["snipe_seconds_before"] is not None:
            try:
                return int(row["snipe_seconds_before"])
            except (TypeError, ValueError):
                return SNIPE_SECONDS_DEFAULT
        return SNIPE_SECONDS_DEFAULT
    row = conn.execute(
        "SELECT value FROM settings WHERE key = 'snipe_seconds_before'"
    ).fetchone()
    if not row:
        return SNIPE_SECONDS_DEFAULT
    try:
        return clamp_snipe_seconds(json.loads(row["value"]))
    except Exception:
        return clamp_snipe_seconds(row["value"])


def _backfill_snipe_jobs_postgres(conn) -> int:
    """Create pending jobs for scheduled watchlist rows that lack one."""
    rows = conn.execute(
        """
        SELECT w.id AS watchlist_id, w.item_id, w.max_bid, w.end_time,
               w.user_id, w.sgw_account_id,
               COALESCE(us.snipe_seconds_before, 6) AS snipe_seconds_before
        FROM watchlist w
        LEFT JOIN user_settings us ON us.user_id = w.user_id
        WHERE LOWER(COALESCE(w.sniper_status, 'scheduled')) = 'scheduled'
        """
    ).fetchall()
    created = 0
    for w in rows:
        snipe_at = compute_snipe_at(w["end_time"], int(w["snipe_seconds_before"] or SNIPE_SECONDS_DEFAULT))
        if not snipe_at:
            continue
        existing = conn.execute(
            "SELECT id, status FROM snipe_jobs WHERE watchlist_id = ?",
            (w["watchlist_id"],),
        ).fetchone()
        if existing:
            if existing["status"] in ("pending", "leased"):
                conn.execute(
                    """
                    UPDATE snipe_jobs
                    SET max_bid = ?, end_time = ?, snipe_at = ?,
                        user_id = COALESCE(user_id, ?),
                        sgw_account_id = COALESCE(sgw_account_id, ?),
                        updated_at = now()
                    WHERE id = ?
                    """,
                    (
                        w["max_bid"],
                        w["end_time"],
                        snipe_at,
                        str(w["user_id"]) if w["user_id"] else None,
                        w["sgw_account_id"],
                        existing["id"],
                    ),
                )
            continue
        conn.execute(
            """
            INSERT INTO snipe_jobs (
                watchlist_id, item_id, user_id, sgw_account_id,
                max_bid, end_time, snipe_at, status, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', now())
            """,
            (
                w["watchlist_id"],
                w["item_id"],
                str(w["user_id"]),
                w["sgw_account_id"],
                w["max_bid"],
                w["end_time"],
                snipe_at,
            ),
        )
        created += 1
    return created


def _backfill_snipe_jobs_conn(conn) -> int:
    """Create pending jobs for scheduled watchlist rows that lack one."""
    if using_postgres():
        return _backfill_snipe_jobs_postgres(conn)
    snipe_secs = _snipe_seconds_before_conn(conn)
    owner_user = conn.execute("SELECT id FROM users ORDER BY id LIMIT 1").fetchone()
    owner_acct = conn.execute(
        "SELECT id FROM sgw_accounts WHERE auth_source = 'env' ORDER BY id LIMIT 1"
    ).fetchone()
    user_id = owner_user["id"] if owner_user else None
    account_id = owner_acct["id"] if owner_acct else None
    rows = conn.execute(
        """
        SELECT item_id, max_bid, end_time, user_id, sgw_account_id, sniper_status
        FROM watchlist
        WHERE LOWER(COALESCE(sniper_status, 'scheduled')) = 'scheduled'
        """
    ).fetchall()
    created = 0
    for w in rows:
        existing = conn.execute(
            "SELECT id, status FROM snipe_jobs WHERE watchlist_item_id = ?",
            (w["item_id"],),
        ).fetchone()
        snipe_at = compute_snipe_at(w["end_time"], snipe_secs)
        if not snipe_at:
            continue
        if existing:
            if existing["status"] in ("pending", "leased"):
                conn.execute(
                    """
                    UPDATE snipe_jobs
                    SET max_bid = ?, end_time = ?, snipe_at = ?,
                        user_id = COALESCE(user_id, ?),
                        sgw_account_id = COALESCE(sgw_account_id, ?),
                        updated_at = datetime('now')
                    WHERE id = ?
                    """,
                    (
                        w["max_bid"],
                        w["end_time"],
                        snipe_at,
                        w["user_id"] or user_id,
                        w["sgw_account_id"] or account_id,
                        existing["id"],
                    ),
                )
            continue
        conn.execute(
            """
            INSERT INTO snipe_jobs (
                watchlist_item_id, user_id, sgw_account_id,
                max_bid, end_time, snipe_at, status, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'pending', datetime('now'))
            """,
            (
                w["item_id"],
                w["user_id"] or user_id,
                w["sgw_account_id"] or account_id,
                w["max_bid"],
                w["end_time"],
                snipe_at,
            ),
        )
        created += 1
    return created


def backfill_snipe_jobs() -> int:
    with get_conn() as conn:
        return _backfill_snipe_jobs_conn(conn)


def upsert_snipe_job(
    item_id: int,
    max_bid: float,
    end_time: Optional[str],
    user_id: Optional[UserId] = None,
    sgw_account_id: Optional[int] = None,
    snipe_seconds_before: Optional[int] = None,
    watchlist_id: Optional[int] = None,
) -> Optional[int]:
    """Create or refresh a pending snipe job for a watchlist item."""
    if using_postgres():
        if user_id is None:
            raise ValueError("user_id required on Postgres")
        if snipe_seconds_before is None:
            settings = get_settings(user_id)
            snipe_seconds_before = clamp_snipe_seconds(
                settings.get("snipe_seconds_before", SNIPE_SECONDS_DEFAULT)
            )
        snipe_at = compute_snipe_at(end_time, int(snipe_seconds_before))
        if not snipe_at:
            return None
        if sgw_account_id is None:
            sgw_account_id = get_primary_sgw_account_id(user_id)
        with get_conn() as conn:
            if watchlist_id is None:
                wl = conn.execute(
                    "SELECT id, sgw_account_id FROM watchlist WHERE user_id = ? AND item_id = ?",
                    (str(user_id), item_id),
                ).fetchone()
                if not wl:
                    return None
                watchlist_id = wl["id"]
                sgw_account_id = sgw_account_id or wl.get("sgw_account_id")
            existing = conn.execute(
                "SELECT id, status FROM snipe_jobs WHERE watchlist_id = ?",
                (watchlist_id,),
            ).fetchone()
            if existing and existing["status"] in ("fired", "done"):
                return existing["id"]
            if existing:
                conn.execute(
                    """
                    UPDATE snipe_jobs SET
                        max_bid = ?, end_time = ?, snipe_at = ?,
                        user_id = ?, sgw_account_id = ?, item_id = ?,
                        status = CASE
                            WHEN status = 'cancelled' THEN 'pending'
                            WHEN status = 'leased' THEN status
                            ELSE 'pending'
                        END,
                        last_error = NULL,
                        updated_at = now()
                    WHERE id = ?
                    """,
                    (
                        max_bid, end_time, snipe_at,
                        str(user_id), sgw_account_id, item_id,
                        existing["id"],
                    ),
                )
                return existing["id"]
            row = conn.execute(
                """
                INSERT INTO snipe_jobs (
                    watchlist_id, item_id, user_id, sgw_account_id,
                    max_bid, end_time, snipe_at, status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', now())
                RETURNING id
                """,
                (watchlist_id, item_id, str(user_id), sgw_account_id, max_bid, end_time, snipe_at),
            ).fetchone()
            return int(row["id"])

    owner = get_default_owner()
    user_id = user_id or owner["user_id"]
    sgw_account_id = sgw_account_id or owner["sgw_account_id"]
    if snipe_seconds_before is None:
        settings = get_settings()
        snipe_seconds_before = clamp_snipe_seconds(
            settings.get("snipe_seconds_before", SNIPE_SECONDS_DEFAULT)
        )
    snipe_at = compute_snipe_at(end_time, int(snipe_seconds_before))
    if not snipe_at:
        return None

    with get_conn() as conn:
        existing = conn.execute(
            "SELECT id, status FROM snipe_jobs WHERE watchlist_item_id = ?",
            (item_id,),
        ).fetchone()
        if existing and existing["status"] in ("fired", "done"):
            return existing["id"]
        if existing:
            conn.execute(
                """
                UPDATE snipe_jobs SET
                    max_bid = ?, end_time = ?, snipe_at = ?,
                    user_id = ?, sgw_account_id = ?,
                    status = CASE
                        WHEN status = 'cancelled' THEN 'pending'
                        WHEN status = 'leased' THEN status
                        ELSE 'pending'
                    END,
                    last_error = NULL,
                    updated_at = datetime('now')
                WHERE id = ?
                """,
                (max_bid, end_time, snipe_at, user_id, sgw_account_id, existing["id"]),
            )
            return existing["id"]
        cur = conn.execute(
            """
            INSERT INTO snipe_jobs (
                watchlist_item_id, user_id, sgw_account_id,
                max_bid, end_time, snipe_at, status, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'pending', datetime('now'))
            """,
            (item_id, user_id, sgw_account_id, max_bid, end_time, snipe_at),
        )
        return cur.lastrowid


def cancel_snipe_job(item_id: int, user_id: Optional[UserId] = None) -> None:
    with get_conn() as conn:
        if using_postgres() and user_id is not None:
            conn.execute(
                """
                UPDATE snipe_jobs
                SET status = 'cancelled', updated_at = now(),
                    lease_owner = NULL, lease_until = NULL
                WHERE item_id = ? AND user_id = ? AND status IN ('pending', 'leased')
                """,
                (item_id, str(user_id)),
            )
            return
        conn.execute(
            """
            UPDATE snipe_jobs
            SET status = 'cancelled', updated_at = datetime('now'),
                lease_owner = NULL, lease_until = NULL
            WHERE watchlist_item_id = ? AND status IN ('pending', 'leased')
            """,
            (item_id,),
        )


def refresh_pending_snipe_times(
    snipe_seconds_before: Optional[int] = None,
    user_id: Optional[UserId] = None,
) -> int:
    """Recompute snipe_at for pending jobs (e.g. after a settings change)."""
    if snipe_seconds_before is None:
        snipe_seconds_before = clamp_snipe_seconds(
            get_settings(user_id).get("snipe_seconds_before", SNIPE_SECONDS_DEFAULT)
        )
    with get_conn() as conn:
        if using_postgres() and user_id is not None:
            rows = conn.execute(
                "SELECT id, end_time FROM snipe_jobs WHERE status = 'pending' AND user_id = ?",
                (str(user_id),),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, end_time FROM snipe_jobs WHERE status = 'pending'"
            ).fetchall()
        n = 0
        for r in rows:
            snipe_at = compute_snipe_at(r["end_time"], int(snipe_seconds_before))
            if not snipe_at:
                continue
            conn.execute(
                """
                UPDATE snipe_jobs SET snipe_at = ?, updated_at = datetime('now')
                WHERE id = ?
                """,
                (snipe_at, r["id"]),
            )
            n += 1
    return n


def reclaim_expired_snipe_leases() -> int:
    """Return leased jobs whose lease expired back to pending."""
    now = _utcnow_iso()
    with get_conn() as conn:
        cur = conn.execute(
            """
            UPDATE snipe_jobs
            SET status = 'pending', lease_owner = NULL, lease_until = NULL,
                updated_at = datetime('now')
            WHERE status = 'leased'
              AND lease_until IS NOT NULL
              AND lease_until < ?
            """,
            (now,),
        )
        return cur.rowcount


def soonest_pending_snipe_seconds() -> Optional[float]:
    """Seconds until the soonest pending snipe_at (None if none)."""
    now = datetime.now(timezone.utc)
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT snipe_at FROM snipe_jobs
            WHERE status = 'pending'
            ORDER BY snipe_at ASC
            LIMIT 1
            """
        ).fetchone()
    if not row or not row["snipe_at"]:
        return None
    dt = parse_end_time_utc(row["snipe_at"])
    if dt is None:
        return None
    return (dt - now).total_seconds()


def list_watchlist_user_ids() -> List[str]:
    """Distinct owners with watchlist rows (empty on SQLite single-tenant)."""
    if not using_postgres():
        return []
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT user_id FROM watchlist WHERE user_id IS NOT NULL"
        ).fetchall()
    return [str(r["user_id"]) for r in rows]


def count_pending_snipe_jobs(user_id: Optional[UserId] = None) -> int:
    with get_conn() as conn:
        if using_postgres() and user_id is not None:
            row = conn.execute(
                """
                SELECT COUNT(*) AS n FROM snipe_jobs
                WHERE status IN ('pending', 'leased') AND user_id = ?
                """,
                (str(user_id),),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM snipe_jobs WHERE status IN ('pending', 'leased')"
            ).fetchone()
    return int(row["n"]) if row else 0


def claim_due_snipe_jobs(
    worker_id: str,
    lease_seconds: int = 60,
    look_ahead_seconds: int = 2,
    limit: int = 10,
) -> List[Dict]:
    """
    Atomically claim pending jobs whose snipe_at is due (or within look_ahead).
    Returns claimed job dicts.
    """
    now = datetime.now(timezone.utc)
    due_before = (now + timedelta(seconds=look_ahead_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
    lease_until = (now + timedelta(seconds=lease_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
    claimed: List[Dict] = []

    with get_conn() as conn:
        # Reclaim stale leases first
        conn.execute(
            """
            UPDATE snipe_jobs
            SET status = 'pending', lease_owner = NULL, lease_until = NULL,
                updated_at = datetime('now')
            WHERE status = 'leased'
              AND lease_until IS NOT NULL
              AND lease_until < ?
            """,
            (_utcnow_iso(),),
        )
        rows = conn.execute(
            """
            SELECT * FROM snipe_jobs
            WHERE status = 'pending'
              AND snipe_at <= ?
            ORDER BY snipe_at ASC
            LIMIT ?
            """,
            (due_before, limit),
        ).fetchall()
        for r in rows:
            cur = conn.execute(
                """
                UPDATE snipe_jobs
                SET status = 'leased',
                    lease_owner = ?,
                    lease_until = ?,
                    attempt_count = attempt_count + 1,
                    updated_at = datetime('now')
                WHERE id = ? AND status = 'pending'
                """,
                (worker_id, lease_until, r["id"]),
            )
            if cur.rowcount:
                job = dict(r)
                job["status"] = "leased"
                job["lease_owner"] = worker_id
                job["lease_until"] = lease_until
                job["attempt_count"] = int(r["attempt_count"] or 0) + 1
                # Normalize SGW item id across SQLite (watchlist_item_id) and Postgres (item_id)
                if job.get("item_id") is None and job.get("watchlist_item_id") is not None:
                    job["item_id"] = job["watchlist_item_id"]
                claimed.append(job)
    return claimed


def complete_snipe_job(
    job_id: int,
    status: str = "done",
    last_error: Optional[str] = None,
) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE snipe_jobs
            SET status = ?, last_error = ?, lease_owner = NULL, lease_until = NULL,
                updated_at = datetime('now')
            WHERE id = ?
            """,
            (status, last_error, job_id),
        )


def release_snipe_job(job_id: int, last_error: Optional[str] = None, retry: bool = True) -> None:
    """Release a lease — retry as pending or mark done with error."""
    with get_conn() as conn:
        if retry:
            conn.execute(
                """
                UPDATE snipe_jobs
                SET status = 'pending', last_error = ?, lease_owner = NULL,
                    lease_until = NULL, updated_at = datetime('now')
                WHERE id = ?
                """,
                (last_error, job_id),
            )
        else:
            conn.execute(
                """
                UPDATE snipe_jobs
                SET status = 'done', last_error = ?, lease_owner = NULL,
                    lease_until = NULL, updated_at = datetime('now')
                WHERE id = ?
                """,
                (last_error, job_id),
            )


def mark_snipe_job_fired(job_id: int) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE snipe_jobs
            SET status = 'fired', updated_at = datetime('now')
            WHERE id = ?
            """,
            (job_id,),
        )


def get_snipe_job_for_item(item_id: int, user_id: Optional[UserId] = None) -> Optional[Dict]:
    with get_conn() as conn:
        if using_postgres():
            if user_id is not None:
                row = conn.execute(
                    "SELECT * FROM snipe_jobs WHERE item_id = ? AND user_id = ? ORDER BY id DESC LIMIT 1",
                    (item_id, str(user_id)),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM snipe_jobs WHERE item_id = ? ORDER BY id DESC LIMIT 1",
                    (item_id,),
                ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM snipe_jobs WHERE watchlist_item_id = ?",
                (item_id,),
            ).fetchone()
    return dict(row) if row else None


# ── Settings ────────────────────────────────────────────────────────────────

_USER_SETTING_KEYS = {
    "snipe_seconds_before",
    "your_zip_code",
    "zip_confirmed",
    "ebay_fee_pct",
    "ebay_resale_shipping",
    "ebay_display_mode",
    "ebay_days_back",
}

DEFAULT_ZIP = "90210"


def shipping_zip_ready(settings: Dict[str, Any]) -> tuple:
    """Return (zip, ready). The default 90210 is not a saved ZIP until the user saves it."""
    zip_code = str((settings or {}).get("your_zip_code") or "").strip()
    flag = (settings or {}).get("zip_confirmed")
    confirmed = flag in (True, 1, "1", "true", "True")
    if confirmed and zip_code:
        return zip_code, True
    if zip_code and zip_code != DEFAULT_ZIP:
        return zip_code, True
    return zip_code, False


def get_settings(user_id: Optional[UserId] = None) -> Dict[str, Any]:
    """Merge app-wide + per-user settings (Postgres) or legacy settings table (SQLite)."""
    result: Dict[str, Any] = {}
    with get_conn() as conn:
        if using_postgres():
            rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
            for row in rows:
                try:
                    result[row["key"]] = json.loads(row["value"])
                except (json.JSONDecodeError, TypeError):
                    result[row["key"]] = row["value"]
            if user_id is not None:
                us = conn.execute(
                    "SELECT * FROM user_settings WHERE user_id = ?",
                    (str(user_id),),
                ).fetchone()
                if us:
                    for k in _USER_SETTING_KEYS:
                        if k in us and us[k] is not None:
                            result[k] = us[k]
                else:
                    # defaults
                    result.setdefault("snipe_seconds_before", SNIPE_SECONDS_DEFAULT)
                    result.setdefault("your_zip_code", DEFAULT_ZIP)
                    result.setdefault("zip_confirmed", False)
                    result.setdefault("ebay_fee_pct", 13)
                    result.setdefault("ebay_resale_shipping", 7)
                    result.setdefault("ebay_display_mode", "net")
                    result.setdefault("ebay_days_back", 90)
        else:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
            for row in rows:
                try:
                    result[row["key"]] = json.loads(row["value"])
                except (json.JSONDecodeError, TypeError):
                    result[row["key"]] = row["value"]
    result["snipe_seconds_before"] = clamp_snipe_seconds(
        result.get("snipe_seconds_before", SNIPE_SECONDS_DEFAULT)
    )
    result["scan_keywords"] = _coerce_str_list(result.get("scan_keywords"))
    result["scan_category_ids"] = _coerce_int_list(result.get("scan_category_ids"))
    return result


def _coerce_str_list(value: Any) -> List[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return [str(v).strip() for v in parsed if str(v).strip()]
        except (json.JSONDecodeError, TypeError):
            pass
        return [p.strip() for p in value.split(",") if p.strip()]
    return []


def _coerce_int_list(value: Any) -> List[int]:
    items = value if isinstance(value, list) else _coerce_str_list(value)
    out: List[int] = []
    for v in items:
        try:
            out.append(int(v))
        except (TypeError, ValueError):
            continue
    return out


def update_setting(key: str, value: Any, user_id: Optional[UserId] = None) -> None:
    if key == "snipe_seconds_before":
        value = clamp_snipe_seconds(value)
    with get_conn() as conn:
        if using_postgres():
            if key in _USER_SETTING_KEYS:
                if user_id is None:
                    raise ValueError(f"{key} requires user_id")
                # Ensure row exists
                conn.execute(
                    "INSERT INTO user_settings (user_id) VALUES (?) ON CONFLICT (user_id) DO NOTHING",
                    (str(user_id),),
                )
                if key == "your_zip_code":
                    zip_value = str(value or "").strip()
                    conn.execute(
                        """
                        UPDATE user_settings
                        SET your_zip_code = ?, zip_confirmed = ?, updated_at = now()
                        WHERE user_id = ?
                        """,
                        (zip_value, bool(zip_value), str(user_id)),
                    )
                else:
                    conn.execute(
                        f"UPDATE user_settings SET {key} = ?, updated_at = now() WHERE user_id = ?",
                        (value, str(user_id)),
                    )
            else:
                conn.execute(
                    """
                    INSERT INTO app_settings (key, value) VALUES (?, ?)
                    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
                    """,
                    (key, json.dumps(value)),
                )
        else:
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                (key, json.dumps(value)),
            )
            if key == "your_zip_code":
                zip_value = str(value or "").strip()
                conn.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                    ("zip_confirmed", json.dumps(bool(zip_value))),
                )


def ensure_user_profile(user_id: UserId, email: Optional[str] = None) -> None:
    """Idempotent profile + settings bootstrap (service role)."""
    if not using_postgres():
        return
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO profiles (id, email) VALUES (?, ?)
            ON CONFLICT (id) DO UPDATE SET
              email = COALESCE(EXCLUDED.email, profiles.email),
              updated_at = now()
            """,
            (str(user_id), email),
        )
        conn.execute(
            "INSERT INTO user_settings (user_id) VALUES (?) ON CONFLICT (user_id) DO NOTHING",
            (str(user_id),),
        )


def get_billing_profile(user_id: UserId) -> Optional[Dict]:
    if not using_postgres():
        return {
            "id": str(user_id),
            "plan": "standard",
            "has_payment_method": True,
            "billing_blocked": False,
            "stripe_subscription_status": None,
            "stripe_customer_id": None,
            "billing_comped": False,
        }
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT id, email, plan, stripe_customer_id, stripe_subscription_id,
                   stripe_subscription_status, has_payment_method, billing_blocked,
                   billing_comped, tos_accepted_at
            FROM profiles WHERE id = ?
            """,
            (str(user_id),),
        ).fetchone()
    return dict(row) if row else None


def profile_is_pro(profile: Optional[Dict]) -> bool:
    """Pro waives the success fee. A comped account is Pro with no subscription."""
    if not profile:
        return False
    if profile.get("billing_comped"):
        return True
    plan = (profile.get("plan") or "").lower()
    sub = (profile.get("stripe_subscription_status") or "").lower()
    return plan == "pro" and sub in ("active", "trialing")


def accept_tos(user_id: UserId) -> None:
    if not using_postgres():
        return
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE profiles
            SET tos_accepted_at = COALESCE(tos_accepted_at, now()),
                updated_at = now()
            WHERE id = ?
            """,
            (str(user_id),),
        )


def user_can_snipe(user_id: UserId) -> Dict[str, Any]:
    """Whether this user may queue a *new* snipe. Existing jobs keep firing."""
    if not using_postgres():
        return {"ok": True, "reason": None}
    profile = get_billing_profile(user_id)
    if not profile:
        return {"ok": False, "reason": "Complete billing setup at /pricing"}
    if profile.get("billing_blocked"):
        return {"ok": False, "reason": "Payment past due — update billing at /pricing"}
    if profile_is_pro(profile):
        return {"ok": True, "reason": None}
    if profile.get("has_payment_method"):
        return {"ok": True, "reason": None}
    return {
        "ok": False,
        "reason": "Add a payment method or upgrade to Pro before queuing snipes",
    }


def upsert_win_fee(
    *,
    user_id: UserId,
    item_id: int,
    hammer_cents: int,
    fee_cents: int,
    status: str,
) -> Optional[Dict]:
    if not using_postgres():
        return None
    with get_conn() as conn:
        row = conn.execute(
            """
            INSERT INTO win_fees (user_id, item_id, hammer_cents, fee_cents, status)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (user_id, item_id) DO UPDATE SET
              hammer_cents = EXCLUDED.hammer_cents,
              -- never increase a waived/paid row back to pending
              fee_cents = CASE
                WHEN win_fees.status IN ('paid', 'waived', 'invoiced')
                THEN win_fees.fee_cents
                ELSE EXCLUDED.fee_cents
              END,
              status = CASE
                WHEN win_fees.status IN ('paid', 'waived', 'invoiced')
                THEN win_fees.status
                ELSE EXCLUDED.status
              END,
              updated_at = now()
            RETURNING *
            """,
            (str(user_id), item_id, hammer_cents, fee_cents, status),
        ).fetchone()
    return dict(row) if row else None


def list_user_ids_with_aged_pending_win_fees(before: datetime) -> List[str]:
    """Users with a chargeable pending balance that includes a fee from before `before`."""
    if not using_postgres():
        return []
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT user_id
            FROM win_fees
            WHERE status = 'pending'
            GROUP BY user_id
            HAVING SUM(fee_cents) >= ?
               AND MIN(created_at) < ?
            """,
            (50, before),
        ).fetchall()
    return [str(r["user_id"]) for r in rows]


def list_pending_win_fees(user_id: UserId) -> List[Dict]:
    if not using_postgres():
        return []
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT * FROM win_fees
            WHERE user_id = ? AND status = 'pending'
            ORDER BY id
            """,
            (str(user_id),),
        ).fetchall()
    return [dict(r) for r in rows]


def list_win_fees(user_id: UserId, limit: int = 50) -> List[Dict]:
    if not using_postgres():
        return []
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT * FROM win_fees
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (str(user_id), limit),
        ).fetchall()
    return [dict(r) for r in rows]


def get_win_fee_for_item(user_id: UserId, item_id: int) -> Optional[Dict]:
    if not using_postgres():
        return None
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM win_fees WHERE user_id = ? AND item_id = ?",
            (str(user_id), item_id),
        ).fetchone()
    return dict(row) if row else None


def mark_win_fee_invoiced(
    fee_id: int,
    *,
    stripe_invoice_id: str,
    stripe_invoice_item_id: Optional[str] = None,
) -> None:
    if not using_postgres():
        return
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE win_fees
            SET status = 'invoiced',
                stripe_invoice_id = ?,
                stripe_invoice_item_id = COALESCE(?, stripe_invoice_item_id),
                updated_at = now()
            WHERE id = ? AND status = 'pending'
            """,
            (stripe_invoice_id, stripe_invoice_item_id, fee_id),
        )


# ── SGW accounts (encrypted) ────────────────────────────────────────────────

def list_sgw_accounts(user_id: UserId) -> List[Dict]:
    with get_conn() as conn:
        if using_postgres():
            rows = conn.execute(
                """
                SELECT id, user_id, label, auth_source, status, last_verified_at,
                       last_error, key_version, created_at, updated_at
                FROM sgw_accounts WHERE user_id = ? ORDER BY id
                """,
                (str(user_id),),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, user_id, label, auth_source, status, created_at
                FROM sgw_accounts WHERE user_id = ? ORDER BY id
                """,
                (user_id,),
            ).fetchall()
    return [dict(r) for r in rows]


def get_sgw_account_secrets(account_id: int) -> Optional[Dict]:
    """Service-role only — includes ciphertext fields."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM sgw_accounts WHERE id = ?", (account_id,)
        ).fetchone()
    return dict(row) if row else None


def upsert_user_sgw_account(
    user_id: UserId,
    *,
    label: str,
    encrypted_username: str,
    encrypted_password: str,
    nonce: str,
    key_version: int,
    status: str = "pending",
    last_error: Optional[str] = None,
) -> int:
    with get_conn() as conn:
        if using_postgres():
            existing = conn.execute(
                "SELECT id FROM sgw_accounts WHERE user_id = ? AND auth_source = 'user' ORDER BY id LIMIT 1",
                (str(user_id),),
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE sgw_accounts SET
                      label = ?, encrypted_username = ?, encrypted_password = ?,
                      nonce = ?, key_version = ?, status = ?, last_error = ?,
                      updated_at = now()
                    WHERE id = ?
                    """,
                    (
                        label, encrypted_username, encrypted_password,
                        nonce, key_version, status, last_error, existing["id"],
                    ),
                )
                return int(existing["id"])
            row = conn.execute(
                """
                INSERT INTO sgw_accounts (
                  user_id, label, auth_source, encrypted_username, encrypted_password,
                  nonce, key_version, status, last_error
                ) VALUES (?, ?, 'user', ?, ?, ?, ?, ?, ?)
                RETURNING id
                """,
                (
                    str(user_id), label, encrypted_username, encrypted_password,
                    nonce, key_version, status, last_error,
                ),
            ).fetchone()
            return int(row["id"])
        # SQLite fallback (dev)
        existing = conn.execute(
            "SELECT id FROM sgw_accounts WHERE user_id = ? ORDER BY id LIMIT 1",
            (user_id,),
        ).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE sgw_accounts SET label = ?, encrypted_username = ?,
                  encrypted_password = ?, status = ?
                WHERE id = ?
                """,
                (label, encrypted_username, encrypted_password, status, existing["id"]),
            )
            return int(existing["id"])
        cur = conn.execute(
            """
            INSERT INTO sgw_accounts (user_id, label, auth_source, encrypted_username, encrypted_password, status)
            VALUES (?, ?, 'user', ?, ?, ?)
            """,
            (user_id, label, encrypted_username, encrypted_password, status),
        )
        return int(cur.lastrowid)


def mark_sgw_account_verified(account_id: int, ok: bool, error: Optional[str] = None) -> None:
    with get_conn() as conn:
        if using_postgres():
            conn.execute(
                """
                UPDATE sgw_accounts SET
                  status = ?, last_verified_at = CASE WHEN ? THEN now() ELSE last_verified_at END,
                  last_error = ?, updated_at = now()
                WHERE id = ?
                """,
                ("active" if ok else "invalid", ok, error, account_id),
            )
        else:
            conn.execute(
                "UPDATE sgw_accounts SET status = ? WHERE id = ?",
                ("active" if ok else "invalid", account_id),
            )


def get_primary_sgw_account_id(user_id: UserId) -> Optional[int]:
    """Prefer active/pending; fall back to a user-cipher account marked invalid.

    Transient ShopGoodwill outages used to flip status to invalid and permanently
    break Favorites until manual reconnect — still allow those rows so login can
    be retried on the next request.
    """
    uid = str(user_id) if using_postgres() else user_id
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT id FROM sgw_accounts
            WHERE user_id = ? AND status IN ('active', 'pending')
            ORDER BY CASE auth_source WHEN 'user' THEN 0 ELSE 1 END,
                     CASE status WHEN 'active' THEN 0 ELSE 1 END,
                     id
            LIMIT 1
            """,
            (uid,),
        ).fetchone()
        if row:
            return int(row["id"])
        # Soft fallback: encrypted user credentials still present
        if using_postgres():
            row = conn.execute(
                """
                SELECT id FROM sgw_accounts
                WHERE user_id = ?
                  AND auth_source = 'user'
                  AND encrypted_username IS NOT NULL
                  AND status = 'invalid'
                ORDER BY updated_at DESC NULLS LAST, id DESC
                LIMIT 1
                """,
                (uid,),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT id FROM sgw_accounts
                WHERE user_id = ?
                  AND auth_source = 'user'
                  AND encrypted_username IS NOT NULL
                  AND status = 'invalid'
                ORDER BY id DESC
                LIMIT 1
                """,
                (uid,),
            ).fetchone()
    return int(row["id"]) if row else None


def log_snipe_activity(
    user_id: Optional[UserId],
    line: str,
    item_id: Optional[int] = None,
) -> None:
    """Append a user-visible sniper event. Never raises into the bid path."""
    try:
        with get_conn() as conn:
            if using_postgres():
                conn.execute(
                    """
                    INSERT INTO snipe_activity (user_id, item_id, line)
                    VALUES (?, ?, ?)
                    """,
                    (str(user_id) if user_id is not None else None, item_id, line),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO snipe_activity (user_id, item_id, line)
                    VALUES (?, ?, ?)
                    """,
                    (str(user_id) if user_id is not None else None, item_id, line),
                )
    except Exception:
        pass


def get_snipe_activity(user_id: Optional[UserId] = None, limit: int = 100) -> List[Dict]:
    """Most recent activity rows for a user, oldest first for log display."""
    limit = max(1, min(int(limit), 500))
    with get_conn() as conn:
        if using_postgres() and user_id is not None:
            rows = conn.execute(
                """
                SELECT ts, line, item_id FROM snipe_activity
                WHERE user_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (str(user_id), limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT ts, line, item_id FROM snipe_activity ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    out = [
        {"ts": _iso_utc(r["ts"]), "line": r["line"], "item_id": r["item_id"]}
        for r in rows
    ]
    out.reverse()
    return out


def _iso_utc(ts: Any) -> str:
    if ts is None:
        return ""
    if isinstance(ts, datetime):
        dt = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    s = str(ts).strip()
    if not s:
        return ""
    if s.endswith("Z") or "+" in s:
        return s
    return s.replace(" ", "T") + "Z"


def prune_snipe_activity(keep_days: int = 30) -> None:
    try:
        with get_conn() as conn:
            if using_postgres():
                conn.execute(
                    "DELETE FROM snipe_activity WHERE ts < now() - (? || ' days')::interval",
                    (str(int(keep_days)),),
                )
            else:
                conn.execute(
                    "DELETE FROM snipe_activity WHERE ts < datetime('now', ?)",
                    (f"-{int(keep_days)} days",),
                )
    except Exception:
        pass


def list_sgw_accounts_due_reverify(stale_hours: int = 24, limit: int = 20) -> List[Dict]:
    """User-stored accounts that need a fresh login check."""
    with get_conn() as conn:
        if using_postgres():
            rows = conn.execute(
                """
                SELECT id, user_id, label, status, last_verified_at
                FROM sgw_accounts
                WHERE auth_source = 'user'
                  AND encrypted_username IS NOT NULL
                  AND status IN ('active', 'pending')
                  AND (
                    last_verified_at IS NULL
                    OR last_verified_at < now() - (? || ' hours')::interval
                  )
                ORDER BY last_verified_at NULLS FIRST
                LIMIT ?
                """,
                (str(int(stale_hours)), limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, user_id, label, status, created_at AS last_verified_at
                FROM sgw_accounts
                WHERE auth_source = 'user'
                  AND encrypted_username IS NOT NULL
                  AND status IN ('active', 'pending')
                ORDER BY id
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
    return [dict(r) for r in rows]


# ── eBay price cache (SQLite + Postgres) ────────────────────────────────────

def ebay_cache_get(cache_key: str) -> Optional[Dict]:
    with get_conn() as conn:
        if using_postgres():
            row = conn.execute(
                """
                SELECT payload FROM ebay_price_cache
                WHERE cache_key = ? AND expires_at > now()
                """,
                (cache_key,),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT payload FROM ebay_price_cache
                WHERE cache_key = ? AND expires_at > datetime('now')
                """,
                (cache_key,),
            ).fetchone()
    if not row:
        return None
    payload = row["payload"]
    if isinstance(payload, dict):
        return payload
    try:
        return json.loads(payload)
    except (json.JSONDecodeError, TypeError):
        return None


def ebay_cache_set(cache_key: str, payload: Dict, ttl_seconds: int = 604800) -> None:
    ttl_seconds = max(60, int(ttl_seconds))
    body = json.dumps(payload)
    with get_conn() as conn:
        if using_postgres():
            conn.execute(
                """
                INSERT INTO ebay_price_cache (cache_key, payload, expires_at)
                VALUES (?, ?::jsonb, now() + (? || ' seconds')::interval)
                ON CONFLICT (cache_key) DO UPDATE SET
                  payload = EXCLUDED.payload,
                  expires_at = EXCLUDED.expires_at
                """,
                (cache_key, body, str(ttl_seconds)),
            )
        else:
            expires_at = (
                datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)
            ).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                """
                INSERT INTO ebay_price_cache (cache_key, payload, expires_at, created_at)
                VALUES (?, ?, ?, datetime('now'))
                ON CONFLICT(cache_key) DO UPDATE SET
                  payload = excluded.payload,
                  expires_at = excluded.expires_at
                """,
                (cache_key, body, expires_at),
            )


def ebay_cache_count() -> int:
    """Count non-expired durable eBay price cache entries."""
    with get_conn() as conn:
        if using_postgres():
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM ebay_price_cache WHERE expires_at > now()"
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM ebay_price_cache WHERE expires_at > datetime('now')"
            ).fetchone()
    if not row:
        return 0
    return int(row["n"] if isinstance(row, dict) else row[0])


# ── Scan log ────────────────────────────────────────────────────────────────

def log_scan_start() -> int:
    with get_conn() as conn:
        if using_postgres():
            row = conn.execute(
                "INSERT INTO scan_log (started_at) VALUES (now()) RETURNING id"
            ).fetchone()
            return int(row["id"])
        cur = conn.execute(
            "INSERT INTO scan_log (started_at) VALUES (datetime('now'))"
        )
        return cur.lastrowid


def log_scan_finish(scan_id: int, items_scanned: int, deals_found: int, error: Optional[str] = None):
    with get_conn() as conn:
        conn.execute("""
            UPDATE scan_log
            SET finished_at = datetime('now'),
                items_scanned = ?,
                deals_found = ?,
                error = ?
            WHERE id = ?
        """, (items_scanned, deals_found, error, scan_id))


def get_recent_scans(limit: int = 10) -> List[Dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM scan_log ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]

