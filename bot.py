import re
import json
import os
import sys
import time
import sqlite3
import logging
import requests
import feedparser
import html
from datetime import datetime, timezone, timedelta
from apscheduler.schedulers.blocking import BlockingScheduler
from bs4 import BeautifulSoup
from zoneinfo import ZoneInfo
from apscheduler.triggers.cron import CronTrigger

# ─── CONFIG ────────────────────────────────────────────────────────────────────
BOT_TOKEN   = os.environ.get("BOT_TOKEN")
CHANNEL_ID  = os.environ.get("CHANNEL_ID")
CHANNEL_ID_STOCK = os.environ.get("CHANNEL_ID_STOCK")
DEEPL_API_KEY = os.environ.get("DEEPL_API_KEY")
CHECK_EVERY = 2
SUMMARY_TZ = os.environ.get("SUMMARY_TZ", "Asia/Jakarta")
DB_PATH     = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH", ".") + "/seen.db"

if not BOT_TOKEN or not CHANNEL_ID:
    raise ValueError("BOT_TOKEN dan CHANNEL_ID harus diisi di Railway Variables!")

if not CHANNEL_ID_STOCK:
    raise ValueError("CHANNEL_ID_STOCK harus diisi di Railway Variables!")

DEEPL_API_URL = (
    "https://api-free.deepl.com/v2/translate"
    if DEEPL_API_KEY and DEEPL_API_KEY.endswith(":fx")
    else "https://api.deepl.com/v2/translate"
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", stream=sys.stdout)
log = logging.getLogger(__name__)

if not DEEPL_API_KEY:
    log.warning("⚠️ DEEPL_API_KEY tidak diisi — translation akan dilewati (pakai teks asli).")

_gate_build_id_cache = {"id": None}

HEADERS_GATE = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36",
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.gate.com/announcements/lastest",
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "same-origin",
}


def get_gate_build_id(force_refresh: bool = False):
    if _gate_build_id_cache["id"] and not force_refresh:
        return _gate_build_id_cache["id"]
    try:
        r = requests.get(
            "https://www.gate.com/announcements/lastest",
            headers={**HEADERS_GATE, "Accept": "text/html"},
            timeout=15,
        )
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        tag = soup.find("script", id="__NEXT_DATA__")
        build_id = None
        if tag and tag.string:
            try:
                build_id = json.loads(tag.string).get("buildId")
            except json.JSONDecodeError:
                build_id = None
        if not build_id:
            m = re.search(r'"buildId"\s*:\s*"([^"]+)"', r.text)
            build_id = m.group(1) if m else None
        if build_id:
            _gate_build_id_cache["id"] = build_id
            log.info(f"   → Gate.io build ID terdeteksi: {build_id}")
        else:
            log.error("❌ Gate.io: tidak menemukan buildId di halaman (struktur mungkin berubah)")
        return build_id
    except Exception as e:
        log.error(f"❌ Gagal ambil Gate.io build ID: {e}")
        return None

# ─── KEYWORDS ──────────────────────────────────────────────────────────────────
KEYWORDS = [
    # Delisting
    "delist", "delisting", "will delist", "to delist",
    "removal", "remove trading pair", "trading pair removal", "end support", "temporarily paused", "st warning",
    "cease trading", "suspend trading", "cease support", "temporarily closed", "monitoring tag", "st tag", "special treatment",
    # Migration & Contract
    "migration", "migrate", "token migration", "contract swap", "merge", "merger",
    "contract change", "contract address", "new contract", "token swap", "token merge",
    "token rebranding", "rebrand", "transition", "discontinuation", "discontinue",
    # Ticker & Symbol
    "ticker change", "ticker symbol", "symbol change",
    "rename", "rebranding", "tick size", "renaming", "update the leverage and margin",
    # Network & Upgrade
    "network upgrade", "network support termination",
    "mainnet upgrade", "mainnet launch", "system upgrade",
    "hard fork", "hardfork", "hard-fork", "upgrade",
    "chain upgrade", "protocol upgrade", "suspension",
    "software upgrade", "node upgrade", "suspending", "resuming", "suspend", "resume",
    # Deposit/withdrawal
    "disable", "disabled", "suspend deposit", "suspend withdrawal", "completes integration", "maintenance", "wallet maintenance",
    "handling of anomalous trading", "anomalous trading", "abnormal trading", "trading anomaly", "abnormal price", "market anomaly",
    "price anomaly", "emergency maintenance", "urgent notice", "risk warning", "vulnerability",
    # Snapshot
    "snapshot", "airdrop snapshot",
    # Notice
    "notice of removal", "important notice", "investment warning",
]

# ─── STOCK KEYWORDS ─────────────────────────────────────────
STOCK_KEYWORDS = [
    "stock split", "stock consolidation", "contract size", "dividend settlement", "lot size", "qty step",
    "dividend distribution", "dividend adjustment", "stock token dividend", "step size", "minimum order quantity",
    "size multiplier", "tokenstocks dividends", "tokenized balance adjustment", "capital gains distribution", "special dividend",
]

# ─── SUMMARY CATEGORIES ────────────────────────────────────────────────────────
SYSTEM_MAINTENANCE_KEYWORDS = [
    "api upgrade", "website and api", "prop trading", "kraken funded",
    "dual investment", "shark fin", "options products", "rest api",
    "system upgrade and maintenance", "completion of system upgrade",
]

