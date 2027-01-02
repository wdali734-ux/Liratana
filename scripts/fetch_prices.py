#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
جلب أسعار الصرف والذهب والسلع اليومية لمشروع «ليرتنا» وتحديث:
  - data/prices.json
  - data/price-history.json

المصادر:
  - sp-today.com : الدولار واليورو والليرة التركية والذهب (بيانات JSON مضمّنة في صفحات HTML)
  - prices.sy    : أسعار سلع غذائية وأساسية حسب المحافظة (صفحات HTML)
  - Google Sheets (gviz CSV) : مصدر إضافي/احتياطي للسلع العامة وأسعار الصرف
  - syria-ex.com : الريال السعودي والدرهم الإماراتي وعملات أخرى واحتياطي للذهب والليرة الذهبية والأونصة

الاستخدام (من جذر المشروع):
  python3 scripts/fetch_prices.py            # جلب ودمج وتحديث ملفات data/
  python3 scripts/fetch_prices.py --dry-run  # جلب ودمج وفحص دون كتابة أي ملف
  python3 scripts/fetch_prices.py --check    # فحص صحة ومخطط الملفات الحالية فقط

الجدولة (Termux / cron) — كل ساعة (بتوقيت دمشق UTC+3 على مدار السنة):
  7 * * * * cd /data/data/com.termux/files/home/projects/liratna && \
    mkdir -p logs && python3 scripts/fetch_prices.py >> logs/fetch_prices.log 2>&1
  # Termux: pkg install cronie termux-services ثم crontab -e
  # يعمل السكربت بقفل (lock) يمنع التشغيل المتزامن.

مقياس العملة (مهم):
  كل القيم النقدية المخزّنة في data/prices.json وفي data/price-history.json
  (items.p, items.old, items.buy, rates, gold, currencies) هي بمقياس
  **الليرة السورية القديمة** base_currency = "SYP_OLD"، وهو مقياس كل المصادر
  الحالية (sp-today المضمّن 14200، Google Sheets 15900، prices.sy 16,800...).
  العلاقة الرسمية: 100 ل.س قديمة = 1 ل.س جديدة (SYP_OLD_PER_SYP_NEW).
  لا تُقسم القيم المخزّنة هنا؛ التحويل إلى الليرة الجديدة مسؤولية الواجهة.

  استثناء موثّق: بعض بطاقات prices.sy (حلب، تحديث 2026/10/20) سُجّلت بمقياس
  الليرة الجديدة (مثل اندومي 35–80، سكر 85، حليب بودرة 460، مربى 321). أعلى
  قيمة بمقياس جديد مرصودة في الفئات المختارة هي 460، وأصغر قيمة بعد التحويل
  إلى القديم هي 3,500 (بينما أصغر سعر قديم أصلي في prices.sy نحو 15,800).
  لذلك فإن أي سعر من prices.sy < PRICES_SY_NEW_SCALE_LIMIT = 1,000 يُعامل
  كمقياس جديد ويُضرب في 100 (SYP_OLD_PER_SYP_NEW) عند القراءة، مع ترحيل
  العناصر القديمة المخزّنة بنفس القاعدة مرة واحدة (القيم المحوَّلة >= 1,000
  فلا تُحوَّل مجدداً).
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import fcntl
import hashlib
import io
import json
import logging
import math
import os
import re
import sys
import tempfile
import time
import unicodedata
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib import error, parse as urlparse, request

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
PRICES_PATH = DATA_DIR / "prices.json"
HISTORY_PATH = DATA_DIR / "price-history.json"

TZ_SYRIA = timezone(timedelta(hours=3), name="Asia/Damascus")
CITIES = ["دمشق", "حلب", "حمص", "اللاذقية", "طرطوس", "حماة", "إدلب"]
CITY_ALIASES = {"حماه": "حماة", "حماة": "حماة"}
GOLD_ITEM_NAMES = {
    "21": "الذهب عيار 21 قيراط",
    "18": "الذهب عيار 18 قيراط",
}
SOURCE_DESCRIPTION = "sp-today.com، prices.sy، Google Sheets (gviz CSV)، syria-ex.com"
# مقياس التخزين الأساسي: الليرة السورية القديمة (قبل حذف الصفرين).
BASE_CURRENCY = "SYP_OLD"
# ثابت مركزي للتحويل: 100 ل.س قديمة = 1 ل.س جديدة.
SYP_OLD_PER_SYP_NEW = 100
# حدّ تمييز مقياس الليرة الجديدة في prices.sy: أعلى قيمة جديدة مرصودة في
# الفئات المختارة 460 (< 1000)، وأصغر قيمة بعد التحويل 3,500 (>= 1000)، لذا
# فالقيمة < 1000 تُحوَّل مرة واحدة فقط ولا تُحوَّل مجدداً في التشغيل التالي.
PRICES_SY_NEW_SCALE_LIMIT = 1_000
MAX_PRICE = 1_000_000_000
MAX_CHANGE_RATIO = 0.50
HISTORY_MAX_SNAPSHOTS = 365
SOURCE_NAMES = ("sp-today.com", "prices.sy", "google-sheets", "syria-ex.com")
SOURCES_META_STALE_AFTER = 3

SP_TODAY_BASE = "https://sp-today.com"
SP_TODAY_CURRENCY_PAGES = {
    "USD": "/currency/us-dollar",
    "EUR": "/currency/euro",
    "TRY": "/currency/turkish-lira",
}
SP_TODAY_GOLD_URL = SP_TODAY_BASE + "/gold/21k/syp"
SP_TODAY_GOLD_FALLBACK_URL = SP_TODAY_BASE + "/gold"
SP_TODAY_ENERGY_URL = SP_TODAY_BASE + "/energy"
# (الاسم المعروض، نص العنوان في الصفحة، الوحدة)
SP_TODAY_ENERGY_SPECS = (
    ("بنزين 90", "بنزين 90", "لتر"),
    ("بنزين 95", "بنزين 95", "لتر"),
    ("مازوت", "مازوت", "لتر"),
    ("غاز منزلي 10 كغ", "غاز", "أسطوانة"),
    ("كهرباء منازل أقل من 300 ك.و.س", "منازل (أقل من 300 ك.و.س)", "ك.و.س"),
    ("كهرباء منازل أكثر من 300 ك.و.س", "منازل (أكثر من 300 ك.و.س)", "ك.و.س"),
)

# syria-ex.com يوفر أسعار عملات إضافية (الريال السعودي، الدرهم الإماراتي، إلخ)
# بمقياس الليرة السورية الجديدة (يُضرب في 100 للتحويل إلى SYP_OLD).
SYRIA_EX_BASE = "https://syria-ex.com"
SYRIA_EX_URL = SYRIA_EX_BASE

PRICES_SY_BASE = "https://prices.sy"
# فئات أساسية: مواد غذائية، لحومات، لحوم، محروقات، فواكه، خضار،
# بقوليات ومعكرونة، منظفات، اندومي، حليب بودرة، خدمات (11)،
# سوبر ماركت (17)، مخابز (32).
PRICES_SY_CATEGORIES = [1, 2, 3, 5, 8, 9, 10, 14, 22, 26, 28, 11, 17, 32]
# استعلامات بحث إضافية على prices.sy
PRICES_SY_SEARCHES = ("متة", "خبز")
# الفئات التي تُحوَّل أسعارها من مقياس الليرة الجديدة إلى القديمة (×100)
# دون استثناء، حتى لو تجاوزت القيمة الخام حدّ PRICES_SY_NEW_SCALE_LIMIT.
PRICES_SY_FORCE_SCALE_CATEGORIES = frozenset({17})

# قيم احتياطية تُستخدم تلقائياً عند غياب البيانات من المصادر الحية.
FALLBACK_ITEMS = (
    {
        "n": "ربطة الخبز التمويني", "c": "مخابز", "p": 4000,
        "old": None, "buy": None, "unit": "ربطة", "city": None,
    },
    {
        "n": "خبز سياحي", "c": "مخابز", "p": 21300,
        "old": None, "buy": None, "unit": "ربطة", "city": "حماة",
    },
    {
        "n": "خبز تنور سياحي حلب", "c": "مخابز", "p": 7000,
        "old": None, "buy": None, "unit": "قطعة", "city": "حلب",
    },
    {
        "n": "خارطة الخضراء متة 200 غ", "c": "مواد غذائية", "p": 16500,
        "old": None, "buy": None, "unit": "قطعة", "city": "حلب",
    },
    {
        "n": "خارطة الخضراء متة 25 غ", "c": "مواد غذائية", "p": 2500,
        "old": None, "buy": None, "unit": "قطعة", "city": "حلب",
    },
    {
        "n": "باقة سيريتل 15GB", "c": "خدمات واتصالات", "p": 87000,
        "old": None, "buy": None, "unit": "باقة", "city": None,
    },
    {
        "n": "باقة سيريتل 30GB", "c": "خدمات واتصالات", "p": 133000,
        "old": None, "buy": None, "unit": "باقة", "city": None,
    },
    {
        "n": "باقة سيريتل 100GB", "c": "خدمات واتصالات", "p": 200000,
        "old": None, "buy": None, "unit": "باقة", "city": None,
    },
    {
        "n": "باقة MTN 3GB ساعية", "c": "خدمات واتصالات", "p": 3000,
        "old": None, "buy": None, "unit": "باقة", "city": None,
    },
    {
        "n": "باقة MTN 5GB ساعية", "c": "خدمات واتصالات", "p": 4500,
        "old": None, "buy": None, "unit": "باقة", "city": None,
    },
    {
        "n": "باقة MTN إضافية 1", "c": "خدمات واتصالات", "p": 48000,
        "old": None, "buy": None, "unit": "باقة", "city": None,
    },
    {
        "n": "باقة MTN إضافية 2", "c": "خدمات واتصالات", "p": 84000,
        "old": None, "buy": None, "unit": "باقة", "city": None,
    },
    {
        "n": "إنترنت منزلي ADSL", "c": "خدمات واتصالات", "p": 185800,
        "old": None, "buy": None, "unit": "ADSL", "city": None,
    },
    {
        "n": "إنترنت موبايل", "c": "خدمات واتصالات", "p": 21800,
        "old": None, "buy": None, "unit": "موبايل", "city": None,
    },
)
# أسماء بديلة تُطابق عناصر المصادر الحية حتى لا يتكرر العنصر نفسه.
FALLBACK_ITEM_ALIASES = {
    "إنترنت منزلي ADSL": ("إنترنت منزلي",),
}

GOOGLE_SHEET_CSV_URL = (
    "https://docs.google.com/spreadsheets/d/"
    "1Wp8kmQv90KlqeY4C6asgdle4XM9jJrabIVF1BxVrCZA/gviz/tq?tqx=out:csv"
)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
HTTP_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ar,en;q=0.7",
    "Cache-Control": "no-cache",
}

HOST_INTERVALS = {
    "sp-today.com": 1.5,
    "prices.sy": 2.0,
    "docs.google.com": 1.5,
    "syria-ex.com": 2.0,
}
DEFAULT_HOST_INTERVAL = 1.5
RETRY_BACKOFF_BASE = 1.0
MAX_RETRY_WAIT = 30.0


class FetchError(RuntimeError):
    """فشل جلب مصدر بعد استنفاد المحاولات."""


class DataFileError(RuntimeError):
    """ملف بيانات موجود لكنه غير صالح ولا يجب استبداله."""


@dataclass
class SourceResult:
    status: str = "failed"
    items: list[dict] = field(default_factory=list)
    rates: list[dict] = field(default_factory=list)
    currencies: dict = field(default_factory=dict)
    gold: dict = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


class RateLimiter:
    """يضمن минимаة فاصل زمني بين الطلبات لكل مضيف."""

    def __init__(self, intervals: dict[str, float] | None = None,
                 default_interval: float = DEFAULT_HOST_INTERVAL) -> None:
        self.intervals = intervals or HOST_INTERVALS
        self.default_interval = default_interval
        self._last_request: dict[str, float] = {}

    def wait(self, url: str) -> None:
        host = urlparse.urlparse(url).netloc.lower()
        interval = self.intervals.get(host, self.default_interval)
        last = self._last_request.get(host)
        if last is not None:
            delay = last + interval - time.monotonic()
            if delay > 0:
                time.sleep(delay)
        self._last_request[host] = time.monotonic()


DEFAULT_LIMITER = RateLimiter()


