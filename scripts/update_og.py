#!/usr/bin/env python3
"""تحديث وسوم المشاركة (description/og:description/twitter:description) من prices.json.

يعمل وقت النشر (GitHub Actions) قبل رفع موقع GitHub Pages، فلا يحتاج المتصفح
إلى JavaScript ليرى زوار تيليغرام/فيسبوك أحدث الأسعار في معاينة الرابط.
"""

from __future__ import annotations

import argparse
import html
import json
import re
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
INDEX_PATH = PROJECT_ROOT / "index.html"
PRICES_PATH = PROJECT_ROOT / "data" / "prices.json"
SYP_OLD_PER_SYP_NEW = 100
DEFAULT_DESCRIPTION = (
    "متابعة أسعار الصرف والذهب والسلع الأساسية في سوريا، مع وقت آخر تحديث وسجل الأسعار."
)


def _positive(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number <= 0 or number != number:
        return None
    return number


def _format_number(value: float, decimals: int = 2) -> str:
    rounded = round(value, decimals)
    if abs(rounded - round(rounded)) < 1e-9:
        return f"{int(round(rounded)):,}"
    return f"{rounded:,.{decimals}f}".rstrip("0").rstrip(".")


def _to_new_lira(value: float, base_currency: str) -> float:
    if base_currency == "SYP_OLD":
        return value / SYP_OLD_PER_SYP_NEW
    return value


def _format_updated(value: object) -> str:
    if not isinstance(value, str) or not value:
        return ""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return value


def _usd_rate(prices: dict) -> tuple[float | None, float | None]:
    rates = prices.get("rates")
    if isinstance(rates, list):
        damascus = next(
            (r for r in rates if isinstance(r, dict) and r.get("city") == "دمشق"),
            None,
        )
        if damascus is None:
            damascus = next(
                (r for r in rates if isinstance(r, dict) and _positive(r.get("p"))),
                None,
            )
        if damascus:
            sell = _positive(damascus.get("p"))
            buy = _positive(damascus.get("buy"))
            if sell is not None:
                return sell, buy
    currencies = prices.get("currencies")
    if isinstance(currencies, dict):
        usd = currencies.get("USD")
        if isinstance(usd, dict):
            return _positive(usd.get("sell")), _positive(usd.get("buy"))
    return None, None


def build_description(prices: dict) -> str:
    base_currency = str(prices.get("base_currency") or "SYP_OLD")
    unit = "ل.س جديدة"
    parts: list[str] = []

    sell, buy = _usd_rate(prices)
    if sell is not None:
        sell_display = _to_new_lira(sell, base_currency)
        text = f"الدولار: {_format_number(sell_display)} {unit}"
        if buy is not None:
            text += f" (شراء {_format_number(_to_new_lira(buy, base_currency))})"
        parts.append(text)

    gold = prices.get("gold")
    if isinstance(gold, dict):
        g21 = gold.get("21")
        if isinstance(g21, dict):
            price = _positive(g21.get("p"))
            if price is not None:
                parts.append(
                    f"ذهب 21: {_format_number(_to_new_lira(price, base_currency))} {unit}"
                )

    currencies = prices.get("currencies")
    if isinstance(currencies, dict):
        eur = currencies.get("EUR")
        if isinstance(eur, dict):
            price = _positive(eur.get("sell"))
            if price is not None:
                parts.append(
                    f"اليورو: {_format_number(_to_new_lira(price, base_currency))} {unit}"
                )

    if not parts:
        return DEFAULT_DESCRIPTION

    updated = _format_updated(prices.get("updated_at"))
    description = " • ".join(parts)
    if updated:
        description += f" — آخر تحديث: {updated}"
    description += ". الأسعار استرشادية — ليرتنا"
    return description


def _replace_meta_content(source: str, attr: str, value: str, content: str) -> str:
    escaped = html.escape(content, quote=True)
    tag_pattern = re.compile(
        r"<meta\s+[^>]*\b" + re.escape(attr) + r'="' + re.escape(value) + r'"[^>]*>',
        re.IGNORECASE,
    )

    def replacer(match: re.Match[str]) -> str:
        tag = match.group(0)
        if re.search(r'\bcontent="[^"]*"', tag, flags=re.IGNORECASE):
            return re.sub(
                r'\bcontent="[^"]*"',
                lambda _m: f'content="{escaped}"',
                tag,
                count=1,
                flags=re.IGNORECASE,
            )
        return tag[:-1].rstrip() + f' content="{escaped}">'

    updated_source, count = tag_pattern.subn(replacer, source, count=1)
    if count == 0:
        raise ValueError(f"لم يتم العثور على وسم meta بالخصائص {attr}={value}")
    return updated_source


def update_html(source: str, description: str) -> str:
    updated = _replace_meta_content(source, "name", "description", description)
    updated = _replace_meta_content(updated, "property", "og:description", description)
    updated = _replace_meta_content(updated, "name", "twitter:description", description)
    return updated


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="تحديث وسوم Open Graph من prices.json")
    parser.add_argument("--index", type=Path, default=INDEX_PATH, help="مسار index.html")
    parser.add_argument("--prices", type=Path, default=PRICES_PATH, help="مسار prices.json")
    args = parser.parse_args(argv)

    try:
        prices = json.loads(args.prices.read_text(encoding="utf-8"))
        if not isinstance(prices, dict):
            raise ValueError("جذر prices.json ليس كائناً")
        source = args.index.read_text(encoding="utf-8")
        description = build_description(prices)
        updated = update_html(source, description)
        args.index.write_text(updated, encoding="utf-8")
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"تعذر تحديث وسوم المشاركة: {exc}")
        return 1
    print(f"تم تحديث وسوم المشاركة: {description}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
