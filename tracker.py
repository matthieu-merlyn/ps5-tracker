#!/usr/bin/env python3
"""
Stock tracker for playstation.com product pages (started life as a PS5 Pro tracker).

Polls the product page, detects when the "sold out" text disappears,
and pushes a notification to your phone via ntfy and/or Telegram.
No third-party dependencies - Python standard library only.
"""

import http.client
import json
import os
import random
import socket
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

VERSION = "22"

# --------------------------------------------------------------------------
# Configuration (all via environment variables, see .env.example)
# --------------------------------------------------------------------------
PS5_PRO_ID = "PSD001-PSDE01942_39-PS5PROCHASASIRSE"

# The playstation.com product page to watch. Any product page with
# ".../product/<ID>/" in the link works (consoles, controllers, ...).
URL = os.getenv(
    "PRODUCT_URL",
    f"https://www.playstation.com/nl-be/ps5/ps5-pro/buy-now/product/{PS5_PRO_ID}/",
).strip()
_id_match = re.search(r"/product/([^/?#]+)", URL)
PRODUCT_ID = os.getenv("PRODUCT_ID", "").strip() or (_id_match.group(1) if _id_match else "")

# Name used in alerts ("<name> IN STOCK!"). Empty = read it from the page itself.
PRODUCT_LABEL = os.getenv("PRODUCT_LABEL", "").strip()
# Only used by the text fallback if Sony ever drops the button JSON.
PRODUCT_NAME = os.getenv("PRODUCT_NAME", "").strip()

BUY_URL = os.getenv("BUY_URL", "").strip()


def parse_links(value: str) -> list[tuple[str, str]]:
    """'Label|url,Label|url' -> [(label, url), ...]"""
    return [
        tuple(part.strip() for part in item.split("|", 1))
        for item in value.split(",")
        if "|" in item
    ]


def _be_nl(url: str, label: str) -> str:
    """'BE + NL' button pair for a nl-be link (or just the one link)."""
    if "/nl-be/" in url:
        return f"🇧🇪 {label} (BE)|{url},🇳🇱 {label} (NL)|{url.replace('/nl-be/', '/nl-nl/')}"
    return f"{label}|{url}"


# Buttons on "page changed / trouble" alerts: the product pages themselves.
PAGE_LINKS = parse_links(os.getenv("PAGE_LINKS", "") or _be_nl(URL, "Productpagina")) \
    or [("Productpagina", URL)]

# Buttons on in-stock alerts (max 3 for ntfy). The PS5 Pro keeps its PS Direct
# links; any other product gets buttons to its own product page (BE + NL).
if os.getenv("BUY_LINKS"):
    BUY_LINKS = parse_links(os.getenv("BUY_LINKS"))
elif BUY_URL:
    BUY_LINKS = [("Open PS Direct", BUY_URL)]
elif PRODUCT_ID == PS5_PRO_ID:
    BUY_LINKS = parse_links(
        "🇧🇪 Kopen (BE)|https://direct.playstation.com/nl-be/buy-consoles/playstation5-pro-console-2-tb,"
        "🇳🇱 Kopen (NL)|https://direct.playstation.com/nl-nl/buy-consoles/playstation5-pro-console-2-tb"
    )
else:
    BUY_LINKS = parse_links(_be_nl(URL, "Kopen"))

# Check several language versions of the same product page in rotation. They
# share stock but are cached separately, so each check is a fresh chance of an
# up-to-date copy. Total requests per minute stay the same.
EXTRA_LOCALES = [l.strip() for l in os.getenv("EXTRA_LOCALES", "nl-nl,de-de,fr-be").split(",") if l.strip()]
_LOCALE_RE = re.compile(r"playstation\.com/([a-z]{2}-[a-z]{2})/")


# A ".../buy-now/product/<ID>/" page has a sibling ".../buy-now/" page that
# carries the same button data but is cached separately: another fresh chance.
BUY_NOW_PAGES = os.getenv("BUY_NOW_PAGES", "true").lower() == "true"
_BUY_NOW_RE = re.compile(r"(/buy-now/)product/[^/?#]+/?")


def locale_of(url: str) -> str:
    m = _LOCALE_RE.search(url)
    loc = m.group(1) if m else "?"
    return loc if "/product/" in url else f"{loc} buy-now"


