# ليرتنا (Liratna)

مؤشّر أسعار السلع والذهب والعملات في سوريا — تطبيق ويب/PWA عربي (RTL) بواجهة ليلية/نهارية،
يعرض أسعار صرف الدولار، الذهب، والمواد الأساسية حسب المحافظة، مع حاسبات فورية ورسوم بيانية
لتغيّر الأسعار، ويعمل دون إنترنت عبر Service Worker.

## الهيكل

| الملف | الوصف |
| --- | --- |
| `index.html` | التطبيق كاملاً (HTML + CSS + JS خام في صفحة واحدة) |
| `sw.js` | Service Worker للعمل دون اتصال (`liratna-shell-v14`) |
| `manifest.json` | بيانات تثبيت التطبيق (PWA) |
| `icon.svg` / `icon-192.png` / `icon-512.png` | أيقونات التطبيق (عملة ذهبية بشعار اللام) |
| `data/prices.json` | أحدث الأسعار (السلع، الصرف، الذهب، العملات) |
| `data/price-history.json` | أرشيف اللقطات اليومية لرسوم التغيّر |
| `scripts/fetch_prices.py` | سكربت جلب الأسعار وتحديث ملفات `data/` مع حماية Fallback |
| `.github/workflows/update-prices.yml` | تشغيل تلقائي مرتين يومياً (10:00 و18:00 بتوقيت دمشق) |

## مخطط البيانات

### `data/prices.json`

```json
{
  "updated_at": "ISO-8601 +03:00",
  "last_attempt_at": "ISO-8601 +03:00",
  "source": "sp-today.com، prices.sy، Google Sheets (gviz CSV)",
  "base_currency": "SYP_OLD",
  "cities": ["دمشق", "حلب", "حمص", "اللاذقية", "طرطوس", "حماة"],
  "items": [
    { "n": "الاسم", "c": "القسم", "p": 6500, "old": null, "buy": null, "unit": "k.g", "city": null }
  ],
  "rates": [
    { "n": "صرف الدولار - دمشق", "c": "الصرف", "p": 14200, "old": 14100, "buy": 14100, "unit": "ل.س", "city": "دمشق" }
  ],
  "gold": { "21": { "p": 1480000, "old": 1440000 }, "18": { "p": 1270000, "old": 1230000 } },
  "currencies": {
    "USD": { "sell": 14200, "buy": 14100, "old": 14100, "updated_at": "ISO-8601" }
  },
  "sources": { "sp-today.com": "ok", "prices.sy": "ok", "google-sheets": "ok" }
}
```

- القيم النقدية المخزّنة (`p`, `old`, `buy`, `rates`, `gold`, `currencies`) بمقياس **الليرة السورية القديمة** `SYP_OLD` (100 ل.س قديمة = 1 ل.س جديدة)، والواجهة تميّز الوحدتين صراحةً وتحوّل مركزياً بينهما.
- `p` = سعر البيع/السعر الحالي، `old` = السعر السابق، `buy` = سعر الشراء.
- `city: null` في `items` تعني سلعة عامة تظهر لكل المحافظات، وإلا فهي خاصة بتلك المحافظة.
- القيم غير المتوفرة تُعرض `—` ولا تُكتب أصفار.

### `data/price-history.json`

```json
{
  "updated_at": "ISO-8601",
  "snapshots": [
    {
      "date": "YYYY-MM-DD",
      "rates": { "دمشق": { "price": 0, "buy": 0, "old": 0 } },
      "gold": { "21": { "price": 0 }, "18": { "price": 0 } }
    }
  ]
}
```

## سكربت الجلب

Python 3.8+ بمكتبات قياسية فقط (لا حاجة إلى `pip install`).

```sh
python3 scripts/fetch_prices.py            # جلب وتحديث data/
python3 scripts/fetch_prices.py --dry-run  # جلب وفحص دون كتابة
python3 scripts/fetch_prices.py --check    # فحص صحة الملفات فقط
```

المصادر: `sp-today.com` (الدولار والذهب والعملات)، `prices.sy` (السلع حسب المحافظة)،
وجدول Google Sheets كاحتياطي. السكربت يتحقق من القيم، يرفض الصفر والسالبة والقيم الشاذة،
ويحتفظ بآخر القيم الصالحة إذا فشل أي مصدر أو رجع فارغاً، ويكتب الملفات ذرّياً مع قفل تشغيل.
وقت التحديث بتوقيت دمشق (+03:00).

## التشغيل محلياً

```sh
python3 -m http.server 8080
# ثم افتح http://localhost:8080
```

## الأتمتة

`.github/workflows/update-prices.yml` يعمل عبر cron `7 7 * * *` و`11 15 * * *` (07:07 و15:11 UTC =
10:07 و18:11 بتوقيت دمشق UTC+3؛ دقائق غير مستديرة لتفادي تأخير الجدولة) + تشغيل يدوي `workflow_dispatch`، ثم يرفع تغييرات `data/`
تلقائياً إلى المستودع ويُنشر الموقع على GitHub Pages.

## النشر على GitHub Pages (مجاني، بدون خادم)

هذا التطبيق موقع ثابت (HTML/CSS/JS خالص) ولا يحتاج خطوة بناء. للتشغيل على الإنترنت
مجاناً عبر GitHub Pages دون إبقاء هاتفك أو OpenCode مفتوحاً:

1. أنشئ مستودعاً جديداً على GitHub ورفع ملفات المشروع إليه.
2. فعّل **GitHub Pages** من إعدادات المستودع:
   - Settings → Pages → Build and deployment → Source: **GitHub Actions**.
3. تأكد من أن سير العمل `.github/workflows/update-prices.yml` موجود بالصّلاحيات:
   `contents: write`, `pages: write`, `id-token: write` (مُضاف مسبقاً).
4. يتم التحديث التلقائي مرتين يومياً (10:00 و18:00 بتوقيت دمشق) عبر GitHub Actions:
   يجلب السكربت الأسعار، يُحدّث `data/prices.json` و`data/price-history.json`،
   ثم يُنشر الموقع على GitHub Pages.
5. لمعاينة فورية، يمكنك تشغيل السير العمل يدوياً من تبويب **Actions** في المستودع
   → **تحديث الأسعار ونشر الموقع** → **Run workflow**.

رابط الموقع بعد النشر: `https://<المستخدم>.github.io/<اسم-المستودع>/`

## التشغيل محلياً

```sh
python3 -m http.server 8080
# ثم افتح http://localhost:8080
```