CATEGORIES = [
    ("Delisting", "下架", [
        "delist", "removal", "remove trading pair", "cease trading", "cease support",
        "end support", "discontinu", "trading support termination", "상장폐지", "거래지원 종료",
    ]),
    ("Monitoring Tag / Investment Warning", "监控标签 / 投资警告", [
        "monitoring tag", "st tag", "st warning", "special treatment",
        "investment warning", "designation", "caution", "유의", "투자유의",
    ]),
    ("Abnormal Trading / Risk Warning", "异常交易 / 风险提示", [
        "anomalous trading", "abnormal trading", "trading anomaly", "abnormal price",
        "market anomaly", "price anomaly", "risk warning", "vulnerability",
        "emergency maintenance", "urgent notice",
    ]),
    ("Contract Swap / Token Migration", "合约兑换 / 代币迁移", [
        "migration", "migrate", "contract swap", "merge", "merger", "contract change",
        "contract address", "new contract", "token swap", "transition",
    ]),
    ("Rebranding / Ticker Change", "更名 / 代币符号变更", [
        "rebrand", "rename", "renaming", "ticker change", "ticker symbol", "symbol change",
    ]),
    ("Stock Split / Dividend / Contract Size", "股票拆分 / 分红 / 合约规格调整", STOCK_KEYWORDS),
    ("Trading Parameter Update", "交易参数调整", [
        "tick size", "update the leverage and margin",
    ]),
    ("Suspension / Resumption / Maintenance", "暂停 / 恢复 / 维护", [
        "suspend", "suspension", "suspending", "resum", "disable", "maintenance",
        "temporarily paused", "temporarily closed", "입출금 중단", "입출금 일시 중단",
    ]),
    ("Network Upgrade / Hard Fork", "网络升级 / 硬分叉", [
        "network upgrade", "network support termination", "mainnet", "system upgrade",
        "hard fork", "hardfork", "hard-fork", "upgrade", "chain upgrade", "protocol upgrade",
        "software upgrade", "node upgrade",
    ]),
    ("Snapshot / Airdrop", "快照 / 空投", ["snapshot"]),
]
SYSTEM_CATEGORY = "System / Platform Maintenance"
CATEGORY_ZH = {en: zh for en, zh, _ in CATEGORIES}
CATEGORY_ZH[SYSTEM_CATEGORY] = "系统 / 平台维护"
CATEGORY_ZH["Other"] = "其他"

CATEGORY_EMOJI = {
    "Delisting": "🚨",
    "Monitoring Tag / Investment Warning": "⚠️",
    "Abnormal Trading / Risk Warning": "🛡️",
    "Contract Swap / Token Migration": "🔄",
    "Rebranding / Ticker Change": "🏷️",
    "Stock Split / Dividend / Contract Size": "📈",
    "Trading Parameter Update": "📏",
    "Suspension / Resumption / Maintenance": "⏸️",
    "Network Upgrade / Hard Fork": "🔧",
    "Snapshot / Airdrop": "📸",
    SYSTEM_CATEGORY: "🛠️",
    "Other": "📌",
}

CATEGORY_PRIORITY = {en: i for i, (en, _zh, _kws) in enumerate(CATEGORIES)}
CATEGORY_PRIORITY[SYSTEM_CATEGORY] = len(CATEGORIES)
CATEGORY_PRIORITY["Other"] = len(CATEGORIES) + 1

def classify(text: str) -> str:
    low = text.lower()
    if any(kw in low for kw in SYSTEM_MAINTENANCE_KEYWORDS):
        return SYSTEM_CATEGORY
    for en, _zh, kws in CATEGORIES:
        if any(kw in low for kw in kws):
            return en
    return "Other"

# ─── UPBIT KEYWORDS (Korea + Inggris) ─────────────────────────────────────────
UPBIT_KEYWORDS = [
    # English 
    "investment warning",
    "delisting",
    "trading support termination",

    # Korean — delisting
    "거래지원 종료",
    "상장폐지",

    # Korean — caution/early-warning stage
    "유의 종목",
    "유의종목",
    "투자유의",

    # Korean — deposit/withdrawal suspension
    "입출금 중단",
    "입출금 일시 중단",
]

def is_relevant_upbit(text: str) -> bool:
    text_lower = text.lower()
    return any(kw.lower() in text_lower for kw in UPBIT_KEYWORDS)


# ─── TRANSLATION HELPER ────────────────────────────────────────────────────────
BAD_TRANSLATION_MARKERS = [
    "that's an error", "that’s an error",
    "error 500", "error 404", "error 403",
    "that's all we know", "that’s all we know",
    "<html", "<!doctype", "<body",
]

def _is_bad_translation(result: str, original: str) -> bool:
    if not result:
        return True
    if len(result) > max(200, len(original) * 5):
        return True
    low = result.lower()
    return any(marker in low for marker in BAD_TRANSLATION_MARKERS)

def _deepl_translate(text: str, target_lang: str) -> str:
    if not text or not DEEPL_API_KEY:
        return text
    try:
        r = requests.post(
            DEEPL_API_URL,
            headers={"Authorization": f"DeepL-Auth-Key {DEEPL_API_KEY}"},
            data={"text": text, "target_lang": target_lang},
            timeout=(5, 15),
        )
        r.raise_for_status()
        translations = r.json().get("translations", [])
        if not translations:
            log.warning("⚠️ Respons DeepL tanpa hasil translasi, pakai teks asli.")
            return text
        result = translations[0].get("text", text)
        if _is_bad_translation(result, text):
            log.warning(f"⚠️ Gagal translate, pakai judul asli. Raw: {str(result)[:80]}")
            return text
        return result
    except Exception as e:
        log.error(f"⚠️ Gagal translate ke {target_lang} (DeepL): {e}")
        return text

def translate_to_en(text: str) -> str:
    return _deepl_translate(text, "EN-US")