def _rotation_urls(url: str) -> list[str]:
    urls = [url]
    m = _LOCALE_RE.search(url)
    if m:
        for loc in EXTRA_LOCALES:
            u = url.replace(f"/{m.group(1)}/", f"/{loc}/", 1)
            if u not in urls:
                urls.append(u)
    if BUY_NOW_PAGES and _BUY_NOW_RE.search(url):
        # interleave: product page, buy-now page, next locale, ...
        mixed = []
        for u in urls:
            mixed.append(u)
            b = _BUY_NOW_RE.sub(r"\1", u)
            if b not in mixed:
                mixed.append(b)
        urls = mixed
    return urls


CHECK_URLS = _rotation_urls(URL)
_rotation_pos = [0]
_url_misses: dict[str, int] = {}
DROP_LOCALE_AFTER = int(os.getenv("DROP_LOCALE_AFTER", "5"))   # misses in a row before skipping a locale


def next_url() -> str:
    url = CHECK_URLS[_rotation_pos[0] % len(CHECK_URLS)]
    _rotation_pos[0] += 1
    return url


CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "60"))      # seconds between checks
JITTER = int(os.getenv("JITTER", "15"))                      # +/- random seconds
REMIND_EVERY = int(os.getenv("REMIND_EVERY", "120"))         # seconds between "still in stock" pings
MAX_REMINDERS = int(os.getenv("MAX_REMINDERS", "5"))         # reminders per in-stock window
ERROR_ALERT_AFTER = int(os.getenv("ERROR_ALERT_AFTER", "15"))  # consecutive failures before alerting
CACHE_BUST = os.getenv("CACHE_BUST", "true").lower() == "true"

# Alert when the page looks unexpected (queue, error, changed layout) - during a
# drop that is often the first sign something is happening.
ALERT_ON_UNKNOWN = os.getenv("ALERT_ON_UNKNOWN", "true").lower() == "true"
UNKNOWN_ALERT_AFTER = int(os.getenv("UNKNOWN_ALERT_AFTER", "2"))     # consecutive odd checks
UNKNOWN_COOLDOWN = int(os.getenv("UNKNOWN_COOLDOWN", "900"))         # seconds between such alerts
# Network errors on our side (no route, DNS, ...) only go to ntfy, after this many in a row.
NETERR_ALERT_AFTER = int(os.getenv("NETERR_ALERT_AFTER", "4"))
# "Page changed - check now" (error pages, unexpected content) goes to ntfy only
# by default; real drops always came with a normal page. true = also to Telegram.
PAGE_ALERTS_TO_TELEGRAM = os.getenv("PAGE_ALERTS_TO_TELEGRAM", "false").lower() == "true"
# Queue-it waiting rooms are set up per country. Only a queue on these sites goes
# to the channel; a queue elsewhere (e.g. de-de) goes to ntfy only.
QUEUE_ALERT_LOCALES = [l.strip() for l in os.getenv("QUEUE_ALERT_LOCALES", "nl-be,nl-nl,fr-be").split(",") if l.strip()]
NET_RETRIES = int(os.getenv("NET_RETRIES", "1"))            # quick retries after a network error
NET_RETRY_DELAY = int(os.getenv("NET_RETRY_DELAY", "3"))    # seconds before retrying
FETCH_TIMEOUT = int(os.getenv("FETCH_TIMEOUT", "20"))       # seconds to wait for Sony
# Sony stamps every page with when it was generated. A cached copy can be served
# for minutes; an "in stock" page older than this gets re-checked before alerting.
STALE_AFTER = int(os.getenv("STALE_AFTER", "180"))
STALE_RECHECK_DELAY = int(os.getenv("STALE_RECHECK_DELAY", "2"))
SNAPSHOT_DIR = os.getenv("SNAPSHOT_DIR", "/data/snapshots")
MAX_SNAPSHOTS = int(os.getenv("MAX_SNAPSHOTS", "50"))

# Text shown in the buy-button area while it is NOT buyable (lowercase match).
# Don't use "uitverkocht" here: it's also in the static product description.
SOLD_OUT_MARKERS = [
    m.strip().lower()
    for m in os.getenv("SOLD_OUT_MARKERS", "niet beschikbaar voor aankoop").split("|")
    if m.strip()
]

# Signs of a queue / waiting room - treated as "drop is probably happening".
QUEUE_MARKERS = [
    m.strip().lower()
    for m in os.getenv(
        "QUEUE_MARKERS", "queue-it|queueit|queue|wachtrij|waiting room|wachtruimte"
    ).split("|")
    if m.strip()
]