def fetch_url(url: str, *, timeout: float, retries: int,
              limiter: RateLimiter | None = None) -> str:
    """جلب نص URL مع مهلة وإعادة محاولات وتباعد أسّي وحدّ للمعدل."""
    limiter = limiter or DEFAULT_LIMITER
    retries = max(1, int(retries))
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        limiter.wait(url)
        req = request.Request(url, headers=HTTP_HEADERS, method="GET")
        try:
            with request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if status != 200:
                    raise error.HTTPError(url, status, "HTTP غير متوقع", resp.headers, None)
                raw = resp.read()
                charset = resp.headers.get_content_charset() or "utf-8"
                return raw.decode(charset, errors="replace")
        except error.HTTPError as exc:
            last_error = exc
            retry_after = None
            if exc.headers:
                retry_after = exc.headers.get("Retry-After")
            if exc.code not in (408, 425, 429, 500, 502, 503, 504):
                logging.warning("فشل جلب %s: HTTP %s", url, exc.code)
                break
            wait = _backoff_wait(attempt, retry_after)
        except (error.URLError, TimeoutError, OSError, UnicodeError) as exc:
            last_error = exc
            wait = _backoff_wait(attempt, None)
        if attempt < retries:
            logging.warning(
                "فشل جلب %s (محاولة %d/%d): %s؛ إعادة المحاولة بعد %.1f ثانية",
                url, attempt, retries, last_error, wait,
            )
            time.sleep(wait)
    raise FetchError(f"تعذر جلب {url}: {last_error}")


def _backoff_wait(attempt: int, retry_after: str | None) -> float:
    if retry_after:
        try:
            return min(max(0.0, float(retry_after)), MAX_RETRY_WAIT)
        except ValueError:
            pass
    return min(RETRY_BACKOFF_BASE * (2 ** (attempt - 1)), MAX_RETRY_WAIT)


# ---------------------------------------------------------------------------
# أدوات الوقت والأرقام والتحقق
# ---------------------------------------------------------------------------

def now_syria() -> datetime:
    return datetime.now(timezone.utc).astimezone(TZ_SYRIA)


def iso_syria(dt: datetime) -> str:
    return dt.astimezone(TZ_SYRIA).isoformat(timespec="seconds")


def normalize_iso_syria(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ_SYRIA)
    return iso_syria(dt)