def translate_to_zh(text: str) -> str:
    return _deepl_translate(text, "ZH")


# ─── CEX SOURCES ───────────────────────────────────────────────────────────────
SOURCES = [
    # ── Binance ──
    {
        "name": "Binance",
        "type": "binance_api",
        "catalog_id": 161,
        "url": "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query?type=1&pageNo=1&pageSize=20&catalogId=161",
        "logo": "🟡",
        "base_link": "https://www.binance.com/en/support/announcement/",
    },
    {
        "name": "Binance",
        "type": "binance_api",
        "catalog_id": 157,
        "url": "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query?type=1&pageNo=1&pageSize=20&catalogId=157",
        "logo": "🟡",
        "base_link": "https://www.binance.com/en/support/announcement/",
    },
    {
        "name": "Binance",
        "type": "binance_api",
        "catalog_id": 49,
        "url": "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query?type=1&pageNo=1&pageSize=20&catalogId=49",
        "logo": "🟡",
        "base_link": "https://www.binance.com/en/support/announcement/",
    },
    # ── Bybit ──
    {
        "name": "Bybit",
        "type": "scrape",
        "url": "https://announcements.bybit.com/en/?category=&page=1",
        "logo": "🟠",
    },
    # ── Bitfinex ──
    {
        "name": "Bitfinex",
        "type": "bitfinex_api",
        "url": "https://api-pub.bitfinex.com/v2/posts/hist?limit=20&type=1",
        "logo": "🟢",
        "base_link": "https://www.bitfinex.com/posts/",
    },
    # ── Coinbase ──
    {
        "name": "Coinbase",
        "type": "rss",
        "url": "https://status.coinbase.com/history.rss",
        "logo": "⚪",
    },
    # ── OKX ──
    {
        "name": "OKX",
        "type": "scrape",
        "url": "https://www.okx.com/help/section/announcements-latest-announcements",
        "logo": "⚫",
    },
    # ── Crypto.com ──
    {
        "name": "Crypto-com",
        "type": "cryptocom_api",
        "url": "https://static2.crypto.com/exchange/announcements_en.json",
        "logo": "🔶",
        "base_link": "https://crypto.com/exchange/announcements/all",
    },
    # ── KuCoin ──
    {
        "name": "KuCoin",
        "type": "kucoin_api",
        "url": "https://api.kucoin.com/api/ua/v1/market/announcement?annType=latest-announcements&lang=en_US&page=1&pageSize=20",
        "logo": "🟢",
    },
    # ── Gate.io ──
    {
        "name": "Gate-io",
        "type": "gate_scrape",
        "url": "https://www.gate.com/announcements/lastest",
        "logo": "🔵",
    },
    # ── MEXC ──
    {
        "name": "MEXC",
        "type": "mexc_scrape",
        "url": "https://www.mexc.com/announcements/all",
        "logo": "🔷",
    },
    # ── Bitget ──
    {
        "name": "Bitget",
        "type": "bitget_scrape",
        "url": "https://www.bitget.com/support/sections/12508313443483",
        "logo": "🟣",
        "base_link": "https://www.bitget.com",
    },
    # ── Poloniex ──
    {
        "name": "Poloniex",
        "type": "scrape",
        "url": "https://support.poloniex.com/hc/en-us/sections/360006455114-Latest-Announcements",
        "logo": "🔴",
    },
    # ── HTX ──
    {
        "name": "HTX",
        "type": "scrape",
        "url": "https://www.htx.com/support/",
        "logo": "🟤",
    },
    # ── Upbit ──
    {
        "name": "Upbit",
        "type": "upbit_api",
        "url": "https://pub-info.upbit.com/api/v1/announcements",
        "logo": "♦️",
        "base_link": "https://upbit.com/service_center/notice?id=",
    },
    # ── Kraken ──
    {
        "name": "Kraken",
        "type": "rss",
        "url": "https://status.kraken.com/history.rss",
        "logo": "🟪",
        "baseline_first": True,
    },
]

# ─── DATABASE ──────────────────────────────────────────────────────────────────
def init_db():
    con = sqlite3.connect(DB_PATH)
    con.execute("""
        CREATE TABLE IF NOT EXISTS seen (
            id      TEXT PRIMARY KEY,
            seen_at TEXT
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS meta (
            key   TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS alerts (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            sent_at  TEXT,
            cex      TEXT,
            title    TEXT,
            category TEXT,
            link     TEXT,
            title_cn TEXT
        )
    """)
    cols = {row[1] for row in con.execute("PRAGMA table_info(alerts)")}
    for col in ("link", "title_cn"):
        if col not in cols:
            con.execute(f"ALTER TABLE alerts ADD COLUMN {col} TEXT")
    con.commit()
    con.close()

def is_seen(uid):
    con = sqlite3.connect(DB_PATH)
    row = con.execute("SELECT 1 FROM seen WHERE id=?", (uid,)).fetchone()
    con.close()
    return row is not None

def mark_seen(uid):
    con = sqlite3.connect(DB_PATH)
    con.execute("INSERT OR IGNORE INTO seen VALUES (?,?)", (uid, datetime.now(timezone.utc).isoformat()))
    con.commit()
    con.close()

def is_baseline_done():
    con = sqlite3.connect(DB_PATH)
    row = con.execute("SELECT value FROM meta WHERE key='baseline_done'").fetchone()
    con.close()
    return row is not None and row[0] == "1"

def set_baseline_done():
    con = sqlite3.connect(DB_PATH)
    con.execute("INSERT OR REPLACE INTO meta VALUES ('baseline_done', '1')")
    con.commit()
    con.close()