# ntfy (https://ntfy.sh) - easiest: install the app, subscribe to your topic.
NTFY_SERVER = os.getenv("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "").strip()
NTFY_TOKEN = os.getenv("NTFY_TOKEN", "").strip()  # only for self-hosted/protected topics

# Telegram (optional)
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

HEADERS = {
    "User-Agent": os.getenv(
        "USER_AGENT",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:132.0) Gecko/20100101 Firefox/132.0",
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "nl-BE,nl;q=0.9,en;q=0.5",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}


# Docker containers usually have no IPv6, while playstation.com publishes IPv6
# addresses. Python then tries IPv4, falls through to IPv6 on any IPv4 hiccup,
# and reports a misleading "Network unreachable". Default: IPv4 only.
IP_VERSION = os.getenv("IP_VERSION", "4").strip()
if IP_VERSION == "4":
    _orig_getaddrinfo = socket.getaddrinfo

    def _ipv4_only(host, port, family=0, *args, **kwargs):
        return _orig_getaddrinfo(host, port, socket.AF_INET, *args, **kwargs)

    socket.getaddrinfo = _ipv4_only

LOG_DIR = os.getenv("LOG_DIR", "/data/logs")
LOG_MAX_BYTES = int(os.getenv("LOG_MAX_BYTES", str(1024 * 1024)))   # 1 MB per file
LOG_BACKUPS = int(os.getenv("LOG_BACKUPS", "3"))                     # tracker.log.1 .. .3
_log_file_ok = True


def _write_log_file(line: str) -> None:
    """Append to LOG_DIR/tracker.log, rotating when it gets too big."""
    global _log_file_ok
    if not _log_file_ok or not LOG_DIR:
        return
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        path = os.path.join(LOG_DIR, "tracker.log")
        if os.path.exists(path) and os.path.getsize(path) >= LOG_MAX_BYTES:
            for i in range(LOG_BACKUPS, 0, -1):
                src = path if i == 1 else f"{path}.{i - 1}"
                if os.path.exists(src):
                    os.replace(src, f"{path}.{i}")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError as exc:
        _log_file_ok = False   # don't spam: report once, keep logging to the console
        print(f"Could not write log file in {LOG_DIR}: {exc}", flush=True)


def log(msg: str) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    _write_log_file(line)


# --------------------------------------------------------------------------
# Notifications
# --------------------------------------------------------------------------
NTFY_PRIORITY = {"min": 1, "low": 2, "default": 3, "high": 4, "urgent": 5}


def notify_ntfy(title: str, message: str, priority: str, links: list) -> None:
    if not NTFY_TOPIC:
        return
    # JSON publishing: supports emoji in titles/buttons and multiple buttons.
    data = {
        "topic": NTFY_TOPIC,
        "title": title,
        "message": message,
        "priority": NTFY_PRIORITY.get(priority, 3),
        "tags": ["video_game"],
    }
    if links:
        data["click"] = links[0][1]
        data["actions"] = [{"action": "view", "label": l, "url": u} for l, u in links[:3]]
    headers = {"Content-Type": "application/json"}
    if NTFY_TOKEN:
        headers["Authorization"] = f"Bearer {NTFY_TOKEN}"
    req = urllib.request.Request(
        NTFY_SERVER, data=json.dumps(data).encode("utf-8"), headers=headers, method="POST"
    )
    urllib.request.urlopen(req, timeout=15).read()


def notify_telegram(title: str, message: str, links: list) -> None:
    if not (TG_TOKEN and TG_CHAT_ID):
        return
    esc = lambda s: s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    payload = {
        "chat_id": TG_CHAT_ID,
        "text": f"<b>{esc(title)}</b>\n{esc(message)}",
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if links:
        # one button per row, so they're big and easy to hit
        payload["reply_markup"] = {"inline_keyboard": [[{"text": l, "url": u}] for l, u in links]}
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    urllib.request.urlopen(req, timeout=15).read()


def status_to_telegram() -> bool:
    """Should tracker-status messages (started/trouble/recovered) go to Telegram?"""
    setting = os.getenv("STATUS_TO_TELEGRAM", "auto").strip().lower()
    if setting == "auto":
        # With ntfy configured, ntfy is "your own" channel and Telegram may be a
        # shared channel - keep status chatter off it. Telegram-only setups
        # still get everything.
        return not NTFY_TOPIC
    return setting == "true"


def notify(title: str, message: str, priority: str = "default",
           links: list | None = None, status: bool = False) -> None:
    """status=True marks messages about the tracker itself, not about stock."""
    links = links or []
    targets = [("ntfy", lambda: notify_ntfy(title, message, priority, links))]
    if not status or status_to_telegram():
        targets.append(("telegram", lambda: notify_telegram(title, message, links)))
    for name, fn in targets:
        try:
            fn()
        except Exception as exc:  # never let a notifier crash the loop
            log(f"Notification via {name} failed: {exc}")


# --------------------------------------------------------------------------
# Stock check
# --------------------------------------------------------------------------
def fetch_page(url: str | None = None) -> tuple[int, str, str]:
    """Return (http_status, final_url, html). HTTP errors still return their body."""
    url = url or URL
    if CACHE_BUST:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}_={int(time.time())}"
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
            try:
                body = resp.read()
            except http.client.IncompleteRead as exc:
                # Sony sometimes serves a page whose declared length is wrong.
                # The data we did get is usually the whole page - use it.
                log(f"Incomplete read ({len(exc.partial)} bytes) - checking partial page")
                body = exc.partial
                save_snapshot(body.decode("utf-8", errors="replace"), "PARTIAL")
            return resp.status, resp.geturl(), body.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return exc.code, url, body


def page_title(html: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    return " ".join(m.group(1).split())[:80] if m else "(no title)"


GENERATED_RE = re.compile(
    r'name="wraith-generated-at"[^>]*content="([^"]+)"|content="([^"]+)"[^>]*name="wraith-generated-at"'
)


def page_generated(html: str) -> datetime | None:
    """When Sony generated this page, from its wraith-generated-at stamp."""
    m = GENERATED_RE.search(html or "")
    if not m:
        return None
    try:
        return datetime.fromisoformat((m.group(1) or m.group(2)).replace("Z", "+00:00"))
    except ValueError:
        return None


def page_age(html: str) -> float | None:
    """Seconds since Sony generated this page (None if the stamp is missing)."""
    m = GENERATED_RE.search(html or "")
    if not m:
        return None
    try:
        stamp = datetime.fromisoformat((m.group(1) or m.group(2)).replace("Z", "+00:00"))
    except ValueError:
        return None
    return max(0.0, (datetime.now(timezone.utc) - stamp).total_seconds())


def fmt_age(age: float | None) -> str:
    if age is None:
        return "age unknown"
    return f"age {int(age // 60)}m{int(age % 60):02d}s"


ENV_SCRIPT_RE = re.compile(
    r'<script[^>]+id="env:[^"]*"[^>]*type="application/json"[^>]*>(.*?)</script>', re.S
)


_detected_name: list[str] = []


def label() -> str:
    """Product name for alerts: PRODUCT_LABEL, else the name from the page."""
    return PRODUCT_LABEL or (_detected_name[0] if _detected_name else "Product")


ID_LIKE_RE = re.compile(r"^[A-Z0-9]+-[A-Z0-9_]+-[A-Z0-9]+$")   # e.g. PSD001-PSDE01942_39-PS5PROCHASASIRSE
PRODUCT_SLUG = "" if ID_LIKE_RE.match(PRODUCT_ID or "") else (PRODUCT_ID or "")


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


_resolve_warned: list[bool] = []


def resolve_product_id(html: str) -> None:
    """
    Some links end in a name ('.../product/grand-theft-auto-vi-black-limited-edition/')
    instead of Sony's product ID. Find the ID on the page: the product whose name
    best matches the words in the link. Runs once; set PRODUCT_ID to skip it.
    """
    global PRODUCT_ID
    candidates: dict[str, str] = {}
    for raw in ENV_SCRIPT_RE.findall(html):
        try:
            cache = json.loads(raw).get("cache", {})
        except (ValueError, AttributeError):
            continue
        for key, obj in cache.items():
            if key.startswith("Product:") and isinstance(obj, dict):
                name = (obj.get("invariantName") or obj.get("name") or "").strip()
                candidates[key.split(":", 1)[1]] = name
    if not candidates:
        return
    wanted = _words(PRODUCT_SLUG)
    scored = sorted(((len(wanted & _words(n)), pid, n) for pid, n in candidates.items()), reverse=True)
    best_score, best_id, best_name = scored[0]
    if best_score == 0 or (len(scored) > 1 and scored[1][0] == best_score):
        if _resolve_warned:
            return
        _resolve_warned.append(True)
        log(f"Could not tell which product is meant by '{PRODUCT_SLUG}'. Products on the page: "
            + "; ".join(f"{pid} = {n}" for _, pid, n in scored[:6])
            + ". Set PRODUCT_ID in .env to one of these.")
        return
    PRODUCT_ID = best_id
    log(f"Product ID detected: {best_id} ({best_name}). "
        f"Set PRODUCT_ID={best_id} in .env to skip this lookup.")


def cta_types(html: str) -> list[tuple[str, str]]:
    """
    Read the buy-button state Sony embeds in the page as JSON, e.g.
    Product.activeCtaId -> GameCTA.type = "UNAVAILABLE" while sold out.
    Returns a list of (cta_type, price_text) for our product.
    """
    if not ID_LIKE_RE.match(PRODUCT_ID or ""):
        resolve_product_id(html)
        if not ID_LIKE_RE.match(PRODUCT_ID or ""):
            return []
    found = []
    for raw in ENV_SCRIPT_RE.findall(html):
        if PRODUCT_ID.lower() not in raw.lower():
            continue
        try:
            cache = json.loads(raw).get("cache", {})
        except (ValueError, AttributeError):
            continue
        product = cache.get(f"Product:{PRODUCT_ID}") or next(
            (v for k, v in cache.items() if k.lower() == f"product:{PRODUCT_ID}".lower()), {})
        name = (product.get("invariantName") or product.get("name") or "").strip()
        if name and not _detected_name:
            _detected_name.append(name)
        cta_id = product.get("activeCtaId")
        if not cta_id:
            continue
        cta = cache.get(f"GameCTA:{cta_id}") or next(
            (v for k, v in cache.items() if k.lower() == f"gamecta:{cta_id}".lower()), {})
        price = (cta.get("price") or {}).get("discountedPrice") or \
                (cta.get("price") or {}).get("basePrice") or ""
        found.append((cta.get("type") or cta_id.split(":")[0], price))
    return found


def classify(code: int, final_url: str, html: str) -> tuple[str, str]:
    """Return (status, reason). Status is SOLD_OUT, IN_STOCK, QUEUE or UNKNOWN."""
    text = html.lower()
    title = page_title(html)
    info = f"HTTP {code}, {len(html)} bytes, title '{title}'"

    # A real queue redirects you away from the product page (e.g. to queue-it.net).
    # Don't search the whole page body: Sony can embed a Queue-it script on the
    # normal product page, which made every check look like a queue.
    url_hit = next((q for q in QUEUE_MARKERS if q in final_url.lower()), None)
    if url_hit:
        return "QUEUE", f"redirected to a queue ('{url_hit}' in url {final_url}; {info})"

    # Preferred: the button state from the embedded JSON. If it's there, we're
    # on the real product page and it decides, whatever else the page mentions.
    ctas = cta_types(html) if code == 200 else []
    if ctas:
        summary = ", ".join(f"{t}{' ' + p if p else ''}" for t, p in sorted(set(ctas)))
        types = {t for t, _ in ctas}
        if "UNAVAILABLE" in types and len(types) > 1:
            # Sony's page is assembled from separately cached parts; one part
            # can still be from a different moment than the other.
            return "MIXED", f"button: {summary} - page contradicts itself ({info})"
        if any(t != "UNAVAILABLE" for t, _ in ctas):
            return "IN_STOCK", f"button: {summary} ({info})"
        return "SOLD_OUT", f"button: {summary} ({info})"

    # No product page: a waiting-room page shown in place of it?
    title_hit = next((q for q in QUEUE_MARKERS if q in title.lower()), None)
    if title_hit:
        return "QUEUE", f"waiting-room page ('{title_hit}' in title; {info}, url {final_url})"
    if code != 200:
        return "UNKNOWN", info

    # Fallback: text matching, in case Sony drops/renames the JSON.
    present = (PRODUCT_ID and PRODUCT_ID.lower() in text) or \
        (PRODUCT_NAME and PRODUCT_NAME.lower() in text) or \
        (PRODUCT_SLUG and PRODUCT_SLUG.lower() in text)
    if not present:
        return "UNKNOWN", f"product not on page ({info}, url {final_url})"
    if any(marker in text for marker in SOLD_OUT_MARKERS):
        return "SOLD_OUT", f"text fallback ({info})"
    return "IN_STOCK", f"text fallback, sold-out label gone ({info})"


def save_snapshot(html: str, status: str) -> str | None:
    """Keep a copy of odd pages so we can see what Sony actually served."""
    if not html:
        return None
    try:
        os.makedirs(SNAPSHOT_DIR, exist_ok=True)
        path = os.path.join(SNAPSHOT_DIR, f"{datetime.now():%Y%m%d-%H%M%S}-{status}.html")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(html)
        files = sorted(os.listdir(SNAPSHOT_DIR))
        for old in files[:-MAX_SNAPSHOTS]:
            os.remove(os.path.join(SNAPSHOT_DIR, old))
        return path
    except OSError as exc:
        log(f"Could not save snapshot: {exc}")
        return None


def is_timeout(exc: Exception) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    reason = getattr(exc, "reason", None)
    return isinstance(reason, TimeoutError)


# Experimental, off by default: a random upper/lower-case product ID. Tested on
# 16 Nov: Sony just redirects such links to the general buy-now page (which is
# cached as usual), so this is NOT a cache bypass. BUY_NOW_PAGES covers that
# page properly.
CACHE_BYPASS = os.getenv("CACHE_BYPASS", "false").lower() == "true"
_bypass = {"on": CACHE_BYPASS, "fails": 0}


def bypass_url(url: str) -> str:
    m = re.search(r"(/product/)([^/?#]+)", url)
    if not m:
        return url
    mixed = "".join(c.upper() if random.random() < 0.5 else c.lower() for c in m.group(2))
    return url[:m.start(2)] + mixed + url[m.end(2):]


_forced_url: list[str | None] = [None]
BYPASS_GIVE_UP_AFTER = int(os.getenv("BYPASS_GIVE_UP_AFTER", "3"))


def check_once_plain() -> tuple[str, str, str]:
    """One check on the normal link, without the cache bypass."""
    was = _bypass["on"]
    _bypass["on"] = False
    try:
        return check_once()
    finally:
        _bypass["on"] = was and _bypass["fails"] < BYPASS_GIVE_UP_AFTER


def check_once() -> tuple[str, str, str]:
    """Fetch the page (with a quick retry on network trouble) and classify it."""
    html = ""
    exc = None
    url = _forced_url[0] or next_url()
    _forced_url[0] = None
    loc = locale_of(url)
    fetch_url = bypass_url(url) if _bypass["on"] else url
    for attempt in range(1 + NET_RETRIES):
        try:
            code, final_url, html = fetch_page(fetch_url)
            exc = None
            break
        except Exception as e:  # timeout, reset, no route, DNS...
            exc = e
            if attempt < NET_RETRIES:
                log(f"Network hiccup ({type(getattr(e, 'reason', e)).__name__}), "
                    f"retrying in {NET_RETRY_DELAY}s")
                time.sleep(NET_RETRY_DELAY)
    if exc is not None:
        # Couldn't get an answer from Sony (timeout, network, DNS, ...).
        # Real drops so far always came with a normal page, never a
        # timeout - so this is tracker trouble, not news for the channel.
        inner = getattr(exc, "reason", exc)
        kind = "timeout" if is_timeout(exc) else type(inner).__name__
        return "NETERR", f"[{loc}] network error: {kind}: {inner}", ""
    status, reason = classify(code, final_url, html)
    if fetch_url != url:
        if status in ("IN_STOCK", "SOLD_OUT", "MIXED"):
            _bypass["fails"] = 0
        elif status == "UNKNOWN" and (code == 404 or "product not on page" in reason):
            # This variant didn't give a product page: retry the normal link now.
            _bypass["fails"] += 1
            if _bypass["fails"] >= BYPASS_GIVE_UP_AFTER:
                _bypass["on"] = False
                log(f"Cache bypass doesn't work (anymore): back to normal links ({reason})")
                notify("Stock tracker: cache bypass switched off",
                       "Mixed-case links stopped giving product pages; using normal links "
                       "(slower to see drops).", priority="default", status=True)
            _forced_url[0] = url
            return check_once_plain()
    if status in ("IN_STOCK", "SOLD_OUT", "MIXED"):
        reason = f"{reason}, {fmt_age(page_age(html))}"
        _url_misses[url] = 0
    elif url != URL and status == "UNKNOWN" and (code == 404 or "product not on page" in reason):
        # An extra language version that doesn't have this product: stop checking it.
        _url_misses[url] = _url_misses.get(url, 0) + 1
        if _url_misses[url] >= DROP_LOCALE_AFTER and url in CHECK_URLS:
            CHECK_URLS.remove(url)
            log(f"Skipping {loc} from now on: no product page there ({reason})")
        # Don't let a missing extra page look like trouble: try the next one now.
        return check_once()
    return status, f"[{loc}] {reason}", html


def needs_confirmation(status: str, html: str, last_status: str | None) -> str | None:
    """Why an apparent 'in stock' needs a second look, or None if it's fine."""
    if status == "MIXED":
        return "page contradicts itself"
    if status == "IN_STOCK" and last_status != "IN_STOCK":
        age = page_age(html)
        if age is not None and age > STALE_AFTER:
            return f"stale page, {fmt_age(age)}"
    return None


STATE_MAX_AGE = int(os.getenv("STATE_MAX_AGE", str(6 * 3600)))   # forget saved state older than this


def _state_path() -> str:
    return os.path.join(LOG_DIR, "state.json") if LOG_DIR else ""


def save_state(last_status: str | None, state_gen: datetime | None) -> None:
    """Remember the last status so a restart doesn't repeat the same alert."""
    path = _state_path()
    if not path or last_status not in ("IN_STOCK", "SOLD_OUT"):
        return
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"url": URL, "status": last_status, "saved": time.time(),
                       "state_gen": state_gen.isoformat() if state_gen else None}, fh)
        os.replace(tmp, path)
    except OSError as exc:
        log(f"Could not save state: {exc}")