def _is_syria_iso(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return dt.tzinfo is not None and dt.utcoffset() == timedelta(hours=3)


ARABIC_DIGITS = str.maketrans(
    "٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789"
)


def parse_positive_number(raw: object) -> int | float | None:
    """يحوّل قيمة إلى رقم موجب منطقي أو None (يرفض الفراغ/الصفر/السالب/الشاذ)."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
    else:
        text = str(raw).translate(ARABIC_DIGITS)
        text = text.replace("٬", "").replace("٫", ".")
        match = re.search(r"-?\d[\d,]*(?:\.\d+)?", text)
        if not match:
            return None
        try:
            value = float(match.group(0).replace(",", ""))
        except ValueError:
            return None
    if not math.isfinite(value) or value <= 0 or value > MAX_PRICE:
        return None
    if abs(value - round(value)) < 1e-9:
        return int(round(value))
    return round(value, 2)


def _valid_price(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value) and 0 < value <= MAX_PRICE


def _plausible_change(new_value: int | float, old_value: object) -> bool:
    """يرفض التغيّر الشاذ (> 50%) مقارنة بقيمة سابقة صالحة."""
    if not _valid_price(old_value):
        return True
    return abs(float(new_value) - float(old_value)) / float(old_value) <= MAX_CHANGE_RATIO


def evaluate_price_jump(new_value: object, reference: object) -> dict:
    """Return whether a candidate price is within the allowed reference range."""
    if not _valid_price(new_value) or not _valid_price(reference):
        return {"ok": True, "change_pct": None}
    change_pct = abs(float(new_value) - float(reference)) / float(reference) * 100
    return {
        "ok": change_pct <= MAX_CHANGE_RATIO * 100,
        "change_pct": change_pct,
    }


def get_latest_history_reference(history: dict | None, section: str, key: str,
                                 exclude_date: str | None = None) -> dict | None:
    """Get the newest valid archived price, excluding a given date."""
    if not isinstance(history, dict) or not isinstance(history.get("snapshots"), list):
        return None
    snapshots = [
        snapshot for snapshot in history["snapshots"]
        if isinstance(snapshot, dict)
        and _valid_date_str(snapshot.get("date"))
        and (exclude_date is None or snapshot["date"] != exclude_date)
    ]
    for snapshot in sorted(snapshots, key=lambda value: value["date"], reverse=True):
        section_data = snapshot.get(section)
        entry = section_data.get(key) if isinstance(section_data, dict) else None
        if not isinstance(entry, dict):
            continue
        value = entry.get("price") if section == "rates" or section == "gold" else entry.get("sell")
        if _valid_price(value):
            return {"value": value, "date": snapshot["date"], "source": "history"}
    return None


def _record_rejection(rejected: list[dict] | None, label: str, value: object,
                      reference: dict | None, reason: str,
                      change_pct: float | None = None) -> None:
    reference_value = reference.get("value") if isinstance(reference, dict) else None
    reference_date = reference.get("date") if isinstance(reference, dict) else None
    details = (
        f"PRICE_REJECTED: {label}: {reason}; value={value}; "
        f"reference={reference_value if reference_value is not None else 'none'}"
    )
    if reference_date:
        details += f" ({reference_date})"
    if change_pct is not None:
        details += f"; change={change_pct:.2f}%"
    logging.warning("%s", details)
    if rejected is not None:
        rejected.append({
            "label": label,
            "value": value,
            "reference": reference_value,
            "reference_date": reference_date,
            "change_pct": change_pct,
            "reason": reason,
        })


def _accept_price_change(value: object, reference_value: object,
                         rejected: list[dict] | None, label: str) -> bool:
    jump = evaluate_price_jump(value, reference_value)
    if not jump["ok"]:
        _record_rejection(
            rejected, label, value,
            {"value": reference_value, "source": "current"},
            "تغيّر شاذ يتجاوز 50%", jump["change_pct"],
        )
    return jump["ok"]


def _validate_old_change(prefix: str, current: object, old_value: object,
                         errors: list[str]) -> None:
    """يتأكد من أن السعر الحالي لا يبتعد عن السابق بأكثر من الحد المسموح."""
    if old_value is None or not _valid_price(current) or not _valid_price(old_value):
        return
    if not _plausible_change(current, old_value):
        errors.append(
            f"{prefix}: تغيّر شاذ عن السعر السابق "
            f"({old_value} → {current}، يتجاوز {int(MAX_CHANGE_RATIO * 100)}%)"
        )


# ---------------------------------------------------------------------------
# قراءة وكتابة JSON
# ---------------------------------------------------------------------------

def load_json_file(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise DataFileError(f"تعذر قراءة {path}: {exc}") from exc
    if not raw.strip():
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise DataFileError(f"ملف JSON غير صالح {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise DataFileError(f"جذر {path} يجب أن يكون كائن JSON")
    return data


def write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(path.name + ".tmp")
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()


class RunLock:
    """قفل بسيط عبر flock يمنع تشغيل نسختين متزامنتين."""

    def __init__(self) -> None:
        self._handle = None
        self._path = PROJECT_ROOT / ".fetch.lock"

    def __enter__(self) -> "RunLock":
        self._handle = open(self._path, "a+", encoding="utf-8")
        try:
            fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self._handle.close()
            self._handle = None
            raise RuntimeError("هناك تشغيل آخر للسكربت قيد التنفيذ (lock)") from exc
        self._handle.seek(0)
        self._handle.truncate()
        self._handle.write(f"pid={os.getpid()} started={iso_syria(now_syria())}\n")
        self._handle.flush()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._handle is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
            self._handle.close()
            self._handle = None


# ---------------------------------------------------------------------------
# محلل صفحات prices.sy
# ---------------------------------------------------------------------------

class PricesSyParser(HTMLParser):
    """يستخرج بطاقات الأسعار من HTML الخاص بـ prices.sy اعتماداً على الأصناف."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.cards: list[dict] = []
        self._in_card = False
        self._depth = 0
        self._current: dict | None = None
        self._capture: str | None = None
        self._buf: list[str] = []
        self._in_meta = False
        self._in_meta_span = False
        self._span_buf: list[str] = []

    @staticmethod
    def _classes(attrs: list[tuple[str, str | None]]) -> list[str]:
        for key, value in attrs:
            if key == "class" and value:
                return value.split()
        return []

    def handle_starttag(self, tag: str, attrs) -> None:
        classes = self._classes(attrs)
        if not self._in_card:
            if tag == "div" and "price-card" in classes:
                self._in_card = True
                self._depth = 1
                self._current = {
                    "name": "", "location": "", "price_text": "",
                    "meta": [], "date": "",
                }
                self._capture = None
                self._buf = []
                self._in_meta = False
                self._in_meta_span = False
            return

        if tag == "div":
            self._depth += 1
        if self._capture is not None:
            return
        if tag == "h2" and "p-title" in classes:
            self._capture, self._buf = "name", []
        elif tag == "div" and "p-location" in classes:
            self._capture, self._buf = "location", []
        elif tag == "p" and "p-price" in classes:
            self._capture, self._buf = "price_text", []
        elif tag == "span" and "p-date" in classes:
            self._capture, self._buf = "date", []
        elif tag == "p" and "p-meta" in classes:
            self._in_meta = True
            if self._current is not None:
                self._current["meta"] = []
        elif tag == "span" and self._in_meta:
            self._in_meta_span = True
            self._span_buf = []

    def handle_data(self, data: str) -> None:
        if self._capture is not None:
            self._buf.append(data)
        if self._in_meta_span:
            self._span_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if not self._in_card:
            return
        if self._capture is not None:
            if (
                (self._capture == "name" and tag == "h2")
                or (self._capture == "location" and tag == "div")
                or (self._capture == "price_text" and tag == "p")
                or (self._capture == "date" and tag == "span")
            ):
                if self._current is not None:
                    self._current[self._capture] = " ".join("".join(self._buf).split())
                self._capture = None
                self._buf = []
        if self._in_meta_span and tag == "span":
            if self._current is not None:
                self._current["meta"].append(" ".join("".join(self._span_buf).split()))
            self._in_meta_span = False
            self._span_buf = []
        if tag == "p" and self._in_meta:
            self._in_meta = False

        if tag == "div":
            self._depth -= 1
            if self._depth <= 0:
                if self._current is not None:
                    self.cards.append(self._current)
                self._current = None
                self._in_card = False
                self._capture = None
                self._in_meta = False
                self._in_meta_span = False


def _clean_product_name(raw: str) -> str:
    name = " ".join(raw.split())
    name = re.sub(r"^[\s⭐★*]+", "", name).strip()
    return name


def normalize_prices_sy_price(raw: object, *,
                              force_new_scale: bool = False) -> tuple[int | float | None, bool]:
    """يحوّل سعر prices.sy إلى مقياس SYP_OLD.

    يعيد (السعر، هل حُوِّل من مقياس الليرة الجديدة). أي قيمة أقل من
    PRICES_SY_NEW_SCALE_LIMIT تُعامل كأنها بالليرة الجديدة وتُضرب في
    SYP_OLD_PER_SYP_NEW (100). عند force_new_scale تُضرب القيمة دائماً في 100
    مهما كان حجمها (يُستخدم لفئة السوبر ماركت 17).
    """
    price = parse_positive_number(raw)
    if price is None:
        return None, False
    if force_new_scale or price < PRICES_SY_NEW_SCALE_LIMIT:
        converted = int(round(float(price) * SYP_OLD_PER_SYP_NEW))
        if converted > MAX_PRICE:
            return None, False
        return converted, True
    return price, False


def _canonical_prices_sy_category(category: str, name: str) -> str:
    """يوحّد أسماء التصنيفات القادمة من prices.sy مع تصنيفات الواجهة."""
    if category == "خدمات":
        return "خدمات واتصالات"
    if category in ("قسم المعجنات", "مواد غذائية") and re.search(r"(?:^|\s)خبز(?:\s|$)", name):
        return "مخابز"
    return category


def _parse_prices_sy_card(card: dict, *,
                          force_new_scale: bool = False) -> tuple[dict | None, bool]:
    """يحلّل بطاقة prices.sy ويعيد (العنصر أو None، هل حُوِّل السعر من مقياس جديد)."""
    name = _clean_product_name(card.get("name", ""))
    if not name or len(name) > 200:
        return None, False

    location = card.get("location", "")
    parts = [part.strip() for part in location.split("|")]
    city_raw = parts[0].replace("📍", "").strip() if parts else ""
    city = CITY_ALIASES.get(city_raw, city_raw)
    if city not in CITIES:
        return None, False
    category = ""
    if len(parts) > 1:
        category = parts[1].replace("🏷️", "").strip()
    if not category:
        return None, False
    category = _canonical_prices_sy_category(category, name)

    price, converted = normalize_prices_sy_price(
        card.get("price_text", ""), force_new_scale=force_new_scale
    )
    if price is None:
        return None, False
    meta = card.get("meta") or []
    unit = meta[1].strip() if len(meta) > 1 else ""
    return {
        "n": name,
        "c": category,
        "p": price,
        "old": None,
        "buy": None,
        "unit": unit,
        "city": city,
    }, converted


def fetch_prices_sy(*, timeout: float, retries: int,
                    limiter: RateLimiter | None = None) -> SourceResult:
    result = SourceResult()
    items_by_key: dict[tuple[str, str], dict] = {}
    categories_ok = 0
    categories_failed = 0
    scale_converted = 0
    requests: list[tuple[str, bool, str]] = [
        (
            f"{PRICES_SY_BASE}/index.php?gov=&cat={cat_id}&search=",
            cat_id in PRICES_SY_FORCE_SCALE_CATEGORIES,
            f"الفئة {cat_id}",
        )
        for cat_id in PRICES_SY_CATEGORIES
    ]
    requests.extend(
        (
            f"{PRICES_SY_BASE}/index.php?gov=&cat=&search={urlparse.quote(term)}",
            False,
            f"البحث «{term}»",
        )
        for term in PRICES_SY_SEARCHES
    )
    for url, force_new_scale, label in requests:
        try:
            html = fetch_url(url, timeout=timeout, retries=retries, limiter=limiter)
        except FetchError as exc:
            categories_failed += 1
            result.errors.append(str(exc))
            logging.warning("prices.sy: تعذر جلب %s", label)
            continue
        categories_ok += 1
        parser = PricesSyParser()
        try:
            parser.feed(html)
            parser.close()
        except Exception as exc:  # noqa: BLE001 - نحمي التشغيل من HTML شاذ
            categories_failed += 1
            result.errors.append(f"{label}: خطأ تحليل HTML: {exc}")
            logging.warning("prices.sy: خطأ تحليل %s: %s", label, exc)
            continue
        for card in parser.cards:
            item, converted = _parse_prices_sy_card(
                card, force_new_scale=force_new_scale
            )
            if item is None:
                continue
            key = (item["n"], item["city"])
            if key not in items_by_key:
                items_by_key[key] = item
                if converted:
                    scale_converted += 1
    if scale_converted:
        logging.info(
            "prices.sy: طُبّع %d سعراً من مقياس الليرة الجديدة إلى القديمة (×%d)",
            scale_converted, SYP_OLD_PER_SYP_NEW,
        )
    result.items = list(items_by_key.values())
    if not result.items:
        result.status = "failed"
    elif categories_failed:
        result.status = "partial"
    else:
        result.status = "ok"
    return result


# ---------------------------------------------------------------------------
# محلل بيانات sp-today المضمّنة (Next.js RSC)
# ---------------------------------------------------------------------------

def extract_rsc_payload(html: str) -> str:
    chunks = re.findall(
        r"self\.__next_f\.push\((\[.*?\])\)</script>", html, flags=re.S
    )
    parts: list[str] = []
    for chunk in chunks:
        try:
            parsed = json.loads(chunk)
        except (ValueError, TypeError):
            continue
        if (
            isinstance(parsed, list)
            and len(parsed) > 1
            and isinstance(parsed[1], str)
        ):
            parts.append(parsed[1])
    return "".join(parts)


def find_json_value(payload: str, key: str, predicate):
    needle = f'"{key}":'
    decoder = json.JSONDecoder()
    start = 0
    while True:
        idx = payload.find(needle, start)
        if idx < 0:
            return None
        pos = idx + len(needle)
        while pos < len(payload) and payload[pos].isspace():
            pos += 1
        if pos < len(payload) and payload[pos] in "{[":
            try:
                value, _end = decoder.raw_decode(payload, pos)
            except ValueError:
                value = None
            if value is not None and predicate(value):
                return value
        start = idx + len(needle)


def _parse_sp_currency_page(html: str) -> dict | None:
    payload = extract_rsc_payload(html)
    if not payload:
        return None
    return find_json_value(
        payload, "currency",
        lambda obj: isinstance(obj, dict) and "code" in obj and "cities" in obj,
    )


def _extract_damascus(cities: object) -> dict | None:
    if not isinstance(cities, dict):
        return None
    damascus = cities.get("damascus")
    return damascus if isinstance(damascus, dict) else None


def _parse_sp_gold_structured(html: str) -> dict | None:
    payload = extract_rsc_payload(html)
    if not payload:
        return None
    data = find_json_value(
        payload, "data",
        lambda obj: isinstance(obj, dict) and "karats" in obj,
    )
    if not isinstance(data, dict):
        return None
    karats = data.get("karats")
    if not isinstance(karats, list):
        return None
    wanted = {"21K": "21", "18K": "18"}
    out: dict[str, dict] = {}
    for entry in karats:
        if not isinstance(entry, dict):
            continue
        code = wanted.get(str(entry.get("karat", "")).upper())
        if not code:
            continue
        city_data = _extract_damascus(entry.get("cities"))
        if not city_data:
            continue
        sell = parse_positive_number(city_data.get("sell"))
        buy = parse_positive_number(city_data.get("buy"))
        prev_close = parse_positive_number(city_data.get("prev_close"))
        if sell is None:
            continue
        out[code] = {
            "sell": sell,
            "buy": buy,
            "old": prev_close,
            "updated_at": normalize_iso_syria(entry.get("updated_at"))
            or normalize_iso_syria(data.get("updated_at")),
        }
    return out if len(out) == 2 else None


def _parse_sp_gold_fallback(html: str) -> dict | None:
    """احتياطي من صفحة /gold: يقرأ قيم initialValue لعيار 21 و18 في دمشق."""
    found: dict[str, dict] = {}
    pattern = re.compile(
        r'"type":"gold","karat":"(21k|18k)","city":"damascus",'
        r'"field":"(buy|sell)","initialValue":([0-9.]+)'
    )
    for karat_raw, field_name, value_raw in pattern.findall(html):
        code = "21" if karat_raw == "21k" else "18"
        value = parse_positive_number(value_raw)
        if value is None:
            continue
        found.setdefault(code, {})[field_name] = value
    out: dict[str, dict] = {}
    for code, fields in found.items():
        if "sell" not in fields:
            continue
        out[code] = {
            "sell": fields["sell"],
            "buy": fields.get("buy"),
            "old": None,
            "updated_at": None,
        }
    return out if len(out) == 2 else None


def _rsc_number_after_label(payload: str, label: str,
                            max_gap: int = 1500) -> int | float | None:
    """يبحث عن أول قيمة رقمية ``"value"`` بعد عنوان عربي داخل حِزم RSC."""
    needle = f'"children":"{label}"'
    start = 0
    while True:
        idx = payload.find(needle, start)
        if idx < 0:
            return None
        match = re.search(
            r'"value":\s*([0-9]+(?:\.[0-9]+)?)',
            payload[idx + len(needle): idx + len(needle) + max_gap],
        )
        if match:
            return parse_positive_number(match.group(1))
        start = idx + len(needle)


def _parse_sp_energy_items(html: str) -> list[dict]:
    """يستخرج أسعار الوقود والكهرباء الرسمية من صفحة sp-today.com/energy."""
    payload = extract_rsc_payload(html)
    if not payload:
        return []
    items: list[dict] = []
    for display_name, label, unit in SP_TODAY_ENERGY_SPECS:
        value = _rsc_number_after_label(payload, label)
        if value is None:
            continue
        items.append({
            "n": display_name,
            "c": "محروقات",
            "p": value,
            "old": None,
            "buy": None,
            "unit": unit,
            "city": None,
        })
    return items


def fetch_sp_today_energy(*, timeout: float, retries: int,
                          limiter: RateLimiter | None = None) -> SourceResult:
    """يجلب أسعار الطاقة والكهرباء من sp-today.com/energy ويصنّفها كمحروقات."""
    result = SourceResult()
    try:
        html = fetch_url(
            SP_TODAY_ENERGY_URL, timeout=timeout, retries=retries, limiter=limiter
        )
    except FetchError as exc:
        result.errors.append(str(exc))
        logging.warning("sp-today.com: تعذر جلب صفحة الطاقة: %s", exc)
        return result
    items = _parse_sp_energy_items(html)
    if not items:
        result.errors.append("لم يتم العثور على أسعار الطاقة في الصفحة")
        logging.warning("sp-today.com: لم تُعثر على أسعار طاقة قابلة للتحليل")
        return result
    result.items = items
    if len(items) >= len(SP_TODAY_ENERGY_SPECS):
        result.status = "ok"
    else:
        result.status = "partial"
        result.errors.append(
            f"نتائج الطاقة جزئية ({len(items)}/{len(SP_TODAY_ENERGY_SPECS)})"
        )
    return result


def fetch_sp_today(*, timeout: float, retries: int,
                   limiter: RateLimiter | None = None) -> SourceResult:
    result = SourceResult()
    components_ok = 0
    components_total = len(SP_TODAY_CURRENCY_PAGES) + 2

    for code, path in SP_TODAY_CURRENCY_PAGES.items():
        url = SP_TODAY_BASE + path
        try:
            html = fetch_url(url, timeout=timeout, retries=retries, limiter=limiter)
            currency = _parse_sp_currency_page(html)
            city_data = _extract_damascus(currency.get("cities")) if currency else None
            if not currency or not city_data:
                raise ValueError("بيانات العملة غير موجودة في الصفحة")
            if str(currency.get("code", "")).upper() != code:
                raise ValueError(f"رمز العملة المتوقع {code} غير مطابق")
            sell = parse_positive_number(city_data.get("sell"))
            buy = parse_positive_number(city_data.get("buy"))
            old = parse_positive_number(city_data.get("prev_close"))
            if sell is None:
                raise ValueError("سعر المبيع غير صالح")
            result.currencies[code] = {
                "sell": sell,
                "buy": buy,
                "old": old,
                "updated_at": normalize_iso_syria(currency.get("updated_at")),
            }
            if code == "USD":
                result.rates.append({
                    "n": "صرف الدولار - دمشق",
                    "c": "الصرف",
                    "p": sell,
                    "old": old,
                    "buy": buy,
                    "unit": "ل.س",
                    "city": "دمشق",
                })
            components_ok += 1
        except (FetchError, ValueError, TypeError) as exc:
            result.errors.append(f"{code}: {exc}")
            logging.warning("sp-today.com: تعذر جلب/تحليل صفحة %s: %s", code, exc)

    gold: dict | None = None
    try:
        html = fetch_url(SP_TODAY_GOLD_URL, timeout=timeout, retries=retries,
                         limiter=limiter)
        gold = _parse_sp_gold_structured(html)
        if not gold:
            raise ValueError("بنية بيانات الذهب غير متوقعة")
    except (FetchError, ValueError) as exc:
        result.errors.append(f"gold: {exc}")
        logging.warning("sp-today.com: فشل جلب صفحة الذهب الأساسية: %s", exc)
        try:
            html = fetch_url(SP_TODAY_GOLD_FALLBACK_URL, timeout=timeout,
                             retries=retries, limiter=limiter)
            gold = _parse_sp_gold_fallback(html)
            if not gold:
                raise ValueError("لم يتم العثور على أسعار الذهب في الصفحة الاحتياطية")
        except (FetchError, ValueError) as fallback_exc:
            result.errors.append(f"gold-fallback: {fallback_exc}")
            logging.warning("sp-today.com: فشل جلب/تحليل الذهب الاحتياطي: %s",
                            fallback_exc)
            gold = None
    if gold:
        result.gold = gold
        components_ok += 1

    energy_result = fetch_sp_today_energy(
        timeout=timeout, retries=retries, limiter=limiter
    )
    if energy_result.items:
        result.items.extend(energy_result.items)
    if energy_result.errors:
        result.errors.extend(f"energy: {err}" for err in energy_result.errors)
    if energy_result.status == "ok":
        components_ok += 1

    if components_ok == 0:
        result.status = "failed"
    elif components_ok < components_total:
        result.status = "partial"
    else:
        result.status = "ok"
    return result


# ---------------------------------------------------------------------------
# Google Sheets (CSV)
# ---------------------------------------------------------------------------

def fetch_google_sheets(*, timeout: float, retries: int,
                        limiter: RateLimiter | None = None) -> SourceResult:
    result = SourceResult()
    try:
        text = fetch_url(GOOGLE_SHEET_CSV_URL, timeout=timeout, retries=retries,
                         limiter=limiter)
        rows = list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))
    except (FetchError, csv.Error, ValueError) as exc:
        result.errors.append(str(exc))
        logging.warning("google-sheets: تعذر جلب/قراءة الجدول: %s", exc)
        return result

    if len(rows) < 2:
        result.errors.append("الجدول فارغ أو بلا صفوف بيانات")
        logging.warning("google-sheets: الجدول فارغ")
        return result

    headers = [cell.strip().lstrip("\ufeff") for cell in rows[0]]
    index_by_name = {
        "name": headers.index("name") if "name" in headers else 0,
        "category": headers.index("category") if "category" in headers else -1,
        "priceSYP": headers.index("priceSYP") if "priceSYP" in headers else -1,
        "oldprice": headers.index("oldprice") if "oldprice" in headers else -1,
        "buyprice": headers.index("buyprice") if "buyprice" in headers else -1,
        "unit": headers.index("unit") if "unit" in headers else -1,
    }
    if index_by_name["category"] < 0 or index_by_name["priceSYP"] < 0:
        result.errors.append("أعمدة الجدول غير متوقعة")
        logging.warning("google-sheets: أعمدة CSV غير مكتملة: %s", headers)
        return result

    def cell(row: list[str], name: str) -> str:
        idx = index_by_name[name]
        if idx < 0 or idx >= len(row):
            return ""
        return row[idx].strip()

    skipped = 0
    for row in rows[1:]:
        if not any(cell_text.strip() for cell_text in row):
            continue
        name = cell(row, "name")
        category = cell(row, "category")
        price = parse_positive_number(cell(row, "priceSYP"))
        if not name or not category or price is None:
            skipped += 1
            continue
        old_price = parse_positive_number(cell(row, "oldprice"))
        buy_price = parse_positive_number(cell(row, "buyprice"))
        unit = cell(row, "unit")
        if category == "الصرف" and "صرف الدولار" in name:
            city = next((c for c in CITIES if c in name), None)
            if city is None:
                skipped += 1
                continue
            result.rates.append({
                "n": f"صرف الدولار - {city}",
                "c": "الصرف",
                "p": price,
                "old": old_price,
                "buy": buy_price,
                "unit": "ل.س",
                "city": city,
            })
        else:
            result.items.append({
                "n": name,
                "c": category,
                "p": price,
                "old": old_price,
                "buy": buy_price,
                "unit": unit,
                "city": None,
            })
    if skipped:
        logging.info("google-sheets: تم تجاهل %d صفاً غير صالح", skipped)
    result.status = "ok" if (result.items or result.rates) else "failed"
    return result