def set_source_baselined(name):
    con = sqlite3.connect(DB_PATH)
    con.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (f"baseline_{name}", "1"))
    con.commit()
    con.close()

def is_source_baselined(name):
    con = sqlite3.connect(DB_PATH)
    row = con.execute("SELECT value FROM meta WHERE key=?", (f"baseline_{name}",)).fetchone()
    con.close()
    return row is not None

def log_alert(cex: str, title: str, link: str = "", title_cn: str = ""):
    con = sqlite3.connect(DB_PATH)
    con.execute(
        "INSERT INTO alerts (sent_at, cex, title, category, link, title_cn) VALUES (?,?,?,?,?,?)",
        (datetime.now(timezone.utc).isoformat(), cex, title, classify(title), link, title_cn),
    )
    con.commit()
    con.close()

def get_alerts(start_utc: datetime, end_utc: datetime):
    con = sqlite3.connect(DB_PATH)
    rows = con.execute(
        "SELECT category, cex, title, title_cn, link FROM alerts "
        "WHERE sent_at >= ? AND sent_at < ? ORDER BY sent_at",
        (start_utc.isoformat(), end_utc.isoformat()),
    ).fetchall()
    con.close()
    return rows

# ─── KEYWORD CHECK ─────────────────────────────────────────────────────────────
def is_stock(text):
    return any(kw in text.lower() for kw in STOCK_KEYWORDS)

def is_relevant(text):
    return any(kw in text.lower() for kw in KEYWORDS) or is_stock(text)

def normalize_uid(href: str) -> str:
    m = re.match(r'^(.*)-\d{8,}$', href.rstrip('/'))
    return m.group(1) if m else href

# ─── TELEGRAM SENDER ───────────────────────────────────────────────────────────
class AlertMessage(str):
    meta = None

def send_telegram(message, force=False, target=None):
    if not force and not is_baseline_done():
        return
    target = target or (CHANNEL_ID_STOCK if is_stock(message) else CHANNEL_ID)
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": target,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        r = requests.post(url, json=payload, timeout=10)
        r.raise_for_status()
        log.info(f"✅ Pesan terkirim ke channel ({'stock' if target == CHANNEL_ID_STOCK and target != CHANNEL_ID else 'utama'})")
        meta = getattr(message, "meta", None)
        if meta:
            log_alert(meta["cex"], meta["title"], meta["link"], meta["title_cn"])
    except Exception as e:
        log.error(f"❌ Gagal kirim ke Telegram: {e}")

def format_message(logo, cex, title, link):
    title_cn = translate_to_zh(title)
    esc_cex = html.escape(cex)
    msg = AlertMessage(
        f"{logo} <b>[{esc_cex}]</b>\n"
        f"{html.escape(title)}\n"
        f"\n"
        f"[{esc_cex}]\n"
        f"{html.escape(title_cn)}\n"
        f'🔗 <a href="{html.escape(link, quote=True)}">Announcement</a>'
    )
    msg.meta = {"cex": cex, "title": title, "title_cn": title_cn, "link": link}
    return msg

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}

# ─── FETCHERS ──────────────────────────────────────────────────────────────────

def fetch_binance_api(source):
    cat = source.get("catalog_id", "?")
    log.info(f"🔌 Cek API: Binance (catalog {cat})")
    try:
        r = requests.get(source["url"], headers=HEADERS, timeout=15)
        data = r.json()
        catalogs = data.get("data", {}).get("catalogs", [])
        articles = []
        if catalogs:
            for cat_data in catalogs:
                if str(cat_data.get("catalogId")) == str(source.get("catalog_id")):
                    articles = cat_data.get("articles", [])
                    break
            if not articles:
                for cat_data in catalogs:
                    articles.extend(cat_data.get("articles", []))
        else:
            articles = data.get("data", {}).get("articles", [])

        log.info(f"   → {len(articles)} artikel ditemukan")
        for article in articles:
            title = article.get("title", "")
            code  = article.get("code", "")
            if not code or not is_relevant(title):
                continue
            uid = f"binance_{code}"
            if is_seen(uid):
                continue
            mark_seen(uid)
            link = f"{source['base_link']}{code}"
            send_telegram(format_message(source["logo"], source["name"], title, link))
            time.sleep(1)
    except Exception as e:
        log.error(f"❌ Error API Binance: {e}")


def fetch_rss(source: dict):
    log.info(f"📶 Cek RSS: {source['name']}")
    try:
        first_run = source.get("baseline_first") and not is_source_baselined(source["name"])

        r = requests.get(source["url"], headers=HEADERS, timeout=15)
        r.raise_for_status()
        feed = feedparser.parse(r.content)
        log.info(f"   → status:{r.status_code} | {len(feed.entries)} artikel ditemukan")
        for entry in feed.entries:
            title   = entry.get("title", "")
            summary = entry.get("summary", "")
            link    = entry.get("link", "")
            uid     = entry.get("id", link)
            combined_text = f"{title} {summary}"
            if not uid or not is_relevant(combined_text):
                continue
            if is_seen(uid):
                continue
            mark_seen(uid)
            if first_run:
                continue
            send_telegram(format_message(source["logo"], source["name"], title, link))
            time.sleep(1)
        if first_run:
            set_source_baselined(source["name"])
            log.info(f"   → baseline {source['name']} direkam (tanpa kirim)")
    except Exception as e:
        log.error(f"❌ Error RSS {source['name']}: {e}")