def load_state() -> tuple[str | None, datetime | None]:
    path = _state_path()
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None, None
    if data.get("url") != URL or time.time() - data.get("saved", 0) > STATE_MAX_AGE:
        return None, None
    gen = data.get("state_gen")
    try:
        gen = datetime.fromisoformat(gen) if gen else None
    except ValueError:
        gen = None
    return data.get("status"), gen


def main() -> None:
    if not NTFY_TOPIC and not (TG_TOKEN and TG_CHAT_ID):
        log("WARNING: no notifier configured (set NTFY_TOPIC and/or TELEGRAM_*). "
            "Only logging to console.")

    if "--test" in sys.argv:
        notify("Stock tracker test", "If you can read this, notifications work. 🎮",
               priority="high", links=BUY_LINKS)
        log("Test notification sent.")
        return

    log(f"Stock tracker v{VERSION} - tracking {URL} every ~{CHECK_INTERVAL}s, rotating "
        f"{', '.join(locale_of(u) for u in CHECK_URLS)} "
        f"(IP: {'IPv4 only' if IP_VERSION == '4' else 'IPv4 + IPv6'}, "
        f"cache bypass {'on' if CACHE_BYPASS else 'off'}, {len(CHECK_URLS)} pages)")
    notify("Stock tracker started",
           f"Watching {URL} every ~{CHECK_INTERVAL}s.", priority="low", status=True)

    last_status, state_gen = load_state()   # last *recognised* status (SOLD_OUT / IN_STOCK)
    if last_status:
        log(f"Resuming from saved state: {last_status} (no repeat alert for it)")
    prev_check = None       # status of the previous check, whatever it was
    in_stock_since = None
    reminders_sent = 0
    last_reminder = 0.0
    alert_gen = None        # page time behind the last in-stock alert/reminder
    new_instock_gen = None  # newest in-stock page seen since then
    if last_status == "IN_STOCK":
        # Resumed during stock: treat the saved page as already alerted.
        in_stock_since = last_reminder = time.time()
        alert_gen = state_gen
    failures = 0
    error_alerted = False
    last_odd_alert = 0.0

    while True:
        status, reason, html = check_once()

        # Don't trust a doubtful "in stock" (old cached copy, or a page that
        # contradicts itself): check once more and alert only on a clean, fresh one.
        doubt = needs_confirmation(status, html, last_status)
        if doubt:
            log(f"Doubtful page ({doubt}) - re-checking before alerting")
            time.sleep(STALE_RECHECK_DELAY)
            s2, r2, h2 = check_once()
            doubt2 = needs_confirmation(s2, h2, None) if s2 in ("IN_STOCK", "MIXED") else None
            if s2 == "IN_STOCK" and not doubt2:
                log("Confirmed by a clean, fresh page")
                status, reason, html = s2, r2, h2
            elif doubt2:
                status, reason = "DOUBTFUL", f"still doubtful after re-check: {doubt2}"
                if time.time() - last_odd_alert >= UNKNOWN_COOLDOWN:
                    last_odd_alert = time.time()
                    notify(f"{label()}: doubtful 'in stock' page",
                           f"Sony's page looked buyable but couldn't be confirmed ({doubt2}). "
                           "Not posted to the channel. Might be worth a quick look.",
                           priority="default", links=BUY_LINKS, status=True)
            else:
                log(f"Not confirmed - re-check says {s2}")
                status, reason, html = s2, r2, h2

        # Pages come from several separately cached copies. Ignore one that is
        # older than the page that set the current status (e.g. a cached
        # "sold out" from before the drop started).
        gen = page_generated(html) if status in ("IN_STOCK", "SOLD_OUT") else None
        ignored = False
        if status in ("IN_STOCK", "SOLD_OUT") and last_status in ("IN_STOCK", "SOLD_OUT") \
                and status != last_status and gen and state_gen and gen < state_gen:
            log(f"Ignoring older page: {status} {reason}")
            status = last_status
            ignored = True
        elif status in ("IN_STOCK", "SOLD_OUT") and gen:
            if status != last_status or not state_gen or gen > state_gen:
                state_gen = gen
        # Did we actually see an in-stock page newer than the last alert/reminder?
        # (Not just "no newer sold-out page yet" - that can last minutes.)
        if status == "IN_STOCK" and not ignored and (gen is None or not alert_gen or gen > alert_gen):
            new_instock_gen = gen or datetime.now(timezone.utc)

        now = time.time()

        if status != prev_check:
            log(f"Status: {prev_check} -> {status} ({reason})")

        if status == "NETERR":
            failures += 1
            if failures >= NETERR_ALERT_AFTER and now - last_odd_alert >= UNKNOWN_COOLDOWN:
                last_odd_alert = now
                error_alerted = True
                notify("Stock tracker can't reach playstation.com",
                       f"{failures} checks in a row failed: {reason}. "
                       "This is a network problem on the tracker's side, not on Sony's.",
                       priority="default", status=True)
        elif status in ("UNKNOWN", "QUEUE"):
            failures += 1
            if prev_check != status:
                snap = save_snapshot(html, status)
                if snap:
                    log(f"Saved page to {snap}")

            # A queue or an odd page right after "sold out" often means a drop.
            odd_ready = status == "QUEUE" or failures >= UNKNOWN_ALERT_AFTER
            if ALERT_ON_UNKNOWN and odd_ready and now - last_odd_alert >= UNKNOWN_COOLDOWN:
                last_odd_alert = now
                if status == "QUEUE":
                    m = re.match(r"\[([a-z]{2}-[a-z]{2})", reason)
                    q_loc = m.group(1) if m else "?"
                    to_channel = q_loc in QUEUE_ALERT_LOCALES
                    notify(f"🚨 Queue is live ({q_loc}): {label()}",
                           f"A waiting room showed up on the {q_loc} site - a drop is probably happening."
                           + ("" if to_channel else " (Not posted to the channel: other country.)"),
                           priority="urgent" if to_channel else "default",
                           links=BUY_LINKS, status=not to_channel)
                else:
                    notify(f"⚠️ Page changed - check now: {label()}",
                           f"The tracker got an unexpected page: {reason}. "
                           "Could be a drop, could be a hiccup.",
                           priority="high", links=PAGE_LINKS,
                           status=not PAGE_ALERTS_TO_TELEGRAM)

            if failures >= ERROR_ALERT_AFTER and not error_alerted:
                notify("Stock tracker: having trouble",
                       f"{failures} checks in a row failed or returned an unexpected page. "
                       "The site may be blocking requests or changed its layout.",
                       priority="default", links=PAGE_LINKS, status=True)
                error_alerted = True
        else:
            if error_alerted:
                notify("Stock tracker recovered", "Checks are working again.", priority="low", status=True)
            failures = 0
            error_alerted = False

        prev_check = status

        if status == "IN_STOCK":
            if last_status != "IN_STOCK":
                save_snapshot(html, status)
                in_stock_since = now
                reminders_sent = 0
                last_reminder = now
                alert_gen = page_generated(html) or datetime.now(timezone.utc)
                new_instock_gen = None
                what = "PRE-ORDER OPEN" if re.search(r"button: [A-Z_]*PRE_?ORDER", reason) else "IN STOCK"
                notify(f"🚨 {label()} {what}!",
                       f"Buy button changed on playstation.com. Go go go!\n({reason})",
                       priority="urgent", links=BUY_LINKS)
            elif reminders_sent < MAX_REMINDERS and now - last_reminder >= REMIND_EVERY \
                    and new_instock_gen:
                reminders_sent += 1
                last_reminder = now
                alert_gen, new_instock_gen = new_instock_gen, None
                notify(f"{label()} still in stock",
                       f"Still buyable on a page Sony generated at "
                       f"{alert_gen.astimezone():%H:%M:%S}.", priority="high", links=BUY_LINKS)
        elif status == "SOLD_OUT" and last_status == "IN_STOCK":
            notify(f"{label()} sold out again", "Back to waiting. 😔", priority="low")

        if status in ("SOLD_OUT", "IN_STOCK"):
            if status != last_status or gen:
                save_state(status, state_gen)
            last_status = status

        time.sleep(max(15, CHECK_INTERVAL + random.randint(-JITTER, JITTER)))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Stopped.")