# ---------------------------------------------------------------------------
# syria-ex.com : أسعار العملات والذهب (بمقياس الليرة الجديدة)
# ---------------------------------------------------------------------------

SYRIA_EX_GOLD_URL = SYRIA_EX_BASE + "/gold.php"
# أسماء العملات كما تظهر في شريط syria-ex.com إلى رموز ISO.
SYRIA_EX_CURRENCY_NAMES = {
    "الدولار الامريكي": "USD",
    "اليورو": "EUR",
    "الليرة التركية": "TRY",
    "الريال السعودي": "SAR",
    "الدرهم الاماراتي": "AED",
}
# العملات التي تُطلب من syria-ex.com؛ يُعطى sp-today.com أولوية لها عند النجاح.
SYRIA_EX_CURRENCY_CODES = tuple(SYRIA_EX_CURRENCY_NAMES.values())
SYRIA_EX_GOLD_ITEM_NAMES = {
    "ounce": "سعر أونصة الذهب عالمياً",
    "lira21": "الليرة الذهبية 21 قيراط",
}


def _syria_ex_to_syp_old(value: int | float | None) -> int | None:
    """يحوّل قيمة syria-ex.com (ليرة جديدة) إلى SYP_OLD (×100)."""
    if value is None:
        return None
    converted = int(round(float(value) * SYP_OLD_PER_SYP_NEW))
    return converted if _valid_price(converted) else None


def _syria_ex_plain_text(html: str, segment: str = "") -> str:
    source = segment or html
    source = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", " ", source)
    source = re.sub(r"<[^>]+>", " ", source)
    source = source.replace("&nbsp;", " ")
    return " ".join(source.split())


def _parse_syria_ex_currencies(html: str) -> dict[str, dict]:
    """يستخرج أسعار العملات من شريط <marquee> في syria-ex.com."""
    start = html.find("<marquee")
    end = html.find("</marquee>", start) if start >= 0 else -1
    segment = html[start:end] if start >= 0 and end > start else ""
    text = _syria_ex_plain_text(html, segment)
    pattern = re.compile(
        r"([\u0600-\u06FF][\u0600-\u06FF\s]*?)\s*مبيع:\s*"
        r"([0-9]+(?:\.[0-9]+)?)\s*شراء:\s*([0-9]+(?:\.[0-9]+)?)"
    )
    out: dict[str, dict] = {}
    for match in pattern.finditer(text):
        raw_name = " ".join(match.group(1).split())
        code = next(
            (
                cur_code
                for ar_name, cur_code in SYRIA_EX_CURRENCY_NAMES.items()
                if raw_name.endswith(ar_name)
            ),
            None,
        )
        if code is None or code not in SYRIA_EX_CURRENCY_CODES or code in out:
            continue
        sell = _syria_ex_to_syp_old(parse_positive_number(match.group(2)))
        if sell is None:
            continue
        buy = _syria_ex_to_syp_old(parse_positive_number(match.group(3)))
        out[code] = {
            "sell": sell,
            "buy": buy,
            "old": None,
            "updated_at": None,
        }
    return out


def _parse_syria_ex_gold(html: str) -> dict[str, dict]:
    """يستخرج أسعار غرام الذهب عيار 21 و18 من صفحة الذهب في syria-ex.com."""
    text = _syria_ex_plain_text(html)
    out: dict[str, dict] = {}
    for code in ("21", "18"):
        detailed = re.search(
            rf"ذهب عيار {code} غرام\s+([0-9][0-9.,]*)\s+[0-9][0-9.,]*\s*"
            rf"\(\s*([0-9][0-9.,]*)\s*\)",
            text,
        )
        if detailed:
            sell = _syria_ex_to_syp_old(parse_positive_number(detailed.group(1)))
            old = _syria_ex_to_syp_old(parse_positive_number(detailed.group(2)))
            if sell is not None:
                out[code] = {"sell": sell, "buy": None, "old": old, "updated_at": None}
            continue
        simple = re.search(
            rf"ذهب عيار {code} غرام\s*:\s*([0-9][0-9.,]*)",
            text,
        )
        if simple:
            sell = _syria_ex_to_syp_old(parse_positive_number(simple.group(1)))
            if sell is not None:
                out[code] = {"sell": sell, "buy": None, "old": None, "updated_at": None}
    return out


def _parse_syria_ex_gold_items(html: str) -> list[dict]:
    """ينتج عناصر احتياطية للأونصة والليرة الذهبية من صفحة الذهب."""
    text = _syria_ex_plain_text(html)
    items: list[dict] = []
    patterns = {
        "ounce": (r"اونصة عيار 24 غرام\s*:\s*([0-9][0-9.,]*)", "أونصة"),
        "lira21": (r"ليرة عيار 21 غرام\s*:\s*([0-9][0-9.,]*)", "ليرة"),
    }
    for key, (pattern, unit) in patterns.items():
        match = re.search(pattern, text)
        if not match:
            continue
        price = _syria_ex_to_syp_old(parse_positive_number(match.group(1)))
        if price is None:
            continue
        items.append({
            "n": SYRIA_EX_GOLD_ITEM_NAMES[key],
            "c": "الذهب",
            "p": price,
            "old": None,
            "buy": None,
            "unit": unit,
            "city": None,
        })
    return items


def fetch_syria_ex(*, timeout: float, retries: int,
                   limiter: RateLimiter | None = None) -> SourceResult:
    result = SourceResult()
    try:
        html = fetch_url(SYRIA_EX_GOLD_URL, timeout=timeout, retries=retries,
                         limiter=limiter)
    except FetchError as exc:
        result.errors.append(str(exc))
        logging.warning("syria-ex.com: تعذر جلب صفحة الذهب: %s", exc)
        return result

    currencies = _parse_syria_ex_currencies(html)
    gold = _parse_syria_ex_gold(html)
    items = _parse_syria_ex_gold_items(html)
    result.currencies = currencies
    result.gold = gold
    result.items = items

    if not currencies and not gold:
        result.errors.append("لم يتم العثور على أسعار عملات أو ذهب في الصفحة")
        logging.warning("syria-ex.com: لم تُعثر على بيانات قابلة للتحليل")
        return result
    if not currencies:
        result.errors.append("لم يتم العثور على أسعار عملات في الصفحة")
    if not gold:
        result.errors.append("لم يتم العثور على أسعار ذهب في الصفحة")
    if currencies and gold:
        result.status = "ok"
    else:
        result.status = "partial"
        logging.warning("syria-ex.com: نتائج جزئية (%s)", "; ".join(result.errors))
    return result


# ---------------------------------------------------------------------------
# الدمج الانتقائي مع الحفاظ على البيانات السابقة
# ---------------------------------------------------------------------------

def _skeleton_prices() -> dict:
    return {
        "updated_at": None,
        "source": SOURCE_DESCRIPTION,
        "base_currency": BASE_CURRENCY,
        "cities": list(CITIES),
        "items": [],
        "rates": [],
        "gold": {},
        "currencies": {},
        "last_attempt_at": None,
        "sources": {
            "sp-today.com": "failed",
            "prices.sy": "failed",
            "google-sheets": "failed",
            "syria-ex.com": "failed",
        },
        "sources_meta": {
            name: {
                "status": "error",
                "last_ok_at": None,
                "last_hash": None,
                "stale_runs": 0,
            }
            for name in SOURCE_NAMES
        },
    }