def fetch_gate_scrape(source):
    log.info(f"🕷️  Scrape: Gate.io")
    try:
        build_id = get_gate_build_id()
        if not build_id:
            log.error("❌ Gate.io: tidak bisa lanjut tanpa build ID")
            return

        url = f"https://www.gate.com/announcements/_next/data/{build_id}/en/announcements/lastest.json?category=lastest"
        r = requests.get(url, headers=HEADERS_GATE, timeout=15)
        log.info(f"   → status: {r.status_code} | len: {len(r.text)}")

        if r.status_code == 404:
            log.warning("⚠️ Gate.io: build ID expired, mengambil ulang otomatis...")
            build_id = get_gate_build_id(force_refresh=True)
            if not build_id:
                log.error("❌ Gate.io: gagal refresh build ID")
                return
            url = f"https://www.gate.com/announcements/_next/data/{build_id}/en/announcements/lastest.json?category=lastest"
            r = requests.get(url, headers=HEADERS_GATE, timeout=15)
            log.info(f"   → status (setelah refresh): {r.status_code} | len: {len(r.text)}")

        if r.status_code != 200:
            log.error(f"❌ Gate.io: status code {r.status_code}")
            log.error(f"   cuplikan: {r.text[:300]}")
            return

        data = r.json()
        articles = (
            data.get("pageProps", {})
                .get("listData", {})
                .get("list", [])
        )
        log.info(f"   → {len(articles)} artikel ditemukan")
        for a in articles:
            title = a.get("title", "")
            aid = a.get("id", "")
            url_path = a.get("url", "")
            if not aid or len(title) < 10 or not is_relevant(title):
                continue
            uid = f"gate_{aid}"
            if is_seen(uid):
                continue
            mark_seen(uid)
            link = f"https://www.gate.com{url_path}" if url_path else f"https://www.gate.com/announcements/article/{aid}"
            send_telegram(format_message(source["logo"], source["name"], title, link))
            time.sleep(1)
    except Exception as e:
        log.error(f"❌ Error scrape Gate.io: {e}")


def fetch_bitfinex_api(source):
    log.info("🔌 Cek API: Bitfinex")
    try:
        r = requests.get(source["url"], headers=HEADERS, timeout=15)
        items = r.json()
        log.info(f"   → {len(items)} artikel ditemukan")
        for item in items:
            if not isinstance(item, list) or len(item) < 5:
                continue
            post_id = item[0]
            title   = item[3] or ""
            body    = item[4] or ""
            if not post_id:
                continue
            combined_text = f"{title} {body}"
            if not is_relevant(combined_text):
                continue
            uid = f"bitfinex_{post_id}"
            if is_seen(uid):
                continue
            mark_seen(uid)
            link = f"{source['base_link']}{post_id}"
            send_telegram(format_message(source["logo"], source["name"], title, link))
            time.sleep(1)
    except Exception as e:
        log.error(f"❌ Error API Bitfinex: {e}")


def fetch_cryptocom_api(source):
    log.info("🔌 Cek API: Crypto.com")
    try:
        r = requests.get(source["url"], headers=HEADERS, timeout=15)
        announcements = r.json()
        log.info(f"   → {len(announcements)} artikel ditemukan")
        for a in announcements:
            aid   = a.get("id", "")
            title = a.get("title", "")
            if not aid or not is_relevant(title):
                continue
            uid = f"cryptocom_{aid}"
            if is_seen(uid):
                continue
            mark_seen(uid)
            link = source["base_link"]
            send_telegram(format_message(source["logo"], source["name"], title, link))
            time.sleep(1)
    except Exception as e:
        log.error(f"❌ Error API Crypto.com: {e}")


def fetch_kucoin_api(source):
    log.info("🔌 Cek API: KuCoin")
    try:
        r = requests.get(source["url"], headers=HEADERS, timeout=15)
        data = r.json()
        items = data.get("data", {}).get("list", [])
        log.info(f"   → {len(items)} artikel ditemukan")
        for item in items:
            title       = item.get("title", "")
            description = item.get("description", "")
            uid   = str(item.get("id", ""))
            url   = item.get("url", f"https://www.kucoin.com/announcement/{uid}")
            combined_text = f"{title} {description}"
            if not uid or not is_relevant(combined_text):
                continue
            uid_key = f"kucoin_{uid}"
            if is_seen(uid_key):
                continue
            mark_seen(uid_key)
            send_telegram(format_message(source["logo"], source["name"], title, url))
            time.sleep(1)
    except Exception as e:
        log.error(f"❌ Error API KuCoin: {e}")


def fetch_scrape(source):
    log.info(f"🕷️  Scrape: {source['name']}")
    try:
        r = requests.get(source["url"], headers=HEADERS, timeout=15)
        soup = BeautifulSoup(r.text, "html.parser")
        links = soup.find_all("a", href=True)
        log.info(f"   → total <a>={len(links)}")

        seen_uids = set()
        matched = 0
        for a in links:
            href  = a["href"]
            title = a.get_text(separator=" ", strip=True)
            if len(title) < 15 or len(title) > 200:
                continue
            if not is_relevant(title):
                continue
            if href.startswith("/"):
                base = "/".join(source["url"].split("/")[:3])
                href = base + href
            elif not href.startswith("http"):
                continue
            uid = normalize_uid(href)
            if uid in seen_uids or is_seen(uid):
                continue
            seen_uids.add(uid)
            matched += 1
            mark_seen(uid)
            send_telegram(format_message(source["logo"], source["name"], title, href))
            time.sleep(1)
        log.info(f"   → {matched} artikel baru cocok keyword & terkirim")
    except Exception as e:
        log.error(f"❌ Error scrape {source['name']}: {e}")


MEXC_MAX_AGE_MINUTES = 180

MEXC_DATE_PATTERN = re.compile(
    r'^(?:\d+\s+(?:minute|hour|day)s?\s+ago'
    r'|about\s+\d+\s+(?:minute|hour|day)s?\s+ago'
    r'|[A-Za-z]{3}\s+\d{1,2},\s+\d{4})$',
    re.IGNORECASE
)

def parse_mexc_time(text: str):
    if not text:
        return None
    text = text.strip()
    now = datetime.now(timezone.utc)
    m = re.match(r'(?:about\s+)?(\d+)\s+minutes?\s+ago', text, re.IGNORECASE)
    if m:
        return now - timedelta(minutes=int(m.group(1)))
    m = re.match(r'(?:about\s+)?(\d+)\s+hours?\s+ago', text, re.IGNORECASE)
    if m:
        return now - timedelta(hours=int(m.group(1)))
    m = re.match(r'(?:about\s+)?(\d+)\s+days?\s+ago', text, re.IGNORECASE)
    if m:
        return now - timedelta(days=int(m.group(1)))
    try:
        dt = datetime.strptime(text, "%b %d, %Y")
        return dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None

def find_mexc_date_text(a_tag):
    node = a_tag
    for _ in range(8):
        node = node.find_next(string=True)
        if node is None:
            break
        text = node.strip()
        if text and MEXC_DATE_PATTERN.match(text):
            return text
    return None

def fetch_mexc_scrape(source):
    log.info("🕷️  Scrape: MEXC")
    try:
        headers = {
            **HEADERS,
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
        }

        cache_buster = int(time.time() * 1000)
        url = f"{source['url']}?_={cache_buster}"
        r = requests.get(url, headers=headers, timeout=15)
        soup = BeautifulSoup(r.text, "html.parser")


        links = [a for a in soup.find_all("a", href=True) if "/announcements/article/" in a["href"]]
        log.info(f"   → {len(links)} link artikel ditemukan")

        seen_uids = set()
        matched = 0
        now = datetime.now(timezone.utc)

        for a in links:
            href = a["href"]
            title = a.get_text(separator=" ", strip=True)
            if len(title) < 10 or not is_relevant(title):
                continue

            if href.startswith("/"):
                href = "https://www.mexc.com" + href

            uid = normalize_uid(href)
            if uid in seen_uids or is_seen(uid):
                continue
            seen_uids.add(uid)

            date_text = find_mexc_date_text(a)
            article_time = parse_mexc_time(date_text)
            if article_time is None:
                log.warning(f"   ⚠️ Gagal parse tanggal untuk: {title[:60]} — dilewati")
                mark_seen(uid)
                continue

            age_minutes = (now - article_time).total_seconds() / 60
            if age_minutes > MEXC_MAX_AGE_MINUTES:
                log.info(f"   ⏭️ Lewati (terlalu lama, {date_text}): {title[:60]}")
                mark_seen(uid)
                continue

            mark_seen(uid)
            matched += 1
            send_telegram(format_message(source["logo"], source["name"], title, href), force=True)
            time.sleep(1)

        log.info(f"   → {matched} artikel baru cocok keyword & terkirim")
    except Exception as e:
        log.error(f"❌ Error scrape MEXC: {e}")


def fetch_upbit_api(source):
    log.info("🔌 Cek API: Upbit")
    try:
        headers = {
            **HEADERS,
            "Referer": "https://www.upbit.com/",
            "Accept": "application/json",
        }
        r = requests.get(
            source["url"],
            params={"os": "web", "page": 1, "per_page": 20, "category": "all"},
            headers=headers, timeout=15
        )
        data = r.json()
        if not data.get("success"):
            log.error(f"❌ Upbit API success=false: {data}")
            return

        notices = data.get("data", {}).get("notices", [])
        log.info(f"   → {len(notices)} artikel ditemukan")

        for n in notices:
            title = n.get("title", "")
            nid   = n.get("id", "")
            if not nid:
                continue

            body_text = (
                n.get("content")
                or n.get("body")
                or n.get("description")
                or ""
            )
            combined_text = f"{title} {body_text}"

            if not is_relevant_upbit(combined_text):
                continue

            uid = f"upbit_{nid}"
            if is_seen(uid):
                continue
            mark_seen(uid)

            title_en = translate_to_en(title)
            link = f"{source['base_link']}{nid}"
            send_telegram(format_message(source["logo"], source["name"], title_en, link))
            time.sleep(1)
    except Exception as e:
        log.error(f"❌ Error API Upbit: {e}")


def fetch_upbit_notice_body(notice_id: str) -> str:
    try:
        url = f"https://www.upbit.com/service_center/notice?id={notice_id}&view=share"
        r = requests.get(url, headers=HEADERS, timeout=15)
        soup = BeautifulSoup(r.text, "html.parser")
        body = soup.get_text(separator=" ", strip=True)
        return body
    except Exception as e:
        log.error(f"⚠️ Gagal fetch detail notice Upbit {notice_id}: {e}")
        return ""


def fetch_bitget_scrape(source):
    log.info(f"🕷️  Scrape: Bitget")
    try:
        r = requests.get(source["url"], headers=HEADERS, timeout=15)
        soup = BeautifulSoup(r.text, "html.parser")

        seen_uids = set()
        links = soup.find_all("a", href=True)
        log.info(f"   → total <a>={len(links)}")

        for a in links:
            href = a["href"]
            if "/support/articles/" not in href:
                continue

            title = a.get_text(strip=True)
            if len(title) < 10 or not is_relevant(title):
                continue

            if href.startswith("/"):
                href = source["base_link"] + href

            uid = f"bitget_{href.rstrip('/').split('/')[-1]}"
            if uid in seen_uids or is_seen(uid):
                continue

            seen_uids.add(uid)
            mark_seen(uid)
            send_telegram(format_message(source["logo"], source["name"], title, href))
            time.sleep(1)
    except Exception as e:
        log.error(f"❌ Error scrape Bitget: {e}")