def slugify_ar(value: object) -> str:
    """Create a stable Arabic-friendly slug from a display value."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = text.translate(str.maketrans({
        "أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا",
        "ؤ": "و", "ئ": "ي", "ى": "ي", "ـ": "",
    })).lower()
    slug = re.sub(r"[^\w]+", "-", text, flags=re.UNICODE).strip("-_")
    return slug or "item"


def _ensure_identifiers(items: list[dict], rates: list[dict]) -> None:
    used_slugs: set[str] = set()
    used_ids: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        base = slugify_ar(item.get("n"))
        slug = item.get("slug")
        if not isinstance(slug, str) or not slug or slug in used_slugs:
            slug = base
            city_suffix = slugify_ar(item.get("city")) if item.get("city") else ""
            category_suffix = slugify_ar(item.get("c")) if item.get("c") else ""
            for suffix in (city_suffix, category_suffix):
                if slug in used_slugs and suffix:
                    slug = f"{base}-{suffix}"
            candidate = slug
            suffix_number = 2
            while slug in used_slugs:
                slug = f"{candidate}-{suffix_number}"
                suffix_number += 1
            item["slug"] = slug
        used_slugs.add(slug)

        identifier = item.get("id")
        if not isinstance(identifier, str) or not identifier or identifier in used_ids:
            identifier = f"item-{slug}"
            candidate = identifier
            suffix_number = 2
            while identifier in used_ids:
                identifier = f"{candidate}-{suffix_number}"
                suffix_number += 1
            item["id"] = identifier
        used_ids.add(identifier)

    used_rate_ids: set[str] = set()
    for rate in rates:
        if not isinstance(rate, dict):
            continue
        identifier = rate.get("id")
        city = slugify_ar(rate.get("city"))
        if not isinstance(identifier, str) or not identifier or identifier in used_rate_ids:
            identifier = f"rate-{city}"
            candidate = identifier
            suffix_number = 2
            while identifier in used_rate_ids:
                identifier = f"{candidate}-{suffix_number}"
                suffix_number += 1
            rate["id"] = identifier
        used_rate_ids.add(identifier)


def _source_payload_hash(result: SourceResult) -> str:
    stable_items = sorted(
        result.items,
        key=lambda item: json.dumps(item, ensure_ascii=False, sort_keys=True),
    )
    stable_rates = sorted(
        result.rates,
        key=lambda rate: json.dumps(rate, ensure_ascii=False, sort_keys=True),
    )
    payload = {
        "items": stable_items,
        "rates": stable_rates,
        "currencies": result.currencies,
        "gold": result.gold,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _update_sources_meta(prices: dict, results: dict[str, SourceResult],
                         attempt_iso: str) -> None:
    previous_meta = prices.get("sources_meta")
    if not isinstance(previous_meta, dict):
        previous_meta = {}
    metadata = {}
    for name in SOURCE_NAMES:
        previous = previous_meta.get(name)
        if not isinstance(previous, dict):
            previous = {}
        stale_runs = previous.get("stale_runs")
        if isinstance(stale_runs, bool) or not isinstance(stale_runs, int) or stale_runs < 0:
            stale_runs = 0
        result = results[name]
        succeeded = result.status in ("ok", "partial") and bool(
            result.items or result.rates or result.currencies or result.gold
        )
        if succeeded:
            current_hash = _source_payload_hash(result)
            if current_hash == previous.get("last_hash"):
                stale_runs += 1
            else:
                stale_runs = 0
            metadata[name] = {
                "status": "stale" if stale_runs >= SOURCES_META_STALE_AFTER else "ok",
                "last_ok_at": attempt_iso,
                "last_hash": current_hash,
                "stale_runs": stale_runs,
            }
        else:
            metadata[name] = {
                "status": "error",
                "last_ok_at": normalize_iso_syria(previous.get("last_ok_at")),
                "last_hash": previous.get("last_hash")
                if isinstance(previous.get("last_hash"), str) else None,
                "stale_runs": stale_runs,
            }
    prices["sources_meta"] = metadata


def _find_item_index(items: list[dict], name: str, city: str | None) -> int:
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        item_city = item.get("city")
        if item.get("n") == name and item_city == city:
            return idx
    return -1


def _migrate_prices_sy_scale(items: list[dict]) -> int:
    """يرحّل عناصر prices.sy القديمة المخزّنة بمقياس الليرة الجديدة إلى SYP_OLD.

    عناصر prices.sy هي فقط العناصر التي تحمل city (السلع العامة city=null تأتي
    من Google Sheets بمقياس قديم أصلاً). يُعاد عدد العناصر التي حُوِّل سعرها.
    """
    migrated = 0
    for item in items:
        if not isinstance(item, dict) or item.get("city") is None:
            continue
        for key in ("p", "old", "buy"):
            value = item.get(key)
            if not _valid_price(value):
                continue
            if value < PRICES_SY_NEW_SCALE_LIMIT:
                converted = int(round(float(value) * SYP_OLD_PER_SYP_NEW))
                if _valid_price(converted):
                    item[key] = converted
                    if key == "p":
                        migrated += 1
    return migrated


def _ensure_fallback_items(items: list[dict]) -> bool:
    """يضيف القيم الاحتياطية للعناصر الغائبة عن نتائج المصادر الحية."""
    changed = False
    for entry in FALLBACK_ITEMS:
        name = entry["n"]
        city = entry.get("city")
        aliases = (name, *FALLBACK_ITEM_ALIASES.get(name, ()))
        exists = False
        for item in items:
            if not isinstance(item, dict) or item.get("n") not in aliases:
                continue
            if city is None or item.get("city") == city:
                exists = True
                break
        if exists:
            continue
        items.append({
            "n": name,
            "c": entry["c"],
            "p": entry["p"],
            "old": entry.get("old"),
            "buy": entry.get("buy"),
            "unit": entry.get("unit", ""),
            "city": city,
        })
        changed = True
    return changed


def _merge_item(items: list[dict], incoming: dict, source_label: str,
                reference: dict | None = None,
                rejected: list[dict] | None = None) -> bool:
    name = incoming.get("n")
    city = incoming.get("city")
    price = parse_positive_number(incoming.get("p"))
    if not isinstance(name, str) or not name.strip() or price is None:
        return False
    if city is not None and city not in CITIES:
        return False
    if city is None:
        city = None

    idx = _find_item_index(items, name, city)
    if idx < 0:
        reference = reference or (
            {"value": incoming.get("old"), "source": "old"}
            if _valid_price(incoming.get("old")) else None
        )
        jump = evaluate_price_jump(price, reference.get("value") if reference else None)
        if not jump["ok"]:
            _record_rejection(
                rejected, f"{source_label} / {name} ({city or 'عام'})", price,
                reference, "تغيّر شاذ يتجاوز 50%", jump["change_pct"],
            )
            return False
        item = {
            "n": name.strip(),
            "c": (incoming.get("c") or "").strip(),
            "p": price,
            "old": parse_positive_number(incoming.get("old")),
            "buy": parse_positive_number(incoming.get("buy")),
            "unit": (incoming.get("unit") or "").strip(),
            "city": city,
        }
        items.append(item)
        return True

    current = items[idx]
    if not isinstance(current, dict):
        return False
    previous_price = current.get("p") if _valid_price(current.get("p")) else None
    reference = reference or (
        {"value": incoming.get("old"), "source": "old"}
        if _valid_price(incoming.get("old")) else None
    ) or (
        {"value": previous_price, "source": "current"}
        if previous_price is not None else None
    )
    jump = evaluate_price_jump(price, reference.get("value") if reference else None)
    if not jump["ok"]:
        _record_rejection(
            rejected, f"{source_label} / {name} ({city or 'عام'})", price,
            reference, "تغيّر شاذ يتجاوز 50%", jump["change_pct"],
        )
        return False

    changed = False
    if current.get("p") != price:
        current["p"] = price
        changed = True
        incoming_old = parse_positive_number(incoming.get("old"))
        if incoming_old is None and previous_price is not None:
            current["old"] = previous_price

    incoming_old = parse_positive_number(incoming.get("old"))
    if incoming_old is not None and current.get("old") != incoming_old:
        if _accept_price_change(
            incoming_old, current.get("old"), rejected,
            f"{source_label} / {name} (السعر السابق)",
        ):
            current["old"] = incoming_old
            changed = True

    incoming_buy = parse_positive_number(incoming.get("buy"))
    if incoming_buy is not None and current.get("buy") != incoming_buy:
        is_gold_buy_above_price = (
            current.get("c") == "الذهب" and incoming_buy > price
        )
        if not is_gold_buy_above_price and _accept_price_change(
            incoming_buy, current.get("buy"), rejected,
            f"{source_label} / {name} (شراء)",
        ):
            current["buy"] = incoming_buy
            changed = True
        elif is_gold_buy_above_price:
            _record_rejection(
                rejected, f"{source_label} / {name} (شراء)", incoming_buy,
                {"value": price, "source": "sell"},
                "سعر الشراء أعلى من سعر البيع",
            )

    incoming_category = (incoming.get("c") or "").strip()
    if incoming_category and current.get("c") != incoming_category:
        current["c"] = incoming_category
        changed = True
    incoming_unit = (incoming.get("unit") or "").strip()
    if incoming_unit and current.get("unit") != incoming_unit:
        current["unit"] = incoming_unit
        changed = True
    if "city" not in current:
        current["city"] = city
        changed = True
    if "old" not in current:
        current["old"] = None
        changed = True
    if "buy" not in current:
        current["buy"] = None
        changed = True
    return changed


def _find_rate_index(rates: list[dict], city: str) -> int:
    for idx, rate in enumerate(rates):
        if isinstance(rate, dict) and rate.get("city") == city:
            return idx
    return -1


def _merge_rate(rates: list[dict], incoming: dict, source_label: str,
                reference: dict | None = None,
                rejected: list[dict] | None = None) -> bool:
    city = incoming.get("city")
    if city not in CITIES:
        return False
    price = parse_positive_number(incoming.get("p"))
    if price is None:
        return False

    idx = _find_rate_index(rates, city)
    if idx < 0:
        reference = reference or (
            {"value": incoming.get("old"), "source": "old"}
            if _valid_price(incoming.get("old")) else None
        )
        jump = evaluate_price_jump(price, reference.get("value") if reference else None)
        if not jump["ok"]:
            _record_rejection(
                rejected, f"{source_label} / صرف {city}", price, reference,
                "تغيّر شاذ يتجاوز 50%", jump["change_pct"],
            )
            return False
        rates.append({
            "n": f"صرف الدولار - {city}",
            "c": "الصرف",
            "p": price,
            "old": parse_positive_number(incoming.get("old")),
            "buy": parse_positive_number(incoming.get("buy")),
            "unit": "ل.س",
            "city": city,
        })
        return True

    current = rates[idx]
    if not isinstance(current, dict):
        return False
    previous_price = current.get("p") if _valid_price(current.get("p")) else None
    reference = reference or (
        {"value": incoming.get("old"), "source": "old"}
        if _valid_price(incoming.get("old")) else None
    ) or (
        {"value": previous_price, "source": "current"}
        if previous_price is not None else None
    )
    jump = evaluate_price_jump(price, reference.get("value") if reference else None)
    if not jump["ok"]:
        _record_rejection(
            rejected, f"{source_label} / صرف {city}", price, reference,
            "تغيّر شاذ يتجاوز 50%", jump["change_pct"],
        )
        return False

    changed = False
    if current.get("p") != price:
        current["p"] = price
        changed = True
        incoming_old = parse_positive_number(incoming.get("old"))
        if incoming_old is None and previous_price is not None:
            current["old"] = previous_price

    incoming_old = parse_positive_number(incoming.get("old"))
    if incoming_old is not None and current.get("old") != incoming_old:
        if _accept_price_change(
            incoming_old, current.get("old"), rejected,
            f"{source_label} / صرف {city} (السعر السابق)",
        ):
            current["old"] = incoming_old
            changed = True

    incoming_buy = parse_positive_number(incoming.get("buy"))
    if incoming_buy is not None and current.get("buy") != incoming_buy:
        if _accept_price_change(
            incoming_buy, current.get("buy"), rejected,
            f"{source_label} / صرف {city} (شراء)",
        ):
            current["buy"] = incoming_buy
            changed = True

    if current.get("c") != "الصرف":
        current["c"] = "الصرف"
        changed = True
    if current.get("unit") != "ل.س":
        current["unit"] = "ل.س"
        changed = True
    if "n" not in current or not str(current.get("n", "")).strip():
        current["n"] = f"صرف الدولار - {city}"
        changed = True
    if "old" not in current:
        current["old"] = None
        changed = True
    if "buy" not in current:
        current["buy"] = None
        changed = True
    return changed


def _merge_currency(currencies: dict, code: str, incoming: dict,
                    source_label: str, fallback_time: str,
                    reference: dict | None = None,
                    rejected: list[dict] | None = None) -> bool:
    if not code:
        return False
    current = currencies.get(code)
    if not isinstance(current, dict):
        current = {}
    previous_sell = current.get("sell") if _valid_price(current.get("sell")) else None
    previous_buy = current.get("buy") if _valid_price(current.get("buy")) else None

    sell = parse_positive_number(incoming.get("sell"))
    buy = parse_positive_number(incoming.get("buy"))
    old = parse_positive_number(incoming.get("old"))
    updated_at = normalize_iso_syria(incoming.get("updated_at")) or fallback_time

    changed = False
    new_entry = deepcopy(current)
    sell_changed = False
    if sell is not None:
        sell_reference = reference or (
            {"value": old, "source": "old"} if _valid_price(old) else None
        ) or (
            {"value": previous_sell, "source": "current"}
            if previous_sell is not None else None
        )
        jump = evaluate_price_jump(
            sell, sell_reference.get("value") if sell_reference else None
        )
        if not jump["ok"]:
            _record_rejection(
                rejected, f"{source_label} / {code} (مبيع)", sell,
                sell_reference, "تغيّر شاذ يتجاوز 50%", jump["change_pct"],
            )
        else:
            if new_entry.get("sell") != sell:
                new_entry["sell"] = sell
                sell_changed = True
                changed = True
            if old is not None:
                if new_entry.get("old") != old and _accept_price_change(
                    old, new_entry.get("old"), rejected,
                    f"{source_label} / {code} (السعر السابق)",
                ):
                    new_entry["old"] = old
                    changed = True
            elif sell_changed and previous_sell is not None:
                # لا يوجد old وارد من المصدر: استخدم المبيع السابق مرجعاً
                # حتى تعمل شارة التغيّر اليومي للعملة.
                new_entry["old"] = previous_sell
                changed = True
            if "old" not in new_entry:
                new_entry["old"] = previous_sell if previous_sell is not None else old
                changed = True
    if buy is not None:
        buy_accepted = _accept_price_change(
            buy, previous_buy, rejected, f"{source_label} / {code} (شراء)"
        )
        if buy_accepted and new_entry.get("buy") != buy:
            new_entry["buy"] = buy
            changed = True
    if "old" not in new_entry:
        new_entry["old"] = old
        changed = True
    if new_entry.get("updated_at") != updated_at:
        new_entry["updated_at"] = updated_at
        changed = True
    if code not in currencies:
        changed = True
    currencies[code] = new_entry
    return changed


def _sync_usd_from_rate(prices: dict, fallback_time: str,
                        rejected: list[dict] | None = None) -> bool:
    rate = next(
        (r for r in prices["rates"]
         if isinstance(r, dict) and r.get("city") == "دمشق" and _valid_price(r.get("p"))),
        None,
    )
    if rate is None:
        return False
    currencies = prices["currencies"]
    current = currencies.get("USD")
    if not isinstance(current, dict):
        current = {}
    changed = False
    if current.get("sell") != rate["p"]:
        current["sell"] = rate["p"]
        changed = True
    if rate.get("buy") is not None and current.get("buy") != rate.get("buy"):
        if _accept_price_change(
            rate["buy"], current.get("buy"), rejected, "USD (شراء من صرف دمشق)"
        ):
            current["buy"] = rate["buy"]
            changed = True
    if rate.get("old") is not None and current.get("old") != rate.get("old"):
        if _accept_price_change(
            rate["old"], current.get("old"), rejected, "USD (السعر السابق من صرف دمشق)"
        ):
            current["old"] = rate["old"]
            changed = True
    if "old" not in current:
        current["old"] = current.get("sell")
        changed = True
    if not current.get("updated_at"):
        current["updated_at"] = fallback_time
        changed = True
    if "USD" not in currencies:
        changed = True
    currencies["USD"] = current
    return changed


def _merge_gold(gold: dict, incoming: dict,
                references: dict[str, dict] | None = None,
                rejected: list[dict] | None = None) -> bool:
    changed = False
    for code in ("21", "18"):
        data = incoming.get(code)
        if not isinstance(data, dict):
            continue
        sell = parse_positive_number(data.get("sell"))
        if sell is None:
            continue
        current = gold.get(code)
        if not isinstance(current, dict):
            current = {}
        previous_price = current.get("p") if _valid_price(current.get("p")) else None
        reference = (references or {}).get(code) or (
            {"value": data.get("old"), "source": "old"}
            if _valid_price(data.get("old")) else None
        ) or (
            {"value": previous_price, "source": "current"}
            if previous_price is not None else None
        )
        jump = evaluate_price_jump(sell, reference.get("value") if reference else None)
        if not jump["ok"]:
            _record_rejection(
                rejected, f"sp-today.com / الذهب عيار {code}", sell, reference,
                "تغيّر شاذ يتجاوز 50%", jump["change_pct"],
            )
            continue
        new_entry = deepcopy(current)
        old_value = parse_positive_number(data.get("old"))
        if new_entry.get("p") != sell:
            new_entry["p"] = sell
            changed = True
            if old_value is None and previous_price is not None:
                new_entry["old"] = previous_price
        if old_value is not None and new_entry.get("old") != old_value:
            if _accept_price_change(
                old_value, new_entry.get("old"), rejected,
                f"sp-today.com / الذهب عيار {code} (السعر السابق)",
            ):
                new_entry["old"] = old_value
                changed = True
        if "old" not in new_entry:
            new_entry["old"] = old_value
            changed = True
        gold[code] = new_entry
    return changed


def _ensure_gold_items(items: list[dict], gold: dict,
                       site_gold: dict | None = None) -> bool:
    changed = False
    site_gold = site_gold if isinstance(site_gold, dict) else {}
    for code, item_name in GOLD_ITEM_NAMES.items():
        gold_entry = gold.get(code)
        if not isinstance(gold_entry, dict) or not _valid_price(gold_entry.get("p")):
            continue
        price = gold_entry["p"]
        old_value = gold_entry.get("old") if _valid_price(gold_entry.get("old")) else None
        source_buy = parse_positive_number(
            (site_gold.get(code) or {}).get("buy")
            if isinstance(site_gold.get(code), dict) else None
        )
        if source_buy is not None and source_buy > price:
            source_buy = None
        idx = _find_item_index(items, item_name, None)
        if idx < 0:
            items.append({
                "n": item_name,
                "c": "الذهب",
                "p": price,
                "old": old_value,
                "buy": source_buy,
                "unit": "غرام",
                "city": None,
            })
            changed = True
            continue
        item = items[idx]
        if not isinstance(item, dict):
            continue
        if item.get("p") != price:
            item["p"] = price
            changed = True
        if old_value is not None and item.get("old") != old_value:
            item["old"] = old_value
            changed = True
        if source_buy is not None and item.get("buy") != source_buy:
            item["buy"] = source_buy
            changed = True
        if item.get("c") != "الذهب":
            item["c"] = "الذهب"
            changed = True
        if item.get("unit") != "غرام":
            item["unit"] = "غرام"
            changed = True
        if "buy" not in item:
            item["buy"] = None
            changed = True
        if "city" not in item:
            item["city"] = None
            changed = True
    return changed


def _sort_rates(rates: list[dict]) -> list[dict]:
    city_order = {city: idx for idx, city in enumerate(CITIES)}
    indexed = list(enumerate(rate for rate in rates if isinstance(rate, dict)))
    indexed.sort(key=lambda pair: (city_order.get(pair[1].get("city"), len(CITIES)), pair[0]))
    return [rate for _idx, rate in indexed]


def _data_snapshot(data: dict) -> dict:
    keys = ("items", "rates", "gold", "currencies")
    return {key: deepcopy(data.get(key)) for key in keys}


def merge_prices(existing: dict | None, sheet_result: SourceResult,
                 prices_sy_result: SourceResult, sp_result: SourceResult,
                 attempt_iso: str, now_iso: str,
                 existing_history: dict | None = None,
                 exclude_date: str | None = None,
                 rejected: list[dict] | None = None,
                 syria_ex_result: SourceResult | None = None) -> tuple[dict, dict]:
    """يدمج نتائج المصادر في بيانات صالحة مع الحفاظ على القديم عند الفشل.

    يعيد (البيانات الجديدة، ملخص التغيرات).
    """
    if syria_ex_result is None:
        syria_ex_result = SourceResult()
    new = deepcopy(existing) if isinstance(existing, dict) else _skeleton_prices()
    existing_cities = new.get("cities")
    if not isinstance(existing_cities, list):
        existing_cities = []
    merged_cities = [
        city for city in existing_cities if isinstance(city, str) and city.strip()
    ]
    for city in CITIES:
        if city not in merged_cities:
            merged_cities.append(city)
    new["cities"] = merged_cities
    for key in ("items", "rates"):
        if not isinstance(new.get(key), list):
            new[key] = []
    for key in ("gold", "currencies", "sources"):
        if not isinstance(new.get(key), dict):
            new[key] = {}

    previous = _data_snapshot(new)
    migrated = _migrate_prices_sy_scale(new["items"])
    if migrated:
        logging.info(
            "ترحيل %d عنصراً من عناصر prices.sy المخزّنة إلى مقياس SYP_OLD (×%d)",
            migrated, SYP_OLD_PER_SYP_NEW,
        )

    # 1) Google Sheets: سلع عامة وأسعار صرف (أولوية أدنى)
    # لا نترك الجدول القديم يستبدل قيم sp-today عند فشلها: مفاتيح الذهب 21/18
    # وصرف دمشق تبقى كما في الملف السابق إن وُجدت، وتُحدَّث فقط من sp-today.
    if sheet_result.status in ("ok", "partial"):
        gold_item_names = set(GOLD_ITEM_NAMES.values())
        for item in sheet_result.items:
            if (
                item.get("c") == "الذهب"
                and item.get("n") in gold_item_names
                and _find_item_index(new["items"], item["n"], None) >= 0
            ):
                continue
            _merge_item(new["items"], item, "google-sheets", rejected=rejected)
        for rate in sheet_result.rates:
            # جدول Google مصدر احتياطي لأسعار الصرف: يملأ المدينة الناقصة فقط
            # ولا يستبدل قيماً موجودة (خاصة عند فشل sp-today لاحقاً).
            if _find_rate_index(new["rates"], rate.get("city")) >= 0:
                continue
            city = rate.get("city")
            history_reference = get_latest_history_reference(
                existing_history, "rates", city, exclude_date
            ) if isinstance(city, str) else None
            _merge_rate(
                new["rates"], rate, "google-sheets",
                reference=history_reference, rejected=rejected,
            )

    # 2) prices.sy: سلع حسب المحافظة
    if prices_sy_result.status in ("ok", "partial"):
        for item in prices_sy_result.items:
            _merge_item(new["items"], item, "prices.sy", rejected=rejected)

    # 3) sp-today: العملات والذهب ثم صرف الدولار الوطني (أعلى أولوية)
    for code, currency in sp_result.currencies.items():
        history_reference = get_latest_history_reference(
            existing_history, "currencies", code, exclude_date
        )
        _merge_currency(
            new["currencies"], code, currency, "sp-today.com", now_iso,
            reference=history_reference, rejected=rejected,
        )
    gold_references = {
        code: reference
        for code in ("21", "18")
        if (reference := get_latest_history_reference(
            existing_history, "gold", code, exclude_date
        )) is not None
    }
    _merge_gold(new["gold"], sp_result.gold, gold_references, rejected)
    national_usd_rate = None
    for rate in sp_result.rates:
        city = rate.get("city")
        history_reference = get_latest_history_reference(
            existing_history, "rates", city, exclude_date
        ) if isinstance(city, str) else None
        _merge_rate(
            new["rates"], rate, "sp-today.com",
            reference=history_reference, rejected=rejected,
        )
        if rate.get("city") == "دمشق":
            national_usd_rate = rate

    # سعر صرف الدولار الوطني من sp-today يُطبَّق على كل المحافظات الست
    # (لا يوجد حالياً مصدر آخر يعطي سعراً محدّداً بالمدينة بشكل موثوق).
    if national_usd_rate is not None:
        national_sell = parse_positive_number(national_usd_rate.get("p"))
        damascus_idx = _find_rate_index(new["rates"], "دمشق")
        damascus_accepted = (
            damascus_idx >= 0
            and national_sell is not None
            and new["rates"][damascus_idx].get("p") == national_sell
        )
        if damascus_accepted:
            for city in CITIES:
                _merge_rate(new["rates"], {
                    "n": f"صرف الدولار - {city}",
                    "c": "الصرف",
                    "p": national_sell,
                    "old": national_usd_rate.get("old"),
                    "buy": national_usd_rate.get("buy"),
                    "unit": "ل.س",
                    "city": city,
                }, "sp-today.com (وطني)",
                    reference=get_latest_history_reference(
                        existing_history, "rates", city, exclude_date
                    ),
                    rejected=rejected,
                )
        else:
            logging.warning(
                "sp-today.com: رفض سعر صرف الدولار الوطني لعدم معقوليته؛ "
                "لم يُطبَّق على بقية المحافظات"
            )

    # 4) syria-ex.com: عملات إضافية (SAR/AED) واحتياطي للعملات والذهب
    #    لا يستبدل قيم sp-today عند نجاحها؛ يملأ فقط ما غاب عنها.
    for code, currency in syria_ex_result.currencies.items():
        sp_currency = sp_result.currencies.get(code)
        sp_currency_ok = (
            isinstance(sp_currency, dict) and _valid_price(sp_currency.get("sell"))
        )
        if sp_currency_ok:
            continue
        history_reference = get_latest_history_reference(
            existing_history, "currencies", code, exclude_date
        )
        _merge_currency(
            new["currencies"], code, currency, "syria-ex.com", now_iso,
            reference=history_reference, rejected=rejected,
        )
    sp_gold_codes = {
        code for code, entry in sp_result.gold.items()
        if isinstance(entry, dict) and _valid_price(entry.get("sell"))
    }
    syria_ex_gold = {
        code: entry for code, entry in syria_ex_result.gold.items()
        if code not in sp_gold_codes
    }
    if syria_ex_gold:
        _merge_gold(new["gold"], syria_ex_gold, gold_references, rejected)
    sheet_item_keys = (
        {(item.get("n"), item.get("city")) for item in sheet_result.items
         if isinstance(item, dict)}
        if sheet_result.status in ("ok", "partial") else set()
    )
    for item in syria_ex_result.items:
        if (item.get("n"), item.get("city")) in sheet_item_keys:
            continue
        _merge_item(new["items"], item, "syria-ex.com", rejected=rejected)

    for item in sp_result.items:
        _merge_item(new["items"], item, "sp-today.com", rejected=rejected)

    _ensure_fallback_items(new["items"])
    _sync_usd_from_rate(new, now_iso, rejected)
    _ensure_gold_items(new["items"], new["gold"], sp_result.gold)

    # ضمان حقول اختيارية وترتيب أسعار الصرف حسب المدن
    for item in new["items"]:
        if not isinstance(item, dict):
            continue
        item.setdefault("old", None)
        item.setdefault("buy", None)
        item.setdefault("city", None)
        item.setdefault("unit", "")
    for rate in new["rates"]:
        if not isinstance(rate, dict):
            continue
        rate.setdefault("old", None)
        rate.setdefault("buy", None)
        rate.setdefault("unit", "ل.س")
    new["rates"] = _sort_rates(new["rates"])
    _ensure_identifiers(new["items"], new["rates"])
    if not isinstance(new["gold"], dict):
        new["gold"] = {}
    if not isinstance(new["currencies"], dict):
        new["currencies"] = {}

    new["sources"] = {
        "sp-today.com": sp_result.status,
        "prices.sy": prices_sy_result.status,
        "google-sheets": sheet_result.status,
        "syria-ex.com": syria_ex_result.status,
    }
    _update_sources_meta(new, {
        "sp-today.com": sp_result,
        "prices.sy": prices_sy_result,
        "google-sheets": sheet_result,
        "syria-ex.com": syria_ex_result,
    }, attempt_iso)
    new["last_attempt_at"] = attempt_iso
    if any(status in ("ok", "partial") for status in new["sources"].values()):
        new["source"] = SOURCE_DESCRIPTION
    elif not new.get("source"):
        new["source"] = SOURCE_DESCRIPTION
    if new.get("base_currency") != BASE_CURRENCY:
        logging.info(
            "ضبط base_currency من %r إلى %s (مقياس الليرة القديمة)",
            new.get("base_currency"), BASE_CURRENCY,
        )
        new["base_currency"] = BASE_CURRENCY

    data_changed = existing is None or _data_snapshot(new) != previous
    if existing is None or data_changed or not _is_syria_iso(new.get("updated_at")):
        new["updated_at"] = now_iso
    else:
        new["updated_at"] = existing.get("updated_at", now_iso)

    changes = _summarize_changes(previous if existing is not None else None, new)
    return new, changes


def _summarize_changes(previous: dict | None, new: dict) -> dict:
    summary = {
        "items_added": 0, "items_updated": 0,
        "rates_added": 0, "rates_updated": 0,
        "gold_updated": 0, "currencies_updated": 0,
    }
    if not previous:
        summary["items_added"] = len(new.get("items", []))
        summary["rates_added"] = len(new.get("rates", []))
        summary["gold_updated"] = len(new.get("gold", {}))
        summary["currencies_updated"] = len(new.get("currencies", {}))
        return summary

    prev_items = {
        (it.get("n"), it.get("city")): it
        for it in previous.get("items", []) if isinstance(it, dict)
    }
    for item in new.get("items", []):
        if not isinstance(item, dict):
            continue
        key = (item.get("n"), item.get("city"))
        if key not in prev_items:
            summary["items_added"] += 1
        elif prev_items[key] != item:
            summary["items_updated"] += 1

    prev_rates = {
        r.get("city"): r for r in previous.get("rates", []) if isinstance(r, dict)
    }
    for rate in new.get("rates", []):
        if not isinstance(rate, dict):
            continue
        city = rate.get("city")
        if city not in prev_rates:
            summary["rates_added"] += 1
        elif prev_rates[city] != rate:
            summary["rates_updated"] += 1

    prev_gold = previous.get("gold", {}) if isinstance(previous.get("gold"), dict) else {}
    for code, entry in new.get("gold", {}).items():
        if prev_gold.get(code) != entry:
            summary["gold_updated"] += 1

    prev_currencies = previous.get("currencies", {}) if isinstance(previous.get("currencies"), dict) else {}
    for code, entry in new.get("currencies", {}).items():
        if prev_currencies.get(code) != entry:
            summary["currencies_updated"] += 1
    return summary


# ---------------------------------------------------------------------------
# تاريخ الأسعار (price-history.json)
# ---------------------------------------------------------------------------

def _valid_date_str(value: object) -> bool:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return False
    return True


def build_history(existing_history: dict | None, prices: dict,
                  today: str, now_iso: str) -> dict:
    history = deepcopy(existing_history) if isinstance(existing_history, dict) else {}
    if not isinstance(history.get("snapshots"), list):
        history["snapshots"] = []
    previous_snapshots = deepcopy(history["snapshots"])

    snapshots = [
        snap for snap in history["snapshots"]
        if isinstance(snap, dict) and _valid_date_str(snap.get("date"))
    ]
    existing_today = None
    for snap in snapshots:
        if snap.get("date") == today:
            existing_today = snap  # آخر لقطة لنفس اليوم إن تكررت
    snapshot = deepcopy(existing_today) if existing_today else {"date": today}
    snapshot["date"] = today

    rates_map = snapshot.get("rates") if isinstance(snapshot.get("rates"), dict) else {}
    for rate in prices.get("rates", []):
        if not isinstance(rate, dict) or not _valid_price(rate.get("p")):
            continue
        city = rate.get("city")
        if city not in CITIES:
            continue
        previous_entry = rates_map.get(city)
        entry = deepcopy(previous_entry) if isinstance(previous_entry, dict) else {}
        entry["price"] = rate["p"]
        entry["buy"] = rate.get("buy")
        entry["old"] = rate.get("old")
        rates_map[city] = entry
    snapshot["rates"] = rates_map

    gold_map = snapshot.get("gold") if isinstance(snapshot.get("gold"), dict) else {}
    for code in ("21", "18"):
        entry_data = prices.get("gold", {}).get(code) if isinstance(prices.get("gold"), dict) else None
        if not isinstance(entry_data, dict) or not _valid_price(entry_data.get("p")):
            continue
        previous_entry = gold_map.get(code)
        entry = deepcopy(previous_entry) if isinstance(previous_entry, dict) else {}
        entry["price"] = entry_data["p"]
        if "old" in entry or entry_data.get("old") is not None:
            entry["old"] = entry_data.get("old")
        gold_map[code] = entry
    snapshot["gold"] = gold_map

    currencies_map = (
        snapshot.get("currencies")
        if isinstance(snapshot.get("currencies"), dict) else {}
    )
    source_currencies = (
        prices.get("currencies")
        if isinstance(prices.get("currencies"), dict) else {}
    )
    currency_codes = sorted(
        code for code in (set(currencies_map) | set(source_currencies))
        if isinstance(code, str) and re.fullmatch(r"[A-Z]{3}", code)
    )
    for code in currency_codes:
        previous_entry = currencies_map.get(code)
        entry = deepcopy(previous_entry) if isinstance(previous_entry, dict) else {}
        incoming = source_currencies.get(code)
        if isinstance(incoming, dict):
            for field_name in ("sell", "buy", "old"):
                value = incoming.get(field_name)
                if _valid_price(value):
                    entry[field_name] = value
            source_time = normalize_iso_syria(incoming.get("updated_at"))
            if source_time:
                entry["updated_at"] = source_time
        if not _valid_price(entry.get("sell")):
            continue
        for field_name in ("buy", "old"):
            value = entry.get(field_name)
            if value is not None and not _valid_price(value):
                entry.pop(field_name, None)
        if "updated_at" in entry and not _is_syria_iso(entry.get("updated_at")):
            entry.pop("updated_at", None)
        currencies_map[code] = entry
    snapshot["currencies"] = currencies_map

    existing_clean = deepcopy(existing_today) if existing_today else None
    if existing_clean is not None:
        existing_clean.pop("updated_at", None)
    current_clean = deepcopy(snapshot)
    current_clean.pop("updated_at", None)
    if existing_clean != current_clean or not _is_syria_iso(snapshot.get("updated_at")):
        snapshot["updated_at"] = now_iso

    remaining = [snap for snap in snapshots if snap.get("date") != today]
    remaining.append(snapshot)
    remaining.sort(key=lambda snap: snap.get("date", ""))

    deduped: list[dict] = []
    for snap in remaining:
        if deduped and deduped[-1].get("date") == snap.get("date"):
            deduped[-1] = snap
        else:
            deduped.append(snap)
    deduped = deduped[-HISTORY_MAX_SNAPSHOTS:]
    history["snapshots"] = deduped

    snapshots_changed = deduped != previous_snapshots or existing_history is None
    if snapshots_changed or not _is_syria_iso(history.get("updated_at")):
        history["updated_at"] = now_iso
    return history


# ---------------------------------------------------------------------------
# التحقق من المخطط
# ---------------------------------------------------------------------------

def validate_prices(data: dict) -> list[str]:
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["جذر prices.json ليس كائن JSON"]
    for key in ("updated_at", "source", "base_currency", "cities", "items",
                "rates", "gold", "currencies", "last_attempt_at", "sources",
                "sources_meta"):
        if key not in data:
            errors.append(f"حقل مفقود: {key}")
    if not _is_syria_iso(data.get("updated_at")):
        errors.append("updated_at يجب أن يكون ISO-8601 بتوقيت +03:00")
    if not _is_syria_iso(data.get("last_attempt_at")):
        errors.append("last_attempt_at يجب أن يكون ISO-8601 بتوقيت +03:00")
    if not isinstance(data.get("source"), str) or not data.get("source", "").strip():
        errors.append("source يجب أن يكون نصاً غير فارغ")
    if data.get("base_currency") != BASE_CURRENCY:
        errors.append(f"base_currency يجب أن يكون {BASE_CURRENCY}")
    cities = data.get("cities")
    if not isinstance(cities, list) or not cities or any(not isinstance(c, str) or not c for c in cities):
        errors.append("cities يجب أن تكون قائمة أسماء مدن غير فارغة")
        cities = []
    city_set = set(cities)

    items = data.get("items")
    if not isinstance(items, list) or not items:
        errors.append("items يجب أن تكون قائمة غير فارغة")
        items = []
    seen_items: set[tuple] = set()
    seen_item_ids: set[str] = set()
    seen_item_slugs: set[str] = set()
    for idx, item in enumerate(items):
        prefix = f"items[{idx}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix}: ليس كائناً")
            continue
        for key in ("id", "slug", "n", "c", "p", "old", "buy", "unit", "city"):
            if key not in item:
                errors.append(f"{prefix}: حقل مفقود {key}")
        for key, seen in (("id", seen_item_ids), ("slug", seen_item_slugs)):
            value = item.get(key)
            if not isinstance(value, str) or not value.strip():
                errors.append(f"{prefix}: {key} غير صالح")
            elif value in seen:
                errors.append(f"{prefix}: {key} مكرر ({value})")
            else:
                seen.add(value)
        if not isinstance(item.get("n"), str) or not item.get("n", "").strip():
            errors.append(f"{prefix}: الاسم فارغ")
        if not isinstance(item.get("c"), str):
            errors.append(f"{prefix}: القسم ليس نصاً")
        if not _valid_price(item.get("p")):
            errors.append(f"{prefix}: السعر p غير صالح ({item.get('p')!r})")
        for optional in ("old", "buy"):
            value = item.get(optional)
            if value is not None and not _valid_price(value):
                errors.append(f"{prefix}: الحقل {optional} غير صالح ({value!r})")
        _validate_old_change(f"{prefix} ({item.get('n')})", item.get("p"), item.get("old"), errors)
        if not isinstance(item.get("unit"), str):
            errors.append(f"{prefix}: unit ليس نصاً")
        city = item.get("city")
        if city is not None and city not in city_set:
            errors.append(f"{prefix}: city غير معروفة ({city!r})")
        key = (item.get("n"), city)
        if key in seen_items:
            errors.append(f"{prefix}: عنصر مكرر {key!r}")
        seen_items.add(key)
    for code, item_name in GOLD_ITEM_NAMES.items():
        if (item_name, None) not in seen_items:
            errors.append(f"صف الذهب المطلوب مفقود: {item_name}")

    rates = data.get("rates")
    if not isinstance(rates, list) or not rates:
        errors.append("rates يجب أن تكون قائمة غير فارغة")
        rates = []
    seen_rate_cities: set[str] = set()
    seen_rate_ids: set[str] = set()
    for idx, rate in enumerate(rates):
        prefix = f"rates[{idx}]"
        if not isinstance(rate, dict):
            errors.append(f"{prefix}: ليس كائناً")
            continue
        for key in ("id", "n", "c", "p", "old", "buy", "unit", "city"):
            if key not in rate:
                errors.append(f"{prefix}: حقل مفقود {key}")
        identifier = rate.get("id")
        if not isinstance(identifier, str) or not identifier.strip():
            errors.append(f"{prefix}: id غير صالح")
        elif identifier in seen_rate_ids:
            errors.append(f"{prefix}: id مكرر ({identifier})")
        else:
            seen_rate_ids.add(identifier)
        if not isinstance(rate.get("n"), str) or "صرف الدولار" not in rate.get("n", ""):
            errors.append(f"{prefix}: اسم صف الصرف غير صالح")
        if rate.get("c") != "الصرف":
            errors.append(f"{prefix}: category يجب أن يكون الصرف")
        if not _valid_price(rate.get("p")):
            errors.append(f"{prefix}: p غير صالح ({rate.get('p')!r})")
        for optional in ("old", "buy"):
            value = rate.get(optional)
            if value is not None and not _valid_price(value):
                errors.append(f"{prefix}: الحقل {optional} غير صالح ({value!r})")
        _validate_old_change(f"{prefix} ({rate.get('n')})", rate.get("p"), rate.get("old"), errors)
        city = rate.get("city")
        if city not in city_set:
            errors.append(f"{prefix}: city غير معروفة ({city!r})")
        elif city in seen_rate_cities:
            errors.append(f"{prefix}: تكرار صف المدينة {city}")
        else:
            seen_rate_cities.add(city)
        if not isinstance(rate.get("unit"), str):
            errors.append(f"{prefix}: unit ليس نصاً")
    for city in CITIES:
        if city not in seen_rate_cities:
            errors.append(f"صف صرف مفقود للمدينة: {city}")

    gold = data.get("gold")
    if not isinstance(gold, dict):
        errors.append("gold يجب أن يكون كائناً")
    else:
        for code in ("21", "18"):
            entry = gold.get(code)
            if not isinstance(entry, dict):
                errors.append(f"gold[{code}] مفقود")
                continue
            if not _valid_price(entry.get("p")):
                errors.append(f"gold[{code}].p غير صالح")
            old_value = entry.get("old")
            if old_value is not None and not _valid_price(old_value):
                errors.append(f"gold[{code}].old غير صالح")
            else:
                _validate_old_change(f"gold[{code}]", entry.get("p"), old_value, errors)

    currencies = data.get("currencies")
    if not isinstance(currencies, dict):
        errors.append("currencies يجب أن يكون كائناً")
    else:
        if "USD" not in currencies:
            errors.append("currencies.USD مفقود")
        for code, entry in currencies.items():
            prefix = f"currencies[{code}]"
            if not isinstance(code, str) or not re.fullmatch(r"[A-Z]{3}", code):
                errors.append(f"{prefix}: رمز عملة غير صالح")
            if not isinstance(entry, dict):
                errors.append(f"{prefix}: ليس كائناً")
                continue
            if not _valid_price(entry.get("sell")):
                errors.append(f"{prefix}: sell غير صالح")
            if entry.get("buy") is not None and not _valid_price(entry.get("buy")):
                errors.append(f"{prefix}: buy غير صالح")
            if entry.get("old") is not None and not _valid_price(entry.get("old")):
                errors.append(f"{prefix}: old غير صالح")
            else:
                _validate_old_change(prefix, entry.get("sell"), entry.get("old"), errors)
            if not _is_syria_iso(entry.get("updated_at")):
                errors.append(f"{prefix}: updated_at غير صالح")

    sources = data.get("sources")
    allowed_status = {"ok", "partial", "failed", "skipped"}
    if not isinstance(sources, dict):
        errors.append("sources يجب أن يكون كائناً")
    else:
        for name in SOURCE_NAMES:
            if name not in sources:
                errors.append(f"sources مفقود: {name}")
            elif sources[name] not in allowed_status:
                errors.append(f"sources[{name}] حالة غير معروفة: {sources[name]!r}")
    sources_meta = data.get("sources_meta")
    if not isinstance(sources_meta, dict):
        errors.append("sources_meta يجب أن يكون كائناً")
    else:
        for name in SOURCE_NAMES:
            meta = sources_meta.get(name)
            prefix = f"sources_meta[{name}]"
            if not isinstance(meta, dict):
                errors.append(f"{prefix}: مفقود أو ليس كائناً")
                continue
            if meta.get("status") not in {"ok", "stale", "error"}:
                errors.append(f"{prefix}.status غير صالح")
            last_ok_at = meta.get("last_ok_at")
            if last_ok_at is not None and not _is_syria_iso(last_ok_at):
                errors.append(f"{prefix}.last_ok_at يجب أن يكون ISO-8601 بتوقيت +03:00 أو null")
            last_hash = meta.get("last_hash")
            if last_hash is not None and (
                not isinstance(last_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", last_hash)
            ):
                errors.append(f"{prefix}.last_hash غير صالح")
            stale_runs = meta.get("stale_runs")
            if isinstance(stale_runs, bool) or not isinstance(stale_runs, int) or stale_runs < 0:
                errors.append(f"{prefix}.stale_runs يجب أن يكون عدداً صحيحاً غير سالب")
    return errors


def validate_history(data: dict) -> list[str]:
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["جذر price-history.json ليس كائناً"]
    if not _is_syria_iso(data.get("updated_at")):
        errors.append("updated_at يجب أن يكون ISO-8601 بتوقيت +03:00")
    snapshots = data.get("snapshots")
    if not isinstance(snapshots, list):
        errors.append("snapshots يجب أن تكون قائمة")
        return errors
    if len(snapshots) > HISTORY_MAX_SNAPSHOTS:
        errors.append(f"عدد اللقطات يتجاوز {HISTORY_MAX_SNAPSHOTS}")
    previous_date: str | None = None
    seen_dates: set[str] = set()
    for idx, snap in enumerate(snapshots):
        prefix = f"snapshots[{idx}]"
        if not isinstance(snap, dict):
            errors.append(f"{prefix}: ليس كائناً")
            continue
        date = snap.get("date")
        if not _valid_date_str(date):
            errors.append(f"{prefix}: date غير صالح ({date!r})")
        else:
            if date in seen_dates:
                errors.append(f"{prefix}: تاريخ مكرر {date}")
            seen_dates.add(date)
            if previous_date is not None and date < previous_date:
                errors.append(f"{prefix}: اللقطات غير مرتبة تصاعدياً ({previous_date} > {date})")
            previous_date = date
        # الحقلان updated_at و currencies أُضيفا لاحقاً؛ اللقطات القديمة التي
        # لا تحتويهما تبقى صالحة (توافق خلفي).
        if "updated_at" in snap and not _is_syria_iso(snap.get("updated_at")):
            errors.append(f"{prefix}: updated_at غير صالح (يجب ISO-8601 +03:00)")
        if "currencies" in snap:
            currencies = snap.get("currencies")
            if not isinstance(currencies, dict):
                errors.append(f"{prefix}: currencies يجب أن يكون كائناً")
            else:
                if currencies and "USD" not in currencies:
                    errors.append(f"{prefix}: currencies.USD مفقود")
                for code, entry in currencies.items():
                    cprefix = f"{prefix}.currencies[{code}]"
                    if not isinstance(code, str) or not re.fullmatch(r"[A-Z]{3}", code):
                        errors.append(f"{cprefix}: رمز عملة غير صالح")
                    if not isinstance(entry, dict):
                        errors.append(f"{cprefix}: ليس كائناً")
                        continue
                    if not _valid_price(entry.get("sell")):
                        errors.append(f"{cprefix}: sell غير صالح")
                    for optional in ("buy", "old"):
                        value = entry.get(optional)
                        if value is not None and not _valid_price(value):
                            errors.append(f"{cprefix}: {optional} غير صالح")
                    if "updated_at" in entry and not _is_syria_iso(entry.get("updated_at")):
                        errors.append(f"{cprefix}: updated_at غير صالح")
        rates = snap.get("rates")
        if not isinstance(rates, dict):
            errors.append(f"{prefix}: rates يجب أن يكون كائناً")
        else:
            for city, entry in rates.items():
                if city not in CITIES:
                    errors.append(f"{prefix}: مدينة غير معروفة في rates: {city}")
                if not isinstance(entry, dict):
                    errors.append(f"{prefix}: rates[{city}] ليس كائناً")
                    continue
                if not _valid_price(entry.get("price")):
                    errors.append(f"{prefix}: rates[{city}].price غير صالح")
                for optional in ("buy", "old"):
                    value = entry.get(optional)
                    if value is not None and not _valid_price(value):
                        errors.append(f"{prefix}: rates[{city}].{optional} غير صالح")
        gold = snap.get("gold")
        if not isinstance(gold, dict):
            errors.append(f"{prefix}: gold يجب أن يكون كائناً")
        else:
            for code in ("21", "18"):
                entry = gold.get(code)
                if not isinstance(entry, dict):
                    errors.append(f"{prefix}: gold[{code}] مفقود")
                    continue
                if not _valid_price(entry.get("price")):
                    errors.append(f"{prefix}: gold[{code}].price غير صالح")
                if entry.get("old") is not None and not _valid_price(entry.get("old")):
                    errors.append(f"{prefix}: gold[{code}].old غير صالح")
    return errors


# ---------------------------------------------------------------------------
# التشغيل والفحص
# ---------------------------------------------------------------------------

def _log_summary(prices: dict, changes: dict, history: dict) -> None:
    items = prices.get("items", [])
    city_items = sum(1 for item in items if isinstance(item, dict) and item.get("city"))
    general_items = len(items) - city_items
    logging.info(
        "الملخص: items=%d (عام=%d، مدن=%d) | rates=%d | gold=%s | currencies=%s",
        len(items), general_items, city_items, len(prices.get("rates", [])),
        ",".join(sorted(prices.get("gold", {}).keys())),
        ",".join(sorted(prices.get("currencies", {}).keys())),
    )
    logging.info(
        "التغييرات: عناصر +%d/~%d | صرف +%d/~%d | ذهب ~%d | عملات ~%d | لقطات التاريخ=%d",
        changes["items_added"], changes["items_updated"],
        changes["rates_added"], changes["rates_updated"],
        changes["gold_updated"], changes["currencies_updated"],
        len(history.get("snapshots", [])),
    )
    logging.info("حالة المصادر: %s", prices.get("sources"))


def _log_rejection_summary(rejected: list[dict]) -> None:
    logging.info("PRICE_REJECTED_COUNT: %d", len(rejected))
    for rejection in rejected:
        reference = rejection.get("reference")
        reference_date = rejection.get("reference_date")
        details = (
            f"{rejection['label']}: {rejection['reason']}; "
            f"value={rejection['value']}; "
            f"reference={reference if reference is not None else 'none'}"
        )
        if reference_date:
            details += f" ({reference_date})"
        change_pct = rejection.get("change_pct")
        if change_pct is not None:
            details += f"; change={change_pct:.2f}%"
        logging.info("ملخص الرفض: %s", details)


def run_check() -> int:
    exit_code = 0
    try:
        prices = load_json_file(PRICES_PATH)
        history = load_json_file(HISTORY_PATH)
    except DataFileError as exc:
        logging.error("%s", exc)
        return 1
    if prices is None:
        logging.error("ملف prices.json غير موجود أو فارغ")
        exit_code = 1
    else:
        errors = validate_prices(prices)
        if errors:
            exit_code = 1
            for err in errors:
                logging.error("prices.json: %s", err)
        else:
            logging.info(
                "prices.json صالح: items=%d rates=%d gold=%s currencies=%s updated_at=%s",
                len(prices["items"]), len(prices["rates"]),
                sorted(prices["gold"]), sorted(prices["currencies"]),
                prices["updated_at"],
            )
    if history is None:
        logging.error("ملف price-history.json غير موجود أو فارغ")
        exit_code = 1
    else:
        errors = validate_history(history)
        if errors:
            exit_code = 1
            for err in errors:
                logging.error("price-history.json: %s", err)
        else:
            snaps = history["snapshots"]
            logging.info(
                "price-history.json صالح: snapshots=%d (%s .. %s) updated_at=%s",
                len(snaps), snaps[0]["date"] if snaps else "-",
                snaps[-1]["date"] if snaps else "-", history["updated_at"],
            )
    return exit_code


def run_update(*, dry_run: bool = False, timeout: float = 20.0,
               retries: int = 3) -> int:
    try:
        existing_prices = load_json_file(PRICES_PATH)
        existing_history = load_json_file(HISTORY_PATH)
    except DataFileError as exc:
        logging.error("توقف دون كتابة: %s", exc)
        return 1

    now = now_syria()
    attempt_iso = iso_syria(now)
    today = now.date().isoformat()

    logging.info("بدء الجلب (timeout=%.0fs, retries=%d, dry_run=%s)",
                 timeout, retries, dry_run)
    limiter = RateLimiter()

    logging.info("المصدر 1/4: Google Sheets")
    sheet_result = _safe_fetch("google-sheets", fetch_google_sheets,
                               timeout=timeout, retries=retries, limiter=limiter)
    logging.info("المصدر 2/4: prices.sy")
    prices_sy_result = _safe_fetch("prices.sy", fetch_prices_sy,
                                   timeout=timeout, retries=retries, limiter=limiter)
    logging.info("المصدر 3/4: sp-today.com")
    sp_result = _safe_fetch("sp-today.com", fetch_sp_today,
                            timeout=timeout, retries=retries, limiter=limiter)
    logging.info("المصدر 4/4: syria-ex.com")
    syria_ex_result = _safe_fetch("syria-ex.com", fetch_syria_ex,
                                  timeout=timeout, retries=retries, limiter=limiter)

    rejected: list[dict] = []
    merged_prices, changes = merge_prices(
        existing_prices, sheet_result, prices_sy_result, sp_result,
        attempt_iso=attempt_iso, now_iso=attempt_iso,
        existing_history=existing_history, exclude_date=today, rejected=rejected,
        syria_ex_result=syria_ex_result,
    )
    _log_rejection_summary(rejected)
    price_errors = validate_prices(merged_prices)
    if price_errors:
        for err in price_errors:
            logging.error("prices.json: %s", err)
        logging.error("فشل التحقق من البيانات المدموجة؛ لم تتم الكتابة")
        return 1

    merged_history = build_history(existing_history, merged_prices, today, attempt_iso)
    history_errors = validate_history(merged_history)
    if history_errors:
        for err in history_errors:
            logging.error("price-history.json: %s", err)
        logging.error("فشل التحقق من سجل الأسعار؛ لم تتم الكتابة")
        return 1

    _log_summary(merged_prices, changes, merged_history)

    if dry_run:
        logging.info("وضع dry-run: لم تُكتب أي ملفات")
        return 0

    if merged_prices != existing_prices:
        write_json_atomic(PRICES_PATH, merged_prices)
        logging.info("تم تحديث %s", PRICES_PATH)
    else:
        logging.info("لا تغييرات في prices.json")
    if merged_history != existing_history:
        write_json_atomic(HISTORY_PATH, merged_history)
        logging.info("تم تحديث %s", HISTORY_PATH)
    else:
        logging.info("لا تغييرات في price-history.json")
    return 0


def _safe_fetch(name: str, func, *, timeout: float, retries: int,
                limiter: RateLimiter) -> SourceResult:
    try:
        return func(timeout=timeout, retries=retries, limiter=limiter)
    except Exception as exc:  # noqa: BLE001 - تسجيل أي خطأ غير متوقع دون كتمه
        logging.exception("خطأ غير متوقع في المصدر %s: %s", name, exc)
        result = SourceResult()
        result.errors.append(f"خطأ غير متوقع: {exc}")
        return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="جلب أسعار الصرف والذهب والسلع وتحديث data/prices.json و data/price-history.json",
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="جلب ودمج وفحص دون كتابة أي ملف")
    parser.add_argument("--check", action="store_true",
                        help="فحص صحة الملفات الحالية فقط دون شبكة أو كتابة")
    parser.add_argument("--timeout", type=float, default=20.0,
                        help="مهلة كل طلب بالثواني (افتراضي 20)")
    parser.add_argument("--retries", type=int, default=3,
                        help="عدد محاولات كل طلب (افتراضي 3)")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    if args.check:
        return run_check()

    if args.timeout <= 0 or args.retries < 1:
        logging.error("قيم --timeout/--retries غير صالحة")
        return 2

    if args.dry_run:
        return run_update(dry_run=True, timeout=args.timeout, retries=args.retries)

    try:
        with RunLock():
            return run_update(dry_run=False, timeout=args.timeout,
                              retries=args.retries)
    except RuntimeError as exc:
        logging.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