def _fmt_date(dt):
    return f"{dt.strftime('%b')} {dt.day} {dt.year}"

def _fmt_date_zh(dt):
    return f"{dt.year}年{dt.month}月{dt.day}日"

SUMMARY_SHOW_CEX = True
TG_LIMIT = 3500

_BOILERPLATE_RE = re.compile(
    r"^(?:announcement\s+(?:on|of)\s+|notice\s+(?:regarding|on)\s+|"
    r"important\s+notice[:\s]+|scheduled\s+maintenance\s*[-–:]\s*)",
    re.IGNORECASE,
)

def _shorten_title(title: str, cex: str, zh: bool = False) -> str:
    t = (title or "").strip()
    t = re.sub(rf"^\[{re.escape(cex)}\]\s*", "", t, flags=re.IGNORECASE)
    if not zh:
        t = _BOILERPLATE_RE.sub("", t).strip()
        cex_base = re.escape(cex.split("-")[0])
        t = re.sub(
            rf"^(?:{re.escape(cex)}|{cex_base})\s+(?:will\s+|to\s+|has\s+)?",
            "",
            t,
            flags=re.IGNORECASE,
        )
        t = _BOILERPLATE_RE.sub("", t).strip()
        if t:
            t = t[0].upper() + t[1:]
    return t or (title or "")

_NON_TICKER_WORDS = {
    "UTC", "GMT", "EST", "PST", "API", "REST", "SPV", "USD", "USDT", "USDC", "USD1",
    "BEP20", "ERC20", "TRC20", "CEX", "DEX", "VIP", "NFT", "ETF", "APR", "APY",
    "KYC", "AML", "FAQ", "URL", "HTTP", "HTTPS", "HTML", "JSON", "AM", "PM",
    "OKX", "HTX", "MEXC", "UPBIT", "BITGET", "BINANCE", "KUCOIN", "BYBIT",
    "KRAKEN", "GATE", "COINBASE", "BITFINEX", "POLONIEX",
}

_DATE_ISO_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_DATE_MON_RE = re.compile(
    r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+(\d{1,2})\b",
    re.IGNORECASE,
)

def _extract_date(text: str) -> str:
    m = _DATE_ISO_RE.search(text)
    if m:
        return m.group(1)
    m = _DATE_MON_RE.search(text)
    if m:
        return f"{m.group(1).capitalize()} {m.group(2)}"
    return ""

def _extract_tickers(text: str) -> list:
    # Abaikan API/REST-heavy judul non-token
    low = text.lower()
    if "rest api" in low or "perpetual futures" in low or "margin system" in low:
        return []

    seen = set()
    tickers = []

    def add(tok: str):
        if tok and tok not in _NON_TICKER_WORDS and tok not in seen:
            seen.add(tok)
            tickers.append(tok)

    # 1) Pair seperti KAVA/USDT atau kontrak seperti SNXXUSDT
    for m in re.finditer(r"\b([A-Z0-9]{2,12})/USDT\b", text):
        add(m.group(1))
    for m in re.finditer(r"\b([A-Z0-9]{2,12}USDT)\b", text):
        if "/" not in text[max(0, m.start() - 1):m.end()]:
            add(m.group(1))

    # 2) Ticker dalam kurung seperti (WMTX), (ACE), (AHT), (TEL)
    for m in re.finditer(r"\(([A-Z0-9]{2,10})\)", text):
        add(m.group(1))

    # 3) Ticker huruf kapital berdiri sendiri seperti GLMR, GNS, HEI, MOVR, ZKJ, BSC
    if not tickers:
        for m in re.finditer(r"\b([A-Z][A-Z0-9]{1,9})\b", text):
            add(m.group(1))

    return tickers

def _extract_tag(text: str) -> str:
    low = text.lower()
    if "margin and loans" in low:
        return "Margin & Loans"
    if ("suspend" in low or "suspension" in low) and "margin" in low:
        return "Suspend Margin"
    if "resum" in low:
        return "Resume"
    if "closed" in low and "deposit" in low:
        return "Close Deposit"
    if ("suspend" in low or "suspension" in low) and ("deposit" in low or "withdrawal" in low):
        return "Suspend D/W"
    return ""

def _summary_title(title: str, cex: str, zh: bool = False, en_title: str = "") -> str:
    src = en_title or title or ""
    tickers = _extract_tickers(src)
    if tickers:
        meta = []
        tag = _extract_tag(src)
        if tag:
            meta.append(tag)
        dt = _extract_date(src)
        if dt:
            meta.append(dt)
        suffix = f" ({', '.join(meta)})" if meta else ""
        return ", ".join(tickers) + suffix
    return _shorten_title(title, cex, zh=zh)

def _item_line(cex, title, link, zh=False, en_title=""):
    short = _summary_title(title, cex, zh=zh, en_title=en_title)
    text = html.escape(short)
    if SUMMARY_SHOW_CEX:
        text = f"[{html.escape(cex)}] {text}"
    if link:
        label = "链接" if zh else "Link"
        return f'• {text} 🔗 <a href="{html.escape(link, quote=True)}">{label}</a>'
    return f"• {text}"

def _pack(blocks, limit=TG_LIMIT):
    """Gabungkan blok kategori jadi beberapa pesan, masing-masing di bawah batas Telegram."""
    messages, cur = [], ""
    for block in blocks:
        header, items = block[0], block[1:]
        text = "\n".join(block)
        if len(cur) + len(text) + 2 <= limit:
            cur = f"{cur}\n\n{text}" if cur else text
            continue
        if cur:
            messages.append(cur)
            cur = ""
        if len(text) <= limit:
            cur = text
            continue
        # satu kategori terlalu panjang → pecah per baris, header diulang
        part = header
        for line in items:
            if len(part) + len(line) + 1 > limit:
                messages.append(part)
                part = header
            part += "\n" + line
        cur = part
    if cur:
        messages.append(cur)
    return messages

def send_summary(slot: str):
    tz = ZoneInfo(SUMMARY_TZ)
    now = datetime.now(tz)

    if slot == "morning":
        end = now.replace(hour=9, minute=0, second=0, microsecond=0)
        start = (end - timedelta(days=1)).replace(hour=18)
    else:
        end = now.replace(hour=18, minute=0, second=0, microsecond=0)
        start = end.replace(hour=9)

    rows = get_alerts(start.astimezone(timezone.utc), end.astimezone(timezone.utc))

    if start.date() == end.date():
        head_en = f"update {_fmt_date(start)} {start:%H:%M}-{end:%H:%M}"
        head_zh = f"更新 {_fmt_date_zh(start)} {start:%H:%M}-{end:%H:%M}"
    else:
        head_en = f"update {_fmt_date(start)} {start:%H:%M} - {_fmt_date(end)} {end:%H:%M}"
        head_zh = f"更新 {_fmt_date_zh(start)} {start:%H:%M} - {_fmt_date_zh(end)} {end:%H:%M}"

    total = len(rows)
    log.info(f"📊 Kirim summary {slot}: {total} alert")

    if not rows:
        text = (f"📊 <b>{head_en}</b>\nNo alerts in this period.\n\n"
                f"📊 <b>{head_zh}</b>\n此时间段内无公告。")
        send_telegram(text, force=True, target=CHANNEL_ID)
        return

    groups = {}
    for _cat, cex, title, title_cn, link in rows:
        cat = classify(title)
        groups.setdefault(cat, []).append((cex, title, title_cn, link))
    ordered = sorted(groups.items(), key=lambda kv: CATEGORY_PRIORITY.get(kv[0], 99))

    def build(head, total_label, zh):
        blocks = [[f"📊 <b>{head}</b> | {total_label}: {total}"]]
        for cat, items in ordered:
            name = CATEGORY_ZH.get(cat, cat) if zh else cat
            emoji = CATEGORY_EMOJI.get(cat, "•")
            lines = [f"{emoji} <b>{len(items)} {html.escape(name)}</b>"]
            if cat == SYSTEM_CATEGORY:
                counts = {}
                for cex, _title, _title_cn, _link in items:
                    counts[cex] = counts.get(cex, 0) + 1
                summary = ", ".join(
                    f"{html.escape(c)} ({n})" for c, n in sorted(counts.items(), key=lambda x: -x[1])
                )
                lines.append(f"• {summary}")
            else:
                for cex, title, title_cn, link in items:
                    shown = (title_cn or title) if zh else title
                    lines.append(_item_line(cex, shown, link, zh, title))
            blocks.append(lines)
        return _pack(blocks)

    for msg in build(head_en, "Total", False) + build(head_zh, "总计", True):
        send_telegram(msg, force=True, target=CHANNEL_ID)
        time.sleep(1)

# ─── MAIN JOB ──────────────────────────────────────────────────────────────────
def check_all():
    log.info("🔄 Mulai pengecekan semua CEX...")
    for source in SOURCES:
        t = source["type"]
        if t == "binance_api":
            fetch_binance_api(source)
        elif t == "rss":
            fetch_rss(source)
        elif t == "gate_scrape":
            fetch_gate_scrape(source)
        elif source["type"] == "cryptocom_api":
            fetch_cryptocom_api(source)
        elif t == "kucoin_api":
            fetch_kucoin_api(source)
        elif t == "bitget_scrape":
            fetch_bitget_scrape(source)
        elif t == "bitfinex_api":
            fetch_bitfinex_api(source)
        elif t == "scrape":
            fetch_scrape(source)
        elif t == "mexc_scrape":
            fetch_mexc_scrape(source)
        elif t == "upbit_api":
            fetch_upbit_api(source)
    log.info("✅ Selesai pengecekan.")

# ─── ENTRY POINT ───────────────────────────────────────────────────────────────
if __name__ == "__main__":
    init_db()
    log.info("🚀 Bot dimulai!")

    if not is_baseline_done():
        log.info("📋 Merekam pengumuman yang sudah ada (tanpa kirim)...")
        check_all()
        set_baseline_done()
        log.info("✅ Baseline selesai, mulai monitoring normal.")
    else:
        log.info("ℹ️ Baseline sudah pernah dijalankan sebelumnya, langsung mode normal.")

    send_telegram("🤖 <b>CEX Alert Bot has been updated!</b> ✅")

    scheduler = BlockingScheduler(timezone="UTC")
    scheduler.add_job(check_all, "interval", minutes=CHECK_EVERY, max_instances=1, coalesce=True)
    scheduler.add_job(
        send_summary, CronTrigger(hour=9, minute=0, timezone=SUMMARY_TZ),
        args=["morning"], misfire_grace_time=900, coalesce=True, id="summary_morning",
    )
    scheduler.add_job(
        send_summary, CronTrigger(hour=18, minute=0, timezone=SUMMARY_TZ),
        args=["evening"], misfire_grace_time=900, coalesce=True, id="summary_evening",
    )
    scheduler.start()
