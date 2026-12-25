#!/usr/bin/env python3
"""
Сборщик квартир (Новокайдакский р-н, Днепр).

Что делает за один запуск:
  1. Открывает поисковые ссылки из config.json (OLX, DOM.RIA, Rieltor, LUN).
  2. Находит новые объявления и присваивает каждому номер (#к1, #к2, ...).
  3. Публикует каждое новое объявление в закрытый Telegram-канал
     (фото, параметры, телефон продавца, ссылка на оригинал, ссылка для клиента).
  4. Пересобирает сайт-витрину в папке docs/ (карточки с ВАШИМ телефоном).

Работает только на стандартной библиотеке Python — ничего ставить не нужно.

Запуск:
  python main.py            # обычный запуск
  python main.py --dry      # без отправки в Telegram (проверка)
  python main.py --site     # только пересобрать сайт
"""
import datetime
import gzip
import html
import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

_HERE = pathlib.Path(__file__).resolve().parent
ROOT = _HERE if (_HERE / "config.json").exists() else _HERE.parent
CONFIG_FILE = ROOT / "config.json"
DATA_FILE = ROOT / "data" / "objects.json"
DOCS = ROOT / "docs"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

SOURCES = {
    # домен: (код, название, база для относительных ссылок, шаблон ссылки на объявление)
    "olx.ua": ("olx", "OLX", "https://www.olx.ua",
               r'href=["\']((?:https://(?:www\.|m\.)?olx\.ua)?/d/(?:uk/)?obyavlenie/[^"\'?#]+?\.html)'),
    "dom.ria.com": ("domria", "DOM.RIA", "https://dom.ria.com",
                    r'href=["\']((?:https://dom\.ria\.com)?/(?:uk/|ru/)?realty-[^"\'?#]+?\.html)'),
    "rieltor.ua": ("rieltor", "Rieltor.ua", "https://rieltor.ua",
                   r'href=["\']((?:https://rieltor\.ua)?/flats-sale/view/\d+/?)'),
    "m2bomber.com": ("m2b", "M2bomber", "https://ua.m2bomber.com",
                     r'href=["\']((?:https://ua\.m2bomber\.com)?/obj/\d+/view/[^"\'?#]+)'),
    "lun.ua": ("lun", "LUN", "https://lun.ua",
               r'href=["\']((?:https://lun\.ua)?/(?:uk/|ru/)?[^"\'?#]*?\d{6,}[^"\'?#]*)'),
}

DRY = "--dry" in sys.argv
SITE_ONLY = "--site" in sys.argv


# ----------------------------------------------------------------- утилиты

def log(*a):
    print(*a, flush=True)


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_json(path, default):
    try:
        return json.loads(pathlib.Path(path).read_text("utf-8"))
    except FileNotFoundError:
        return default


def save_json(path, obj):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1), "utf-8")


def source_of(url):
    host = urllib.parse.urlparse(url).netloc.lower()
    for dom, info in SOURCES.items():
        if host == dom or host.endswith("." + dom):
            return info
    return None


class Gone(RuntimeError):
    """Страница удалена (404/410) — объявление снято."""


LAST_URL = {}


def fetch(url, tries=3):
    headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "uk-UA,uk;q=0.9,ru;q=0.8,en;q=0.6",
        "Accept-Encoding": "gzip, deflate",
    }
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                enc = (r.headers.get("Content-Encoding") or "").lower()
                if enc == "gzip":
                    raw = gzip.decompress(raw)
                elif enc == "deflate":
                    raw = zlib.decompress(raw)
                cs = r.headers.get_content_charset() or "utf-8"
                LAST_URL[url] = r.geturl()
                return raw.decode(cs, "replace")
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (404, 410):
                raise Gone(f"{url}: {e.code}")
            if e.code == 403:
                break
        except Exception as e:  # noqa
            last = e
        time.sleep(3 * (i + 1))
    raise RuntimeError(f"не удалось открыть {url}: {last}")


def fetch_bytes(url, limit=9_000_000):
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": UA, "Accept": "image/jpeg,image/png,image/*;q=0.8"})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = r.read(limit + 1)
            return data if 1000 < len(data) <= limit else None
    except Exception:  # noqa
        return None


def with_page(url, n):
    if n <= 1:
        return url
    p = urllib.parse.urlparse(url)
    q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True) if k != "page"]
    q.append(("page", str(n)))
    return urllib.parse.urlunparse(p._replace(query=urllib.parse.urlencode(q)))


def strip_tags(s):
    s = re.sub(r"<br\s*/?>|</p>|</div>|</li>", "\n", s or "", flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t ]+", " ", s)
    s = re.sub(r"\n\s*\n\s*\n+", "\n\n", s)
    return s.strip()


PHONE_RE = re.compile(r"(?:\+?3?8?[\s\-]?)?\(?0\d{2}\)?[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}")


SIGN_START = re.compile(
    r"^\s*(?:с уважением|з повагою|с ув\.|ваш[аи]?\s+(?:специалист|спеціаліст|риелтор|рієлтор|риэлтор|агент|менеджер|эксперт|експерт)"
    r"|(?:специалист|спеціаліст|эксперт|експерт)\s+по\s+недвижимости|(?:агентство|агенція)\s+(?:недвижимости|нерухомості)?"
    r"|ан\s+[«\"a-zа-яіїєґ]|ан\s*$|риелтор\s+[A-ZА-ЯІЇЄҐ]|рієлтор\s+[A-ZА-ЯІЇЄҐ]|контактное лицо|контактна особа)",
    re.I)
NAME_LINE = re.compile(r"^[\s\-–—•*]*[A-ZА-ЯІЇЄҐ][a-zа-яіїєґ'’ʼ]+(?:\s+[A-ZА-ЯІЇЄҐ][a-zа-яіїєґ'’ʼ]+)?[\s.!,)]*$")


def strip_signature(text):
    """Убирает подпись чужого риелтора в конце описания: «С уважением… Катерина», «АН …», «Сергій»."""
    if not text:
        return text
    lines = text.rstrip().split("\n")
    nonempty = [i for i, l in enumerate(lines) if l.strip()]
    tail = nonempty[-6:]  # подпись ищем только в последних строках
    for i in tail:
        if SIGN_START.search(lines[i]):
            lines = lines[:i]
            break
    keep_words = {"торг", "звоните", "телефонуйте", "пишите", "пишіть", "срочно", "терміново", "собственник",
                  "власник", "хозяин", "продам", "продаю", "без комиссии", "без комісії"}
    while lines and (not lines[-1].strip() or (NAME_LINE.match(lines[-1]) and len(lines[-1].strip()) <= 30
                                               and re.sub(r"[^\w\s]", "", lines[-1]).strip().lower() not in keep_words)):
        lines.pop()
    return "\n".join(lines).rstrip()


def hide_contacts(text):
    """Убирает телефоны, ссылки и ники из описания для клиента."""
    text = PHONE_RE.sub("", text or "")
    text = re.sub(r"https?://\S+|www\.\S+|t\.me/\S+|@[A-Za-z0-9_]{4,}", "", text)
    text = re.sub(r"(?im)^\s*(?:тел|телефон|звоните|дзвоніть|viber|вайбер|telegram)[\s.:]*$", "", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def norm_phone(p):
    d = re.sub(r"\D", "", p or "")
    if len(d) == 10 and d.startswith("0"):
        d = "38" + d
    if len(d) == 12 and d.startswith("380"):
        return "+" + d
    return None


def fmt_price(v):
    try:
        return f"{int(float(v)):,}".replace(",", " ")
    except (TypeError, ValueError):
        return str(v or "")


CUR = {"USD": "$", "UAH": "грн", "EUR": "€", "$": "$", "грн": "грн", "€": "€"}
RATES = {"USD": 41.5, "EUR": 45.0}  # запасной курс, обновляется с НБУ при каждом запуске


def load_rates(db):
    try:
        for r in json.loads(fetch("https://bank.gov.ua/NBUStatService/v1/statdirectory/exchange?json")):
            if r.get("cc") in ("USD", "EUR"):
                RATES[r["cc"]] = float(r["rate"])
        db["rates"] = dict(RATES)
    except Exception as ex:  # noqa
        log(f"курс НБУ не получен ({ex}), беру прошлый")
        RATES.update(db.get("rates") or {})


USD_RE = re.compile(r"(?:\$\s*(\d[\d\s.,]{2,9}\d)|(\d[\d\s.,]{2,9}\d)\s*(?:\$|usd|у\.?\s?е|дол))", re.I)


def usd_in_text(o, approx):
    """Ищет в тексте объявления цену в $, близкую к пересчитанной (±25%)."""
    text = f'{o.get("title", "")}\n{o.get("description", "")}'
    best = None
    for m in USD_RE.finditer(text):
        raw = (m.group(1) or m.group(2)).strip()
        raw = re.sub(r"[.,]\d{1,2}$", "", raw)  # копейки/центы
        try:
            val = int(re.sub(r"\D", "", raw))
        except ValueError:
            continue
        if 3000 <= val <= 3000000 and abs(val - approx) <= approx * 0.25:
            if best is None or abs(val - approx) < abs(best - approx):
                best = val
    return best


def price_usd(o):
    """Цена в долларах (гривны и евро переводятся по курсу НБУ)."""
    try:
        v = float(str(o.get("price")).replace(" ", "").replace(",", "."))
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    cur = (o.get("currency") or "").upper()
    if cur in ("UAH", "ГРН"):
        approx = v / RATES["USD"]
        exact = usd_in_text(o, approx)
        return exact if exact else round(approx / 100) * 100
    if cur in ("EUR", "€"):
        return round(v * RATES["EUR"] / RATES["USD"] / 100) * 100
    return v


def to_usd_text(v):
    """«48 000 грн» -> «1 100 $» в любом тексте параметра."""
    def rep(m):
        try:
            n = float(re.sub(r"[^\d.]", "", m.group(1).replace(",", ".")))
        except ValueError:
            return m.group(0)
        usd = n / RATES["USD"]
        return f"{fmt_price(round(usd / 10) * 10 if usd >= 100 else round(usd))} $"
    return re.sub(r"(\d[\d\s.,]*)\s*(?:грн|uah|₴)\.?", rep, str(v), flags=re.I)


RENT_RE = re.compile(r"оренд|аренд|rent|здам|сдам", re.I)


def is_rent(o):
    return bool(RENT_RE.search(o.get("category") or "")) or o.get("deal") == "rent"


def price_uah(o):
    try:
        v = float(str(o.get("price")).replace(" ", "").replace(",", "."))
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    cur = (o.get("currency") or "").upper()
    if cur in ("USD", "$"):
        v *= RATES["USD"]
    elif cur in ("EUR", "€"):
        v *= RATES["EUR"]
    return round(v / 50) * 50 if v >= 1000 else round(v)


def price_view(o):
    """(число, единица): продажа — в $, аренда — в грн/мес."""
    if is_rent(o):
        return price_uah(o), "грн"
    return price_usd(o), "$"


def price_str(o, ua=False):
    p, unit = price_view(o)
    if not p:
        return "Ціна за запитом" if ua else "Цена по запросу"
    tail = (" грн/міс" if ua else " грн/мес") if unit == "грн" else " $"
    return f"{fmt_price(p)}{tail}"


# --------------------------------------------------------- разбор страниц

def meta_tags(page):
    out = {}
    for tag in re.findall(r"<meta\b[^>]*>", page, re.I):
        k = re.search(r'(?:property|name|itemprop)\s*=\s*["\']([^"\']+)', tag, re.I)
        v = re.search(r'content\s*=\s*"([^"]*)"', tag, re.I) or re.search(r"content\s*=\s*'([^']*)'", tag, re.I)
        if k and v:
            out.setdefault(k.group(1).lower(), html.unescape(v.group(1)))
    return out


def json_ld(page):
    out = []
    for block in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', page, re.S | re.I):
        try:
            out.append(json.loads(block.strip()))
        except Exception:  # noqa
            pass
    return out


def walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from walk(v)


def as_list(x):
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


def olx_state(page):
    m = re.search(r'__PRERENDERED_STATE__\s*=\s*"((?:[^"\\]|\\.)*)"', page)
    if not m:
        return None
    try:
        return json.loads(json.loads('"' + m.group(1) + '"'))
    except Exception:  # noqa
        return None


def parse_listing(src_code, url, page):
    d = {"district": "", "created": "", "title": "", "description": "", "price": None, "currency": "", "photos": [],
         "params": {}, "address": "", "seller_phone": None, "seller_name": ""}

    # 1) OLX — у него вся информация лежит в JSON внутри страницы
    if src_code == "olx":
        st = olx_state(page) or {}
        ad = (st.get("ad") or {}).get("ad") or {}
        if ad:
            d["title"] = ad.get("title") or ""
            d["description"] = strip_tags(ad.get("description") or "")
            pr = ad.get("price") or {}
            rp = pr.get("regularPrice") or {}
            d["price"], d["currency"] = rp.get("value"), rp.get("currencyCode") or rp.get("currencySymbol") or ""
            dv = str(pr.get("displayValue") or "")
            if "$" in dv and re.search(r"\d", dv):
                d["price"], d["currency"] = re.sub(r"\D", "", dv), "USD"
            for ph in ad.get("photos") or []:
                u = ph if isinstance(ph, str) else (ph.get("link") or ph.get("url") or "")
                if u:
                    d["photos"].append(u.replace("{width}", "1000").replace("{height}", "750"))
            for p in ad.get("params") or []:
                name = p.get("name") or p.get("key")
                val = p.get("value")
                if isinstance(val, dict):
                    val = val.get("label") or val.get("value")
                val = val or p.get("normalizedValue")
                if name and val not in (None, ""):
                    d["params"][str(name)] = str(val)
            loc = ad.get("location") or {}
            d["district"] = loc.get("districtName") or ""
            d["address"] = ", ".join(x for x in [
                (loc.get("cityName") or ""), (loc.get("districtName") or "")] if x)
            d["seller_name"] = ((ad.get("user") or {}).get("name") or "")
            d["created"] = ad.get("createdTime") or ad.get("created_time") or ""
            # «Обновить» на OLX меняет только lastRefreshTime, дата создания остаётся старой
            d["refreshed"] = ad.get("lastRefreshTime") or ad.get("last_refresh_time") or ""
            for src in (ad, ad.get("user") or {}):
                if isinstance(src.get("isBusiness"), bool):
                    d["is_business"] = src["isBusiness"]
                    break

    # 2) Общие данные: Open Graph + JSON-LD (есть почти на всех сайтах)
    mt = meta_tags(page)
    d["title"] = d["title"] or mt.get("og:title") or mt.get("twitter:title") or ""
    if not d["title"]:
        t = re.search(r"<title>(.*?)</title>", page, re.S | re.I)
        d["title"] = strip_tags(t.group(1)) if t else ""
    for o in walk(json_ld(page)):
        if not d["description"] and isinstance(o.get("description"), str) and len(o["description"]) > 40:
            d["description"] = strip_tags(o["description"])
        for im in as_list(o.get("image")):
            u = im if isinstance(im, str) else (im.get("url") or im.get("contentUrl") if isinstance(im, dict) else None)
            if u and u.startswith("http") and u not in d["photos"]:
                d["photos"].append(u)
        if d["price"] is None and o.get("@type") in ("Offer", "AggregateOffer") and o.get("price"):
            d["price"], d["currency"] = o.get("price"), o.get("priceCurrency") or ""
        if "numberOfRooms" in o and o["numberOfRooms"] not in (None, "", {}):
            r = o["numberOfRooms"]
            d["params"].setdefault("Комнат", str(r.get("value") if isinstance(r, dict) else r))
        if isinstance(o.get("floorSize"), dict) and o["floorSize"].get("value"):
            d["params"].setdefault("Площадь", f'{o["floorSize"]["value"]} м²')
        if isinstance(o.get("address"), dict) and not d["address"]:
            a = o["address"]
            d["address"] = ", ".join(x for x in [a.get("addressLocality"), a.get("streetAddress")] if isinstance(x, str) and x)
        if isinstance(o.get("telephone"), str) and not d["seller_phone"]:
            d["seller_phone"] = norm_phone(o["telephone"])
    d["description"] = d["description"] or mt.get("og:description") or mt.get("description") or ""
    if mt.get("og:image") and mt["og:image"] not in d["photos"]:
        d["photos"].append(mt["og:image"])
    if d["price"] is None:
        for k in ("product:price:amount", "og:price:amount", "price"):
            if mt.get(k):
                d["price"] = mt[k]
                d["currency"] = mt.get(k.replace("amount", "currency"), "")
                break

    # 3) Телефон продавца — если он есть прямо в странице
    if not d["seller_phone"]:
        for cand in re.findall(r'tel:(\+?\d[\d\s\-()]{8,})', page) + \
                re.findall(r'"(?:phone|phoneNumber|telephone|phones?)"\s*:\s*"(\+?\d[\d\s\-()]{8,})"', page):
            p = norm_phone(cand)
            if p:
                d["seller_phone"] = p
                break
    if not d["seller_phone"]:
        m = PHONE_RE.search(d["description"])
        if m:
            d["seller_phone"] = norm_phone(m.group(0))

    # 4) Параметры из текста, если сайт их не отдал
    text = f'{d["title"]}\n{d["description"]}'
    have = " ".join(d["params"].keys()).lower()
    if not re.search(r"комнат|кімнат", have):
        m = re.search(r"\b([1-6])\s*-?\s*(?:х\s*)?(?:к\b|кк\b|комн|кімн|room)", text, re.I)
        if m:
            d["params"]["Комнат"] = m.group(1)
    if not re.search(r"площ", have):
        m = re.search(r"(\d{2,3}(?:[.,]\d)?)\s*(?:м²|м2|кв\.?\s*м)", text, re.I)
        if m:
            d["params"]["Площадь"] = m.group(1).replace(",", ".") + " м²"
    if not re.search(r"этаж|поверх", have):
        m = re.search(r"\b(\d{1,2})\s*/\s*(\d{1,2})\s*(?:эт|пов)", text, re.I) or \
            re.search(r"(?:эт|пов)\w*\.?\s*(\d{1,2})\s*(?:/|из|з)\s*(\d{1,2})", text, re.I)
        if m:
            d["params"]["Этаж"] = f"{m.group(1)} из {m.group(2)}"
    body_text = strip_tags(re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", page, flags=re.S | re.I))[:20000]
    if not re.search(r"этаж|поверх", " ".join(d["params"].keys()), re.I):
        m = re.search(r"(?:поверх|этаж)\w*\s*:?\s*(\d{1,2})\s*(?:/|из|з)\s*(\d{1,2})", body_text, re.I)
        if m:
            d["params"]["Этаж"] = f"{m.group(1)} из {m.group(2)}"
    if d["price"] is None and src_code == "m2b":
        m = re.search(r"(\d{1,3}(?:[ \u00a0]\d{3})+|\d{4,7})\s*(\$|₴|грн)", body_text)
        if m:
            d["price"] = re.sub(r"\D", "", m.group(1))
            d["currency"] = "USD" if m.group(2) == "$" else "UAH"
    if d["price"] is None:
        m = re.search(r"(\d[\d\s]{3,9})\s*(\$|usd|у\.?\s?е|грн|€)", text, re.I)
        if m:
            d["price"] = re.sub(r"\s", "", m.group(1))
            c = m.group(2).lower()
            d["currency"] = "USD" if c in ("$", "usd") or c.startswith("у") else ("EUR" if c == "€" else "UAH")

    d["photos"] = [u for i, u in enumerate(d["photos"]) if u not in d["photos"][:i]][:20]
    d["title"] = strip_tags(d["title"])[:200]
    d["description"] = strip_signature(d["description"])
    return d


GONE_RE = re.compile(r"оголошення (?:більше )?(?:не доступне|неактивне|деактивоване)|объявление (?:больше )?(?:не доступно|неактивно|деактивировано)"
                     r"|оголошення знято|объявление снято|об'єкт продано|объект продан|неактуальн|знято з продажу|снят с продажи", re.I)


def page_gone(src_code, url, page):
    """True, если объявление снято/продано (по странице)."""
    final = LAST_URL.get(url, url)
    if src_code == "olx":
        if "/obyavlenie/" not in final:  # OLX перенаправил на список — объявления нет
            return True
        st = olx_state(page)
        if st is not None:
            ad = (st.get("ad") or {}).get("ad")
            if not ad:
                return True
            status = str(ad.get("status") or "active").lower()
            if status not in ("active", ""):
                return True
            return False
    if src_code == "m2b":
        return "/obj/" not in final
    # остальные сайты: только явная надпись в заголовке страницы
    t = re.search(r"<title>(.*?)</title>", page, re.S | re.I)
    return bool(t and GONE_RE.search(strip_tags(t.group(1))))


OWNER_RE = re.compile(r"від власника|от собственника|от хозяина|від господаря|власник|собственник|хозяин|без комісі|без комисси|без посредник|без посередник", re.I)
AGENT_RE = re.compile(r"від агентства|от агентства|агентств|агенция|рі[еє]лтор|риелтор|риэлтор|посредник|посередник|комісія|комиссия|\bАН\b|послуги агент|услуги агент", re.I)


def card_label(chunk):
    """Метка продавца в карточке поисковой выдачи (m2bomber и др.)."""
    t = strip_tags(chunk)[:1500]
    if re.search(r"від агентства|от агентства|агентство", t, re.I):
        return "agent"
    if re.search(r"від власника|от собственника|власник|собственник", t, re.I):
        return "owner"
    return None


def seller_kind(d, label):
    """agent / owner / None + откуда взято."""
    if d.get("is_business") is True:
        return "agent", "OLX: бизнес-аккаунт"
    if label:
        return label, "метка на сайте"
    text = f'{d.get("title", "")}\n{d.get("description", "")}'
    a, o = AGENT_RE.search(text), OWNER_RE.search(text)
    if a and not re.search(r"без (?:комісі|комисси|посредник|посередник)", text, re.I):
        return "agent", f"в тексте: «{a.group(0)}»"
    if o:
        return "owner", f"в тексте: «{o.group(0)}»"
    if d.get("is_business") is False:
        return "owner", "OLX: частное лицо"
    return None, ""


def listing_key(src_code, url):
    m = re.search(r"/obj/(\d+)/", url)
    if m:
        return f"{src_code}:{m.group(1)}"
    m = re.search(r"-ID([A-Za-z0-9]+)\.html", url)
    if m:
        return f"{src_code}:{m.group(1)}"
    nums = re.findall(r"\d{5,}", url)
    return f"{src_code}:{nums[-1] if nums else url}"


def find_links(page, pattern, base):
    out = []
    for h in re.findall(pattern, page):
        u = h if h.startswith("http") else base + h
        u = u.replace("://m.olx.ua", "://www.olx.ua").replace("://m2bomber.com", "://ua.m2bomber.com")
        if u not in out:
            out.append(u)
    return out


# ------------------------------------------------------------ Telegram

def tg(method, **params):
    return _tg_send(method, json.dumps(params).encode(), "application/json")


def tg_files(method, fields, files):
    """Отправка с загрузкой файлов (фото), когда Telegram не может скачать их по ссылке."""
    boundary = f"----kv{int(time.time() * 1000)}"
    body = bytearray()
    for k, v in fields.items():
        body += f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    for name, data in files.items():
        body += (f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{name}.jpg"\r\n'
                 f'Content-Type: image/jpeg\r\n\r\n').encode() + data + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    return _tg_send(method, bytes(body), f"multipart/form-data; boundary={boundary}")


def _tg_send(method, body, ctype):
    token = os.environ.get("TG_TOKEN")
    if not token or DRY:
        log(f"  [telegram:{method}] (пропущено)")
        return {"ok": True}
    url = f"https://api.telegram.org/bot{token}/{method}"
    for _ in range(4):
        req = urllib.request.Request(url, data=body, headers={"Content-Type": ctype})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            info = json.loads(e.read() or b"{}")
            wait = (info.get("parameters") or {}).get("retry_after")
            if wait:
                time.sleep(int(wait) + 1)
                continue
            log(f"  telegram {method}: {info.get('description')}")
            return info
        except Exception as e:  # noqa
            log(f"  telegram {method}: {e}")
            time.sleep(5)
    return {"ok": False}


def e(s):
    return html.escape(str(s or ""), quote=False)


def params_line(o):
    p = o.get("params") or {}
    parts = []
    r = rooms_of(o)
    if r:
        parts.append(f"{r}-комн")
    for k, v in p.items():
        if "площ" in k.lower():
            v = str(v)
            parts.append(v if "м" in v else v + " м²")
            break
    fl, tot = None, building_floors(o)
    for k, v in p.items():
        if re.search(r"этаж|поверх", k, re.I) and not re.search(r"поверховість|этажность|этажей|поверхів", k, re.I):
            m = re.search(r"\d{1,2}", str(v))
            fl = m.group(0) if m else None
            break
    if fl and tot:
        parts.append(f"{fl}/{tot} эт.")
    elif fl:
        parts.append(f"{fl} эт.")
    elif tot:
        parts.append(f"дом {tot} эт.")
    return ", ".join(parts)


def _mid(r):
    res = (r or {}).get("result")
    if isinstance(res, list) and res:
        return res[0].get("message_id")
    if isinstance(res, dict):
        return res.get("message_id")
    return None


def send_photos(chat, urls, caption=None):
    """Альбом с подписью под фото (как у Findly). Возвращает id сообщения или None."""
    urls = urls[:10]
    if not urls:
        return None
    cap = {"caption": caption, "parse_mode": "HTML"} if caption else {}
    # 1) скачиваем сами и загружаем в Telegram — так надёжнее всего
    files = {}
    for i, u in enumerate(urls):
        data = fetch_bytes(u)
        if data:
            files[f"p{i}"] = data
    if len(files) >= 2:
        media = [{"type": "photo", "media": f"attach://{k}"} for k in files]
        media[0].update(cap)
        r = tg_files("sendMediaGroup", {"chat_id": chat, "media": json.dumps(media)}, files)
        if r.get("ok"):
            return _mid(r) or True
    if len(files) == 1:
        k = next(iter(files))
        fields = {"chat_id": chat}
        fields.update(cap)
        r = tg_files("sendPhoto", fields, {"photo": files[k]})
        if r.get("ok"):
            return _mid(r) or True
    # 2) запасной вариант — по ссылкам
    if len(urls) >= 2:
        media = [{"type": "photo", "media": u} for u in urls]
        media[0].update(cap)
        r = tg("sendMediaGroup", chat_id=chat, media=media)
        if r.get("ok"):
            return _mid(r) or True
    r = tg("sendPhoto", chat_id=chat, photo=urls[0], **cap)
    if r.get("ok"):
        return _mid(r) or True
    return None


def published_line(created):
    """«⏱ На OLX с 14:05 (12 мин назад)»."""
    if not created:
        return ""
    try:
        t = datetime.datetime.fromisoformat(str(created).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=datetime.timezone.utc)
        try:
            from zoneinfo import ZoneInfo
            local = t.astimezone(ZoneInfo("Europe/Kyiv"))
        except Exception:  # noqa
            local = t.astimezone(datetime.timezone(datetime.timedelta(hours=2)))
        mins = int((datetime.datetime.now(datetime.timezone.utc) - t).total_seconds() // 60)
        ago = f"{mins} мин назад" if mins < 120 else (f"{mins // 60} ч назад" if mins < 2880 else f"{mins // 1440} дн назад")
        fresh = "🆕 " if mins < 120 else ""
        return f"{fresh}⏱ Опубликовано: {local.strftime('%d.%m %H:%M')} ({ago})"
    except Exception:  # noqa
        return ""


def age_minutes(created):
    """Сколько минут назад создано объявление; None — если дата неизвестна."""
    if not created:
        return None
    try:
        t = datetime.datetime.fromisoformat(str(created).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=datetime.timezone.utc)
        return int((datetime.datetime.now(datetime.timezone.utc) - t).total_seconds() // 60)
    except Exception:  # noqa
        return None


def too_old_for_tg(cfg, o):
    """Старое объявление, которое просто «обновили» на OLX, в канал не шлём (на сайте и в Базе оно будет)."""
    max_h = cfg.get("telegram_max_age_hours", 24)
    age = age_minutes(o.get("created"))
    return bool(max_h) and age is not None and age > max_h * 60


def ago_ua(created):
    try:
        t = datetime.datetime.fromisoformat(str(created).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=datetime.timezone.utc)
        m = int((datetime.datetime.now(datetime.timezone.utc) - t).total_seconds() // 60)
    except Exception:  # noqa
        return "", False
    txt = f"{m} хв тому" if m < 120 else (f"{m // 60} год тому" if m < 2880 else f"{m // 1440} дн тому")
    return txt, m < 120


def post_to_channel(cfg, o, seller_phone, card_url, dup_of):
    """Сообщение в стиле Findly: альбом фото, под ним короткая карточка."""
    chat = os.environ.get("TG_CHAT_ID")
    if not chat and not DRY:
        log("  нет TG_CHAT_ID — пропускаю отправку")
        return None
    rent = is_rent(o)
    ago, fresh = ago_ua(o.get("created")) if o.get("created") else ("", True)
    head = ("🆕 " if fresh else "🏠 ") + ("Нова квартира в оренду" if rent else "Нова квартира")
    lines = [f"<b>{head}</b>  #к{o['num']}", ""]
    place = o.get("address") or ""
    if place:
        lines.append(e(place))
    lines.append(f'<i>{e(o["title"][:120])}</i>')
    lines.append("")
    if price_view(o)[0]:
        lines.append(f"<b>Ціна:</b> {e(price_str(o, ua=True))}")
    r = rooms_of(o)
    if r:
        lines.append(f"<b>Кімнат:</b> {r} кімн.")
    fl, tot = floor_of(o), building_floors(o)
    if fl or tot:
        lines.append(f"<b>Поверх:</b> {fl or '?'}/{tot or '?'}")
    ar = area_of(o)
    if ar:
        lines.append(f"<b>Площа:</b> {ar:g} м²")
    lines.append("")
    sk = o.get("seller_kind")
    if sk == "owner":
        lines.append("👤 <b>Власник</b>")
    elif sk == "agent":
        lines.append("🏢 Рієлтор / агентство")
    if seller_phone:
        lines.append(f"☎️ <code>{e(seller_phone)}</code>")
    if ago:
        lines.append(f"⏱ Опубліковано {ago}")
    lines.append(f'🔗 <a href="{e(o["url"])}">Оригінал ({e(o["source_name"])})</a>')
    lines.append(f"👤 Для клієнта: <code>{e(card_url)}</code>")
    if dup_of:
        lines.append(f"⚠️ Можливо, та сама квартира, що й #к{dup_of}")
    text = "\n".join(lines)
    mid = send_photos(chat, o.get("photos") or [], caption=text) if len(text) <= 1024 else None
    if not mid:  # нет фото или не загрузились — отправляем просто текстом
        rr = tg("sendMessage", chat_id=chat, text=text, parse_mode="HTML", disable_web_page_preview=True)
        mid = _mid(rr)
    time.sleep(4)  # чтобы Telegram не ругался на частые сообщения
    return mid if isinstance(mid, int) else None


def tg_allowed(cfg, o):
    """Аренду можно не присылать в Telegram (она всё равно есть на сайте и в Базе)."""
    return not (is_rent(o) and not cfg.get("telegram_rent", True))


def notify(o, text):
    """Короткое сообщение в канал ответом на исходное объявление (если знаем его)."""
    if not tg_allowed(CFG, o) or o.get("tg") is False:
        return
    chat = os.environ.get("TG_CHAT_ID")
    params = dict(chat_id=chat, text=text, parse_mode="HTML", disable_web_page_preview=True)
    if o.get("msg_id"):
        params["reply_parameters"] = {"message_id": o["msg_id"], "allow_sending_without_reply": True}
    tg("sendMessage", **params)
    time.sleep(3)


def recheck(cfg, db):
    """Раз в сутки перепроверяет старые объявления: снято/продано, изменилась цена."""
    per_run = int(cfg.get("recheck_per_run", 8))
    if per_run <= 0:
        return
    now = datetime.datetime.now(datetime.timezone.utc)

    def last(o):
        try:
            return datetime.datetime.fromisoformat((o.get("checked") or o.get("added") or "2000-01-01T00:00:00Z").replace("Z", "+00:00"))
        except ValueError:
            return datetime.datetime(2000, 1, 1, tzinfo=datetime.timezone.utc)
    todo = [o for o in db["objects"].values()
            if not o.get("removed") and (now - last(o)).total_seconds() > 20 * 3600]
    todo.sort(key=last)
    todo = todo[:per_run]
    if not todo:
        return
    log(f"\n== Перепроверка старых объявлений: {len(todo)}")
    results = []
    for o in todo:
        gone, d = False, None
        try:
            page = fetch(o["url"], tries=2)
            gone = page_gone(o.get("source"), o["url"], page)
            if not gone:
                d = parse_listing(o.get("source"), o["url"], page)
        except Gone:
            gone = True
        except Exception as ex:  # noqa
            log(f"  #к{o['num']}: не открылось ({ex})")
            continue
        results.append((o, gone, d))
        time.sleep(2)
    # защита: если «снято» оказалось всё подряд — скорее всего, сайт что-то поменял, ничего не трогаем
    if len(results) >= 5 and all(g for _, g, _ in results):
        log("  подозрительно: все объявления «сняты» — пропускаю, проверьте сайт")
        return
    stamp = now_iso()
    for o, gone, d in results:
        o["checked"] = stamp
        if gone:
            o["removed"] = stamp
            log(f"  ❌ #к{o['num']} снято")
            notify(o, f"❌ <b>#к{o['num']}</b> снято с публикации — скорее всего, {'сдана' if is_rent(o) else 'продана'}.\n"
                      f"<i>{e(o['title'][:120])}</i>\nНа сайте для клиентов больше не показывается.")
            continue
        if not d or d.get("price") in (None, ""):
            continue
        old_p, unit = price_view(o)
        new_o = dict(o, price=d["price"], currency=d["currency"])
        new_p, _ = price_view(new_o)
        if old_p and new_p and abs(new_p - old_p) >= max(old_p * 0.01, 1):
            hist = o.setdefault("price_history", [])
            hist.append([stamp[:10], old_p])
            o["price"], o["currency"] = d["price"], d["currency"]
            diff = (new_p - old_p) / old_p * 100
            arrow = "📉" if new_p < old_p else "📈"
            word = "снизили" if new_p < old_p else "подняли"
            log(f"  {arrow} #к{o['num']}: {old_p} → {new_p}")
            notify(o, f"{arrow} <b>#к{o['num']}</b> цену {word}: {e(price_str(dict(o, price=old_p, currency='USD' if unit == '$' else 'UAH')))}"
                      f" → <b>{e(price_str(o))}</b> ({diff:+.0f}%)\n<i>{e(o['title'][:120])}</i>")


# ---------------------------------------------------------------- сайт


def building_floors(o):
    """Сколько этажей в доме (None, если неизвестно)."""
    p = o.get("params") or {}
    for k, v in p.items():
        if re.search(r"поверховість|этажность|этажей|поверхів|floors", k, re.I):
            m = re.search(r"\d{1,2}", str(v))
            if m:
                return int(m.group(0))
    for k, v in p.items():
        if re.search(r"этаж|поверх", k, re.I):
            m = re.search(r"\d{1,2}\s*(?:/|из|з)\s*(\d{1,2})", str(v))
            if m:
                return int(m.group(1))
    text = f'{o.get("title", "")}\n{o.get("description", "")}'
    m = re.search(r"\b\d{1,2}\s*/\s*(\d{1,2})\b", text) or \
        re.search(r"(?:эт|пов)\w*\.?\s*\d{1,2}\s*(?:/|из|з)\s*(\d{1,2})", text, re.I) or \
        re.search(r"\b(\d{1,2})\s*-?\s*(?:ти|ми|х|и|ох|ех)?\s*(?:этажн|поверхов)", text, re.I)
    if m and 1 <= int(m.group(1)) <= 40:
        return int(m.group(1))
    return None


def floor_ok(cfg, o):
    key = "min_building_floors_rent" if is_rent(o) and "min_building_floors_rent" in cfg else "min_building_floors"
    need = int(cfg.get(key, 9) or 0)
    if not need:
        return True
    f = building_floors(o)
    return f is None or f >= need


def rooms_of(o):
    for k, v in (o.get("params") or {}).items():
        if re.search(r"комнат|кімнат", k, re.I):
            m = re.search(r"\d", str(v))
            if m:
                return m.group(0)
    return None


DEFAULT_AGENT = {
    "site_name": "",
    "site_tagline": "Продаж та оренда нерухомості · Дніпро",
    "name": "Ваше ім'я",
    "title": "Рієлтор",
    "agency": "",
    "city": "Дніпро",
    "avatar": "",
    "years": "",
    "deals": "",
    "phones": [],
    "telegram": "",
    "viber": "",
    "whatsapp": "",
    "facebook": "",
    "tiktok": "",
    "specialization": ["Квартири", "Продаж", "Оренда"],
    "services": [],
}


def agent(cfg):
    a = dict(DEFAULT_AGENT)
    a.update({k: v for k, v in (cfg.get("agent") or {}).items() if v is not None})
    if cfg.get("contact_phone") and not (cfg.get("agent") or {}).get("phones"):
        a["phones"] = [cfg["contact_phone"]] + list(a.get("phones") or [])
    a["phones"] = [p for p in (a.get("phones") or []) if digits(p)]
    if isinstance(a.get("services"), str):
        a["services"] = [x.strip() for x in a["services"].split("\n") if x.strip()]
    if isinstance(a.get("specialization"), str):
        a["specialization"] = [x.strip() for x in a["specialization"].split(",") if x.strip()]
    if not a.get("site_name"):
        a["site_name"] = a.get("agency") or a.get("name")
    return a


def avatar_src(a, root=""):
    v = (a.get("avatar") or "").strip()
    if not v:
        return ""
    return v if v.startswith("http") else root + pathlib.Path(v).name


def ava_html(a, cls="ava", root=""):
    src = avatar_src(a, root)
    if src:
        return f'<img class="{cls}" src="{e(src)}" alt="" referrerpolicy="no-referrer">'
    ini = "".join(w[:1] for w in str(a.get("name") or "").split()[:2]).upper() or "★"
    return f'<div class="{cls} ini">{e(ini)}</div>'


def digits(p):
    return re.sub(r"\D", "", str(p or ""))


def nice_phone(p):
    d = digits(p)
    if len(d) == 12 and d.startswith("380"):
        return f"+38 ({d[2:5]}) {d[5:8]}-{d[8:10]}-{d[10:]}"
    return str(p)


ICONS = {
    "phone": '<path d="M6.6 10.8a15.1 15.1 0 0 0 6.6 6.6l2.2-2.2c.3-.3.7-.4 1-.2 1.1.4 2.3.6 3.6.6.6 0 1 .4 1 1V20c0 .6-.4 1-1 1A17 17 0 0 1 3 4c0-.6.4-1 1-1h3.5c.6 0 1 .4 1 1 0 1.3.2 2.5.6 3.6.1.3 0 .7-.2 1z"/>',
    "tg": '<path d="M21.4 4.6 18.3 19.3c-.2 1-.8 1.3-1.7.8l-4.6-3.4-2.2 2.1c-.2.2-.5.5-1 .5l.3-4.7 8.6-7.8c.4-.3-.1-.5-.6-.2L6.5 13.3 2 11.9c-1-.3-1-1 .2-1.5l17.9-6.9c.8-.3 1.6.2 1.3 1.1z"/>',
    "viber": '<path d="M12 2C6.5 2 3 4.6 3 10.2c0 3 1 5.1 2.7 6.4V21l3.4-2.6c.9.2 1.9.3 2.9.3 5.5 0 9-2.6 9-8.5S17.5 2 12 2zm4.2 12.4c-.3.6-1.3 1.2-1.9 1.2-.5 0-1 .1-3.3-.9-2.8-1.2-4.5-4.1-4.6-4.3-.1-.2-1.1-1.5-1.1-2.8s.7-2 1-2.3c.2-.3.5-.3.7-.3h.5c.2 0 .4 0 .6.5l.8 2c.1.1.1.3 0 .5l-.3.5-.4.4c-.1.1-.3.3-.1.6.2.3.8 1.3 1.7 2.1 1.2 1 2.1 1.3 2.4 1.5.3.1.5.1.6-.1l.9-1c.2-.3.4-.2.6-.1l1.9.9c.3.1.4.2.5.3.1.2.1.7-.1 1.3z"/>',
    "wa": '<path d="M12 2a10 10 0 0 0-8.6 15.1L2 22l5-1.3A10 10 0 1 0 12 2zm5.1 13.9c-.2.6-1.2 1.2-1.7 1.2-.4.1-1 .1-1.6-.1l-1.5-.5c-2.6-1.1-4.3-3.7-4.4-3.9-.1-.2-1-1.4-1-2.7s.7-1.9.9-2.2c.2-.3.5-.3.7-.3h.5c.2 0 .4 0 .6.5l.8 1.9c.1.1.1.3 0 .5l-.3.5-.4.5c-.1.1-.3.3-.1.6.2.3.8 1.3 1.7 2.1 1.2 1 2.1 1.3 2.4 1.5.3.1.5.1.7-.1l.9-1.1c.2-.3.4-.2.6-.1l1.9.9c.3.1.5.2.5.3.1.2.1.7-.2 1.4z"/>',
    "fb": '<path d="M14 8V6c0-.9.6-1 1-1h3V1h-4c-3.3 0-4 2.4-4 4v3H7v4h3v11h4V12h3.4l.6-4z"/>',
    "tt": '<path d="M16.6 2h-3.4v13.4a2.9 2.9 0 1 1-2.1-2.8V9.1a6.3 6.3 0 1 0 5.5 6.3V8.6a8 8 0 0 0 4.4 1.4V6.6a4.6 4.6 0 0 1-4.4-4.6z"/>',
    "pin": '<path d="M12 2a7 7 0 0 0-7 7c0 5.2 7 13 7 13s7-7.8 7-13a7 7 0 0 0-7-7zm0 9.5A2.5 2.5 0 1 1 12 6.5a2.5 2.5 0 0 1 0 5z"/>',
    "check": '<path d="M9 16.2 4.8 12l-1.4 1.4L9 19 21 7l-1.4-1.4z"/>',
}


def icon(name, size=18):
    return (f'<svg width="{size}" height="{size}" viewBox="0 0 24 24" fill="currentColor" '
            f'aria-hidden="true">{ICONS[name]}</svg>')


CSS = """
:root{--bg:#f4f6fb;--card:#fff;--ink:#0f1b2d;--mute:#667085;--line:#e4e8f0;--acc:#2563eb;--acc2:#e8efff;--ok:#16a34a;--gold:#f5a524}
*{box-sizing:border-box}html{scroll-behavior:smooth}
body{margin:0;font:16px/1.55 Inter,-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;background:var(--bg);color:var(--ink)}
a{color:var(--acc);text-decoration:none}img{display:block}
.wrap{max-width:1080px;margin:0 auto;padding:0 18px}
.top{position:sticky;top:0;z-index:20;background:rgba(255,255,255,.92);backdrop-filter:blur(10px);border-bottom:1px solid var(--line)}
.top .wrap{display:flex;align-items:center;gap:18px;height:62px}
.brand{display:flex;align-items:center;gap:10px;font-weight:700;color:var(--ink);white-space:nowrap}
.brand img{width:38px;height:38px;border-radius:50%;object-fit:cover}
.brand span{display:flex;flex-direction:column;line-height:1.15}.brand small{font-weight:500;font-size:12px;color:var(--mute)}
.sitename{font-size:14px;letter-spacing:.08em;text-transform:uppercase;opacity:.8;margin-bottom:18px}
.nav{display:flex;gap:18px;margin-left:auto}.nav a{color:var(--ink);font-weight:500}.nav a:hover{color:var(--acc)}
.top .call{display:flex;align-items:center;gap:6px;font-weight:700;white-space:nowrap}
@media(max-width:720px){.nav{display:none}.top .call{margin-left:auto}.brand small{display:none}.brand span{font-size:14px;white-space:normal;max-width:170px}}
.hero{background:linear-gradient(135deg,#0f1b2d 0%,#1e3a8a 100%);color:#fff;padding:46px 0 90px}
.prof{display:flex;gap:26px;align-items:center;flex-wrap:wrap}
.ava{width:132px;height:132px;border-radius:50%;object-fit:cover;border:4px solid rgba(255,255,255,.9);box-shadow:0 10px 30px rgba(0,0,0,.25);background:#cbd5e1}
.prof h1{margin:0;font-size:32px;line-height:1.2}.role{opacity:.9;font-size:17px;margin:4px 0 10px}
.badge-on{display:inline-flex;align-items:center;gap:6px;background:rgba(22,163,74,.18);color:#86efac;border-radius:99px;padding:3px 12px;font-size:13px;font-weight:600}
.badge-on:before{content:"";width:8px;height:8px;border-radius:50%;background:#22c55e}
.meta{display:flex;flex-wrap:wrap;gap:6px 18px;margin-top:12px;opacity:.9;font-size:15px}.meta span{display:flex;align-items:center;gap:6px}
.stats{display:grid;grid-template-columns:repeat(3,1fr);gap:14px;margin-top:-58px;position:relative}
.stat{background:var(--card);border-radius:18px;padding:20px;text-align:center;box-shadow:0 8px 30px rgba(15,27,45,.08)}
.stat b{display:block;font-size:30px;color:var(--acc);line-height:1.1}.stat span{color:var(--mute);font-size:14px}
section{padding:34px 0 6px}h2{font-size:24px;margin:0 0 16px;display:flex;justify-content:space-between;align-items:baseline;gap:10px}
h2 a{font-size:15px;font-weight:600}
.tags{display:flex;flex-wrap:wrap;gap:10px}.tag{background:var(--acc2);color:var(--acc);font-weight:600;padding:8px 16px;border-radius:99px}
.services{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:10px}
.svc{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:13px 15px;display:flex;gap:10px;align-items:flex-start}
.svc svg{color:var(--ok);flex:0 0 auto;margin-top:3px}
.msg{display:flex;flex-wrap:wrap;gap:10px}
.mbtn{display:inline-flex;align-items:center;gap:8px;padding:12px 18px;border-radius:14px;font-weight:700;color:#fff}
.mbtn.call{background:var(--ok)}.mbtn.tg{background:#229ed9}.mbtn.vb{background:#7360f2}.mbtn.wa{background:#25d366}.mbtn.fb{background:#1877f2}.mbtn.tt{background:#111}
.fbox{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:16px;margin:0 0 18px;display:flex;flex-direction:column;gap:12px}
.rooms{display:flex;align-items:center;gap:8px;flex-wrap:wrap}.rooms b{margin-right:4px}
.rooms button{min-width:48px;padding:9px 14px;border-radius:10px;border:1px solid var(--line);background:#fff;font-size:15px;font-weight:600;cursor:pointer}
.rooms button.on{background:var(--acc);border-color:var(--acc);color:#fff}
.frow{display:flex;flex-wrap:wrap;gap:12px;align-items:flex-end}
.frow label{display:flex;flex-direction:column;gap:4px;font-size:13px;color:var(--mute);flex:1 1 180px}
.frow label span{display:flex;gap:6px}
.fbox input,.fbox select{padding:10px 11px;border-radius:10px;border:1px solid var(--line);font-size:15px;background:#fff;min-width:0;width:100%;color:var(--ink)}
.frow label.ck{flex:0 0 auto;flex-direction:row;align-items:center;gap:6px;font-size:15px;color:var(--ink);padding:10px 0}
.frow label.ck input{width:18px;height:18px}
.qq{flex:2 1 220px;width:auto!important}.frow select#so{flex:1 1 170px;width:auto}
.rs{padding:10px 16px;border-radius:10px;border:1px solid var(--line);background:#fff;font-size:15px;font-weight:600;cursor:pointer}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:16px}
.item{background:var(--card);border-radius:18px;overflow:hidden;color:inherit;border:1px solid var(--line);transition:transform .15s,box-shadow .15s;display:flex;flex-direction:column}
.item:hover{transform:translateY(-3px);box-shadow:0 12px 30px rgba(15,27,45,.1)}
.ph{position:relative;aspect-ratio:4/3;background:#dfe5ee}.ph img{width:100%;height:100%;object-fit:cover}
.deal{position:absolute;left:12px;top:12px;background:var(--acc);color:#fff;font-size:12px;font-weight:700;padding:4px 10px;border-radius:8px}
.no{position:absolute;right:12px;top:12px;background:rgba(15,27,45,.75);color:#fff;font-size:12px;font-weight:700;padding:4px 10px;border-radius:8px}
.ib{padding:14px 16px 16px}.price{font-size:22px;font-weight:800}.ttl{font-weight:600;margin:4px 0 2px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.addr{color:var(--mute);font-size:14px;display:flex;gap:4px;align-items:center}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px}.chip{background:var(--bg);border-radius:8px;padding:3px 9px;font-size:13px;color:#344054}
.contact{background:var(--card);border-radius:22px;padding:24px;margin:34px 0;display:flex;gap:22px;align-items:center;flex-wrap:wrap;box-shadow:0 8px 30px rgba(15,27,45,.06)}
.contact .ava{width:84px;height:84px;border-width:0}.contact h3{margin:0 0 2px}.contact p{margin:0;color:var(--mute)}
.contact .msg{margin-left:auto}
footer{color:var(--mute);font-size:13px;text-align:center;padding:20px 0 34px}
.gal{display:flex;gap:10px;overflow-x:auto;scroll-snap-type:x mandatory;border-radius:18px;margin-top:20px}
.gal img{height:420px;max-width:92%;object-fit:cover;border-radius:18px;scroll-snap-align:start;background:#dfe5ee;flex:0 0 auto}
@media(max-width:720px){.gal img{height:270px}.prof h1{font-size:26px}.stat b{font-size:24px}}
.obj{display:grid;grid-template-columns:1fr 340px;gap:22px;margin-top:20px;align-items:start}
@media(max-width:860px){.obj{grid-template-columns:1fr}}
.panel{background:var(--card);border-radius:18px;padding:20px;border:1px solid var(--line)}
.side{position:sticky;top:80px}.side .price{font-size:30px}.side .msg{flex-direction:column}.side .mbtn{justify-content:center}
.params{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px;margin:14px 0}
.pr{background:var(--bg);border-radius:12px;padding:10px 12px}.pr span{display:block;color:var(--mute);font-size:13px}.pr b{font-size:15px}
.desc{white-space:pre-line}.note{color:var(--mute);font-size:14px}
.big-no{display:inline-block;background:var(--acc2);color:var(--acc);font-weight:800;border-radius:10px;padding:4px 12px}
"""


CSS += """
.ini{display:flex;align-items:center;justify-content:center;font-weight:800;font-size:40px;color:#1e3a8a;background:#dbeafe}
.brand .ini{font-size:15px;width:38px;height:38px;border-radius:50%}
.contact .ini{font-size:28px}
.tabs{display:inline-flex;background:var(--card);border:1px solid var(--line);border-radius:14px;padding:4px;gap:4px;margin:0 0 14px}
.tabs button{padding:10px 20px;border-radius:10px;border:0;background:transparent;font-size:15px;font-weight:700;cursor:pointer;color:var(--mute)}
.tabs button.on{background:var(--acc);color:#fff}
.deal.rent{background:#7c3aed}
.sold{background:#fef3c7;border:1px solid #fcd34d;color:#92400e;border-radius:14px;padding:14px 16px;margin-top:18px;font-weight:600}
.pick-head{background:linear-gradient(135deg,#0f1b2d 0%,#1e3a8a 100%);color:#fff;padding:34px 0 30px}
.pick-head h1{margin:0 0 6px;font-size:30px}.pick-head p{margin:0;opacity:.85}
"""


def msg_buttons(cfg, num=None, socials=False):
    a = agent(cfg)
    text = urllib.parse.quote(f"Добрий день! Цікавить об'єкт №{num}" if num else "Добрий день!")
    b = []
    if a["phones"]:
        b.append(f'<a class="mbtn call" href="tel:+{digits(a["phones"][0])}">{icon("phone")} Зателефонувати</a>')
    if a.get("telegram"):
        tgu = str(a["telegram"]).lstrip("@").replace("https://t.me/", "")
        b.append(f'<a class="mbtn tg" href="https://t.me/{e(tgu)}?text={text}">{icon("tg")} Telegram</a>')
    if a.get("viber") and digits(a["viber"]):
        b.append(f'<a class="mbtn vb" href="viber://chat?number=%2B{digits(a["viber"])}">{icon("viber")} Viber</a>')
    if a.get("whatsapp") and digits(a["whatsapp"]):
        b.append(f'<a class="mbtn wa" href="https://wa.me/{digits(a["whatsapp"])}?text={text}">{icon("wa")} WhatsApp</a>')
    if socials:
        if a.get("facebook"):
            b.append(f'<a class="mbtn fb" href="{e(a["facebook"])}">{icon("fb")} Facebook</a>')
        if a.get("tiktok"):
            b.append(f'<a class="mbtn tt" href="{e(a["tiktok"])}">{icon("tt")} TikTok</a>')
    return '<div class="msg">' + "".join(b) + "</div>"


def contact_card(cfg, num=None, root=""):
    a = agent(cfg)
    phones = " · ".join(f'<a href="tel:+{digits(p)}">{e(nice_phone(p))}</a>' for p in a["phones"])
    sub = " · ".join(x for x in (a.get("title"), a.get("agency")) if x)
    return f"""<div class="contact">
{ava_html(a, "ava", root)}
<div><h3>{e(a["name"])}</h3><p>{e(sub)}</p><p>{phones}</p></div>
{msg_buttons(cfg, num)}
</div>"""


def page_shell(cfg, title, body, desc="", image="", root=""):
    a = agent(cfg)
    og = f'<meta property="og:image" content="{e(image)}">' if image else ""
    call = (f'<a class="call" href="tel:+{digits(a["phones"][0])}">{icon("phone", 16)} {e(nice_phone(a["phones"][0]))}</a>'
            if a["phones"] else "")
    return f"""<!doctype html><html lang="uk"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>{e(title)}</title><meta property="og:title" content="{e(title)}">
<meta property="og:description" content="{e(desc[:200])}">{og}
<style>{CSS}</style></head><body>
<header class="top"><div class="wrap">
<a class="brand" href="{root}index.html">{ava_html(a, "", root)}<span>{e(a["site_name"])}<small>{e(a["site_tagline"])}</small></span></a>
<nav class="nav"><a href="{root}index.html#about">Про мене</a><a href="{root}index.html#objects">Об'єкти</a><a href="{root}index.html#contact">Контакти</a></nav>
{call}
</div></header>
{body}
<footer>© {datetime.date.today().year} {e(a["site_name"])} · {e(a["name"])} · {e(a["site_tagline"])}</footer>
</body></html>"""


def card_chips(o):
    p = o.get("params") or {}
    out = []
    r = rooms_of(o)
    if r:
        out.append(f"{r} кімн.")
    for k, v in p.items():
        if "площ" in k.lower() and not re.search(r"кухн|жил", k, re.I):
            v = str(v)
            out.append(v if "м" in v else v + " м²")
            break
    fl, tot = floor_of(o), building_floors(o)
    if fl and tot:
        out.append(f"поверх {fl}/{tot}")
    elif fl:
        out.append(f"поверх {fl}")
    elif tot:
        out.append(f"будинок {tot} пов.")
    for k, v in p.items():
        if re.search(r"ремонт|стан", k, re.I):
            out.append(str(v))
            break
    return out


def area_of(o):
    for k, v in (o.get("params") or {}).items():
        if re.search(r"площ", k, re.I) and not re.search(r"кухн|жил", k, re.I):
            m = re.search(r"\d+(?:[.,]\d+)?", str(v))
            if m:
                return float(m.group(0).replace(",", "."))
    return None


def floor_of(o):
    for k, v in (o.get("params") or {}).items():
        if re.search(r"этаж|поверх", k, re.I) and not re.search(r"поверховість|этажность|этажей|поверхів", k, re.I):
            m = re.search(r"\d{1,2}", str(v))
            if m:
                return int(m.group(0))
    return None


def build_card(cfg, o):
    rent = is_rent(o)
    price = price_str(o, ua=True)
    imgs = "".join(f'<img src="{e(u)}" loading="lazy" referrerpolicy="no-referrer" alt="" onerror="this.style.visibility=&quot;hidden&quot;">'
                   for u in o.get("photos") or [])
    ua = {"Комнат": "Кімнат", "Площадь": "Площа", "Этаж": "Поверх"}
    params = "".join(f'<div class="pr"><span>{e(ua.get(k, k))}</span><b>{e(to_usd_text(v).replace(" из ", " з ") if not rent else str(v).replace(" из ", " з "))}</b></div>'
                     for k, v in (o.get("params") or {}).items())
    desc = hide_contacts(strip_signature(o.get("description") or ""))
    if not rent:
        desc = to_usd_text(desc)
    chips = "".join(f'<span class="chip">{e(c)}</span>' for c in card_chips(o))
    sold = ""
    if o.get("removed"):
        sold = (f'<div class="sold">Цей об\'єкт уже {"здано" if rent else "продано"}. '
                f'Зателефонуйте — підберу схожі варіанти.</div>')
    body = f"""<div class="wrap">
{sold}
{f'<div class="gal">{imgs}</div>' if imgs else ''}
<div class="obj">
<div>
 <div class="panel">
  <span class="big-no">Об'єкт №{o["num"]}</span> <span class="chip">{"Оренда" if rent else "Продаж"}</span>
  <h1 style="font-size:26px;line-height:1.25;margin:12px 0 6px">{e(o["title"])}</h1>
  {f'<div class="addr">{icon("pin", 16)} {e(o["address"])}</div>' if o.get("address") else ''}
  <div class="chips">{chips}</div>
  {f'<div class="params">{params}</div>' if params else ''}
 </div>
 {f'<div class="panel" style="margin-top:16px"><h2>Опис</h2><div class="desc">{e(desc)}</div></div>' if desc else ''}
</div>
<aside class="side panel">
 <div class="price">{e(price)}</div>
 <p class="note">Щоб домовитися про перегляд, зателефонуйте або напишіть і назвіть номер об'єкта <b>№{o["num"]}</b>.</p>
 {msg_buttons(cfg, o["num"])}
</aside>
</div>
<div id="contact">{contact_card(cfg, o["num"], root="../")}</div>
<p style="text-align:center"><a href="../index.html#objects">← Усі об'єкти</a></p>
</div>"""
    title = f'№{o["num"]} · {params_line(o) or o["title"]} · {price}'
    return page_shell(cfg, title, body, desc, (o.get("photos") or [""])[0], root="../")


def district_of(o):
    if o.get("district"):
        return o["district"]
    parts = [x.strip() for x in str(o.get("address") or "").split(",")]
    return parts[1] if len(parts) > 1 and parts[1] else ""


def public_items(objs):
    items = []
    for o in sorted(objs, key=lambda x: -x["num"]):
        p, unit = price_view(o)
        items.append({
            "n": o["num"], "t": o["title"][:90], "a": o.get("address", ""),
            "p": p, "u": unit, "dl": "r" if is_rent(o) else "s",
            "i": (o.get("photos") or [""])[0], "r": rooms_of(o), "c": card_chips(o),
            "f": building_floors(o), "s": area_of(o), "l": floor_of(o), "ds": district_of(o),
        })
    return items


# общий JS: карточка квартиры для сайта клиентов и подборки
CARD_JS = r"""
const fmt=v=>Number(v).toLocaleString('uk-UA');
const esc=s=>String(s||'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
function card(o,base){base=base||'';const pr=o.p?(fmt(o.p)+(o.u==='грн'?' грн/міс':' $')):'Ціна за запитом';
const pm=o.p&&o.s&&o.u==='$'?`<div class="note">${fmt(Math.round(o.p/o.s))} $/м²</div>`:'';
return `<a class="item" href="${base}o/${o.n}.html"><div class="ph">${o.i?`<img src="${esc(o.i)}" loading="lazy" referrerpolicy="no-referrer" alt="" onerror="this.style.visibility='hidden'">`:''}<span class="deal ${o.dl==='r'?'rent':''}">${o.dl==='r'?'Оренда':'Продаж'}</span><span class="no">№${o.n}</span></div><div class="ib"><div class="price">${pr}</div>${pm}<div class="ttl">${esc(o.t)}</div><div class="addr">${esc(o.a)}</div><div class="chips">${o.c.map(c=>`<span class="chip">${esc(c)}</span>`).join('')}</div></div></a>`}
"""

INDEX_JS = r"""
const $=id=>document.getElementById(id);let lim=24;const R=new Set();let DL='s';
const F=['mn','mx','sn','sx','ln','lx','fb','ds','q','so'],C=['nf','nl'];
const num=id=>+$(id).value||0;
(()=>{const v=[...new Set(D.map(o=>o.ds).filter(Boolean))].sort();if(v.length<2){$('dsl').style.display='none';}
 v.forEach(x=>{const o=document.createElement('option');o.value=o.textContent=x;$('ds').appendChild(o);});})();
const hasS=D.some(o=>o.dl==='s'),hasR=D.some(o=>o.dl==='r');
if(!(hasS&&hasR))$('tabs').style.display='none';if(!hasS)DL='r';
function setDL(v){DL=v;document.querySelectorAll('#tabs button').forEach(b=>b.classList.toggle('on',b.dataset.dl===v));$('pl').firstChild.textContent=v==='r'?'Ціна, грн/міс':'Ціна, $';}
function save(){const p=new URLSearchParams();if(hasS&&hasR&&DL==='r')p.set('dl','r');F.forEach(k=>{if($(k).value&&!(k==='so'&&$(k).value==='new'))p.set(k,$(k).value)});C.forEach(k=>{if($(k).checked)p.set(k,1)});if(R.size)p.set('r',[...R].join(','));history.replaceState(null,'',p.toString()?'#'+p:location.pathname);}
function load(){const p=new URLSearchParams(location.hash.slice(1));if(p.get('dl')==='r'&&hasR)DL='r';F.forEach(k=>{if(p.get(k))$(k).value=p.get(k)});C.forEach(k=>{$(k).checked=!!p.get(k)});(p.get('r')||'').split(',').filter(Boolean).forEach(r=>R.add(r));document.querySelectorAll('#rooms button').forEach(b=>b.classList.toggle('on',R.has(b.dataset.r)));setDL(DL);}
function draw(){const mn=num('mn'),mx=num('mx'),sn=num('sn'),sx=num('sx'),ln=num('ln'),lx=num('lx'),fb=num('fb'),ds=$('ds').value,s=$('q').value.trim().toLowerCase(),nf=$('nf').checked,nl=$('nl').checked;
let L=D.filter(o=>o.dl===DL&&(!ds||o.ds===ds)&&(!R.size||[...R].some(r=>r==='4'?+o.r>=4:o.r===r))
 &&(!mn||(o.p&&o.p>=mn))&&(!mx||(o.p&&o.p<=mx))&&(!sn||(o.s&&o.s>=sn))&&(!sx||(o.s&&o.s<=sx))
 &&(!ln||(o.l&&o.l>=ln))&&(!lx||(o.l&&o.l<=lx))&&(!fb||(o.f&&o.f>=fb))&&(!nf||(o.l&&o.l>1))&&(!nl||(o.l&&o.f&&o.l<o.f))
 &&(!s||(('№'+o.n+' '+o.n+' '+o.t+' '+o.a+' '+o.c.join(' ')).toLowerCase().includes(s))));
const so=$('so').value,big=1e12,pm=o=>o.p&&o.s?o.p/o.s:big;
L.sort({new:(a,b)=>b.n-a.n,pa:(a,b)=>(a.p||big)-(b.p||big),pd:(a,b)=>(b.p||0)-(a.p||0),m2:(a,b)=>pm(a)-pm(b),sd:(a,b)=>(b.s||0)-(a.s||0),sa:(a,b)=>(a.s||big)-(b.s||big)}[so]);
$('cnt').textContent=L.length+' з '+D.filter(o=>o.dl===DL).length;
$('g').innerHTML=L.slice(0,lim).map(o=>card(o)).join('')||'<p class="note">Нічого не знайдено — спробуйте змінити фільтри</p>';
$('more').style.display=L.length>lim?'inline-block':'none';save();}
F.concat(C).forEach(x=>$(x).addEventListener('input',()=>{lim=24;draw();}));
document.querySelectorAll('#rooms button').forEach(b=>b.onclick=()=>{const r=b.dataset.r;R.has(r)?R.delete(r):R.add(r);b.classList.toggle('on');lim=24;draw();});
document.querySelectorAll('#tabs button').forEach(b=>b.onclick=()=>{setDL(b.dataset.dl);$('mn').value='';$('mx').value='';lim=24;draw();});
$('rs').onclick=()=>{F.forEach(k=>$(k).value=k==='so'?'new':'');C.forEach(k=>$(k).checked=false);R.clear();document.querySelectorAll('#rooms button').forEach(b=>b.classList.remove('on'));lim=24;draw();};
$('more').onclick=()=>{lim+=24;draw();};load();draw();
"""


def build_index(cfg, objs):
    a = agent(cfg)
    data = json.dumps(public_items(objs), ensure_ascii=False).replace("</", "<\\/")
    tags = "".join(f'<span class="tag">{e(t)}</span>' for t in a["specialization"])
    svcs = "".join(f'<div class="svc">{icon("check")}<span>{e(s)}</span></div>' for s in a["services"])
    stats = []
    if a.get("years"):
        stats.append(f'<div class="stat"><b>{e(a["years"])}</b><span>Років досвіду</span></div>')
    if a.get("deals"):
        stats.append(f'<div class="stat"><b>{e(a["deals"])}</b><span>Успішних угод</span></div>')
    stats.append(f'<div class="stat"><b>{len(objs)}</b><span>Об\'єктів зараз</span></div>')
    meta = "".join(f"<span>{x}</span>" for x in (
        f'{icon("pin", 16)} {e(a["city"])}' if a.get("city") else "", e(a.get("agency") or "")) if x)
    body = f"""<div class="hero"><div class="wrap">
<div class="sitename">{e(a["site_name"])} · {e(a["site_tagline"])}</div>
<div class="prof">
 {ava_html(a)}
 <div>
  <h1>{e(a["name"])}</h1>
  <div class="role">{e(a["title"])}</div>
  <span class="badge-on">Активна</span>
  <div class="meta">{meta}</div>
 </div>
</div></div></div>
<div class="wrap">
<div class="stats" style="grid-template-columns:repeat({len(stats)},1fr)">{"".join(stats)}</div>
{f'<section id="about"><h2>Спеціалізація</h2><div class="tags">{tags}</div></section>' if tags else '<div id="about"></div>'}
{f'<section><h2>Послуги</h2><div class="services">{svcs}</div></section>' if svcs else ''}
<section><h2>Зв'язатися</h2>{msg_buttons(cfg, socials=True)}</section>
<section id="objects"><h2>Актуальні об'єкти <span class="note" id="cnt"></span></h2>
<div class="tabs" id="tabs"><button data-dl="s" class="on">Продаж</button><button data-dl="r">Оренда</button></div>
<div class="fbox">
 <div class="rooms" id="rooms"><b>Кімнат:</b><button data-r="1">1</button><button data-r="2">2</button><button data-r="3">3</button><button data-r="4">4+</button></div>
 <div class="frow">
  <label id="pl">Ціна, $<span><input id="mn" type="number" inputmode="numeric" placeholder="від"><input id="mx" type="number" inputmode="numeric" placeholder="до"></span></label>
  <label>Площа, м²<span><input id="sn" type="number" inputmode="numeric" placeholder="від"><input id="sx" type="number" inputmode="numeric" placeholder="до"></span></label>
  <label>Поверх<span><input id="ln" type="number" inputmode="numeric" placeholder="від"><input id="lx" type="number" inputmode="numeric" placeholder="до"></span></label>
  <label>Поверховість<span><select id="fb"><option value="">будь-яка</option><option value="9">від 9</option><option value="12">від 12</option><option value="16">від 16</option></select></span></label>
 </div>
 <div class="frow">
  <label id="dsl">Район<span><select id="ds"><option value="">усі райони</option></select></span></label>
  <label class="ck"><input type="checkbox" id="nf"> Не перший</label>
  <label class="ck"><input type="checkbox" id="nl"> Не останній</label>
  <input id="q" class="qq" placeholder="Пошук: №, вулиця, ЖК, ремонт…">
  <select id="so"><option value="new">Спочатку нові</option><option value="pa">Дешевші</option><option value="pd">Дорожчі</option><option value="m2">Дешевше за м²</option><option value="sd">Більша площа</option><option value="sa">Менша площа</option></select>
  <button id="rs" class="rs">Скинути</button>
 </div>
</div>
<div class="grid" id="g"></div>
<p style="text-align:center"><button id="more" class="rs" style="display:none">Показати ще</button></p>
</section>
<div id="contact">{contact_card(cfg)}</div>
</div>
<script>const D=__DATA__;__CARD__ __INDEX__</script>"""
    body = body.replace("__DATA__", data).replace("__CARD__", CARD_JS).replace("__INDEX__", INDEX_JS)
    return page_shell(cfg, f'{a["site_name"]} — {a["site_tagline"]}', body,
                      f'{a["title"]} {a["name"]}. Актуальні квартири.', avatar_src(a))


PICK_JS = r"""
const p=new URLSearchParams(location.hash.slice(1));
const ids=(p.get('ids')||'').split(',').map(x=>+x).filter(Boolean);const who=(p.get('n')||'').trim();
document.getElementById('ttl').textContent=who?(who+', підбірка квартир для вас'):'Підбірка квартир для вас';
const L=ids.map(n=>D.find(o=>o.n===n)).filter(Boolean);
const w=n=>(n%10===1&&n%100!==11)?"об'єкт":(n%10>=2&&n%10<=4&&(n%100<10||n%100>=20))?"об'єкти":"об'єктів";
document.getElementById('sub').textContent=L.length?('Обрано '+L.length+' '+w(L.length)):'';
document.getElementById('g').innerHTML=L.map(o=>card(o)).join('')||'<p class="note">Ці об\'єкти вже продані або здані. Зателефонуйте — підберу нові варіанти.</p>';
if(L.length&&L.length<ids.length)document.getElementById('miss').style.display='block';
"""


def build_podborka(cfg, objs):
    a = agent(cfg)
    data = json.dumps(public_items(objs), ensure_ascii=False).replace("</", "<\\/")
    body = f"""<div class="pick-head"><div class="wrap"><h1 id="ttl">Підбірка квартир</h1><p id="sub"></p></div></div>
<div class="wrap" style="padding-top:22px">
<p class="note">Щоб домовитися про перегляд, назвіть номер об'єкта.</p>
<div class="grid" id="g"></div>
<p class="note" id="miss" style="display:none">Частину об'єктів з підбірки вже продано або здано.</p>
<div id="contact">{contact_card(cfg)}</div>
<p style="text-align:center"><a href="index.html#objects">Усі об'єкти →</a></p>
</div>
<script>const D=__DATA__;__CARD__ __PICK__</script>"""
    body = body.replace("__DATA__", data).replace("__CARD__", CARD_JS).replace("__PICK__", PICK_JS)
    return page_shell(cfg, f'Підбірка · {a["site_name"]}', body, "Квартири, підібрані для вас", avatar_src(a))


def build_site(cfg, db):
    (DOCS / "o").mkdir(parents=True, exist_ok=True)
    (DOCS / ".nojekyll").write_text("")
    a = agent(cfg)
    av = (a.get("avatar") or "").strip()
    if av and not av.startswith("http") and (ROOT / av).exists():  # своё фото, загруженное в хранилище
        import shutil
        shutil.copyfile(ROOT / av, DOCS / pathlib.Path(av).name)
    shown = [o for o in db["objects"].values() if floor_ok(cfg, o)]
    active = [o for o in shown if not o.get("removed")]
    keep = {f'{o["num"]}.html' for o in shown}
    for f in (DOCS / "o").glob("*.html"):  # убираем страницы отфильтрованных объявлений
        if f.name not in keep:
            f.unlink()
    for o in shown:  # у проданных страница остаётся, но с пометкой «продано»
        (DOCS / "o" / f'{o["num"]}.html').write_text(build_card(cfg, o), "utf-8")
    (DOCS / "index.html").write_text(build_index(cfg, active), "utf-8")
    (DOCS / "podborka.html").write_text(build_podborka(cfg, active), "utf-8")
    log(f"Сайт: {len(active)} активных, {len(shown) - len(active)} снятых")


def site_url(cfg):
    if cfg.get("site_url"):
        return cfg["site_url"].rstrip("/")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" in repo:
        owner, name = repo.split("/", 1)
        if name.lower() == f"{owner.lower()}.github.io":
            return f"https://{owner.lower()}.github.io"
        return f"https://{owner.lower()}.github.io/{name}"
    return "https://ВАШ-ЛОГИН.github.io/kvartiry"


# ---------------------------------------------------------- шифрование
# База и закрытая страница мамы шифруются паролем ADMIN_PASSWORD (секрет на GitHub).
# Схема: PBKDF2-SHA256 -> ключ; поток HMAC-SHA256(ключ, nonce||счётчик) XOR данные (gzip); HMAC-подпись.
# То же самое умеет расшифровать браузер (WebCrypto), поэтому сервер не нужен.

import base64
import hashlib
import hmac
import secrets

ENC_ITER = 150000
DB_ENC = ROOT / "data" / "db.enc.json"


def _b64(b):
    return base64.b64encode(b).decode()


def _keys(password, salt, iters):
    key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iters, 32)
    return hmac.new(key, b"enc", hashlib.sha256).digest(), hmac.new(key, b"mac", hashlib.sha256).digest()


def _xor_stream(ek, nonce, data):
    ks = bytearray()
    i = 0
    while len(ks) < len(data):
        ks += hmac.new(ek, nonce + i.to_bytes(4, "big"), hashlib.sha256).digest()
        i += 1
    if not data:
        return b""
    return (int.from_bytes(data, "big") ^ int.from_bytes(bytes(ks[:len(data)]), "big")).to_bytes(len(data), "big")


def encrypt_json(obj, password):
    plain = json.dumps(obj, ensure_ascii=False, sort_keys=True).encode()
    raw = gzip.compress(plain, mtime=0)
    salt, nonce = secrets.token_bytes(16), secrets.token_bytes(16)
    ek, mk = _keys(password, salt, ENC_ITER)
    ct = _xor_stream(ek, nonce, raw)
    tag = hmac.new(mk, nonce + ct, hashlib.sha256).digest()
    h = hmac.new(password.encode(), plain, hashlib.sha256).hexdigest()
    return {"v": 1, "iter": ENC_ITER, "salt": _b64(salt), "nonce": _b64(nonce),
            "ct": _b64(ct), "tag": _b64(tag), "h": h}


def decrypt_json(blob, password):
    salt, nonce = base64.b64decode(blob["salt"]), base64.b64decode(blob["nonce"])
    ct, tag = base64.b64decode(blob["ct"]), base64.b64decode(blob["tag"])
    ek, mk = _keys(password, salt, int(blob.get("iter", ENC_ITER)))
    if not hmac.compare_digest(hmac.new(mk, nonce + ct, hashlib.sha256).digest(), tag):
        raise ValueError("неверный пароль")
    return json.loads(gzip.decompress(_xor_stream(ek, nonce, ct)))


def write_encrypted(path, obj, password):
    """Пишет файл, только если содержимое изменилось (чтобы не было лишних коммитов)."""
    path = pathlib.Path(path)
    plain = json.dumps(obj, ensure_ascii=False, sort_keys=True).encode()
    h = hmac.new(password.encode(), plain, hashlib.sha256).hexdigest()
    old = load_json(path, {}) if path.exists() else {}
    if old.get("h") == h:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(encrypt_json(obj, password)), "utf-8")


def admin_pw():
    return (os.environ.get("ADMIN_PASSWORD") or "").strip()


def load_db():
    default = {"next_num": 1, "objects": {}, "warned": ""}
    pw = admin_pw()
    if pw and DB_ENC.exists():
        try:
            return decrypt_json(load_json(DB_ENC, {}), pw)
        except Exception as ex:  # noqa
            sys.exit(f"Не удалось расшифровать базу ({ex}). Пароль ADMIN_PASSWORD меняли? Верните старый.")
    if DB_ENC.exists() and not pw:
        sys.exit("База зашифрована, но нет секрета ADMIN_PASSWORD")
    return load_json(DATA_FILE, default)


def save_db(db):
    pw = admin_pw()
    if pw:
        write_encrypted(DB_ENC, db, pw)
        if DATA_FILE.exists():  # убираем старую открытую базу
            DATA_FILE.unlink()
    else:
        save_json(DATA_FILE, db)


# ------------------------------------------------------- закрытая База мамы

def build_admin(cfg, db, base):
    pw = admin_pw()
    page = DOCS / "baza.html"
    data_file = DOCS / "baza.dat"
    if not pw:
        for f in (page, data_file):
            if f.exists():
                f.unlink()
        return
    items = []
    for o in db["objects"].values():
        if not floor_ok(cfg, o):
            continue
        p, unit = price_view(o)
        items.append({
            "n": o["num"], "t": o["title"], "a": o.get("address", ""), "p": p, "un": unit,
            "dl": "r" if is_rent(o) else "s",
            "i": (o.get("photos") or [""])[0], "r": rooms_of(o), "c": card_chips(o),
            "f": building_floors(o), "s": area_of(o), "l": floor_of(o),
            "d": o.get("added", ""), "cr": o.get("created", ""), "url": o.get("url", ""),
            "src": o.get("source_name", ""), "k": o.get("seller_kind") or "", "w": o.get("seller_why", ""),
            "ph": o.get("seller_phone") or "", "sn": o.get("seller_name", ""),
            "rm": o.get("removed") or "", "hs": o.get("price_history") or [], "ds": district_of(o),
            "cl": f'{base}/o/{o["num"]}.html',
        })
    items.sort(key=lambda x: -x["n"])
    write_encrypted(data_file, items, pw)
    a = agent(cfg)
    html_page = ADMIN_HTML.replace("__CSS__", CSS).replace("__NAME__", e(a["name"])) \
        .replace("__BASE__", base)
    page.write_text(html_page, "utf-8")
    log(f"Закрытая база: {len(items)} объектов (зашифровано)")


ADMIN_HTML = r"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><meta name="referrer" content="no-referrer">
<title>База · __NAME__</title>
<style>__CSS__
.lock{max-width:380px;margin:12vh auto;background:#fff;border-radius:20px;padding:28px;box-shadow:0 10px 40px rgba(15,27,45,.1);text-align:center}
.lock input{width:100%;padding:13px;border-radius:12px;border:1px solid var(--line);font-size:16px;margin:14px 0}
.lock button{padding:12px 18px;border-radius:12px;border:0;background:var(--acc);color:#fff;font-weight:700;font-size:15px;cursor:pointer}
.err{color:#dc2626;font-size:14px;min-height:20px}
.bar{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:18px 0 12px}
.bar h1{margin:0;font-size:24px;margin-right:auto}
.kd{display:inline-flex;gap:4px;align-items:center;font-size:12px;font-weight:700;padding:3px 8px;border-radius:8px}
.kd.owner{background:#dcfce7;color:#166534}.kd.agent{background:#fee2e2;color:#991b1b}.kd.none{background:#f1f5f9;color:#475569}
.kd.rm{background:#fef3c7;color:#92400e}.kd.down{background:#dcfce7;color:#166534}.kd.up{background:#fee2e2;color:#991b1b}
.acts{display:flex;gap:6px;flex-wrap:wrap;margin-top:12px}
.acts a,.acts button{flex:1 1 auto;text-align:center;padding:9px 10px;border-radius:10px;border:1px solid var(--line);background:#fff;font-size:14px;font-weight:600;cursor:pointer;color:var(--ink)}
.acts .pri{background:var(--acc);border-color:var(--acc);color:#fff}
.acts a:last-child{flex:0 0 46px}
.item{cursor:default}.item:hover{transform:none}.item.isrm{opacity:.6}
.item.sel{outline:3px solid var(--acc);outline-offset:-3px}
.pick{position:absolute;left:12px;bottom:12px;background:#fff;border-radius:10px;padding:6px 10px;font-weight:700;font-size:13px;display:flex;gap:6px;align-items:center;cursor:pointer;box-shadow:0 2px 10px rgba(0,0,0,.15)}
.pick input{width:18px;height:18px;margin:0}
.when{font-size:12px;color:var(--mute);margin-top:6px}.fresh{color:#16a34a;font-weight:700}
.toast{position:fixed;left:50%;bottom:90px;transform:translateX(-50%);background:#0f1b2d;color:#fff;padding:12px 18px;border-radius:12px;font-weight:600;display:none;z-index:60}
.selbar{position:fixed;left:0;right:0;bottom:0;background:#0f1b2d;color:#fff;padding:12px 16px;display:none;z-index:50;box-shadow:0 -6px 30px rgba(0,0,0,.2)}
.selbar .wrap{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.selbar input{padding:10px 12px;border-radius:10px;border:0;font-size:15px;flex:1 1 160px;min-width:0}
.selbar button{padding:10px 14px;border-radius:10px;border:0;font-weight:700;font-size:14px;cursor:pointer}
.selbar .go{background:#22c55e;color:#fff}.selbar .cl{background:#334155;color:#fff}
</style></head><body>
<div id="login" class="lock">
 <h2 style="display:block">🔒 База квартир</h2>
 <p class="note">Только для __NAME__. Введите пароль.</p>
 <input id="pw" type="password" placeholder="Пароль" autocomplete="current-password">
 <div class="err" id="err"></div>
 <button id="go">Войти</button>
</div>
<div id="app" style="display:none"><div class="wrap" style="padding-bottom:90px">
 <div class="bar"><h1>База квартир <span class="note" id="cnt"></span></h1>
  <a class="rs" href="index.html" target="_blank">Сайт для клиентов ↗</a>
  <button class="rs" id="out">Выйти</button></div>
 <div class="tabs" id="tabs"><button data-dl="" class="on">Все</button><button data-dl="s">Продажа</button><button data-dl="r">Аренда</button></div>
 <div class="fbox">
  <div class="rooms" id="rooms"><b>Комнат:</b><button data-r="1">1</button><button data-r="2">2</button><button data-r="3">3</button><button data-r="4">4+</button></div>
  <div class="frow">
   <label id="pl">Цена<span><input id="mn" type="number" inputmode="numeric" placeholder="от"><input id="mx" type="number" inputmode="numeric" placeholder="до"></span></label>
   <label>Площадь, м²<span><input id="sn" type="number" inputmode="numeric" placeholder="от"><input id="sx" type="number" inputmode="numeric" placeholder="до"></span></label>
   <label>Этаж<span><input id="ln" type="number" inputmode="numeric" placeholder="от"><input id="lx" type="number" inputmode="numeric" placeholder="до"></span></label>
   <label>Этажность<span><select id="fb"><option value="">любая</option><option value="9">от 9</option><option value="12">от 12</option><option value="16">от 16</option></select></span></label>
  </div>
  <div class="frow">
   <label>Кто продаёт<span><select id="kk"><option value="">все</option><option value="owner">👤 владелец</option><option value="agent">🏢 риелтор</option><option value="none">❔ не указано</option></select></span></label>
   <label>Источник<span><select id="sr"><option value="">все</option></select></span></label>
   <label>Добавлено<span><select id="pd"><option value="">за всё время</option><option value="1">последний час</option><option value="24">за сутки</option><option value="72">за 3 дня</option><option value="168">за неделю</option></select></span></label>
   <label>Район<span><select id="ds"><option value="">все районы</option></select></span></label>
   <label>Статус<span><select id="st"><option value="">актуальные</option><option value="down">📉 цена снижена</option><option value="rm">❌ снятые</option><option value="all">все</option></select></span></label>
  </div>
  <div class="frow">
   <label class="ck"><input type="checkbox" id="nf"> Не первый</label>
   <label class="ck"><input type="checkbox" id="nl"> Не последний</label>
   <input id="q" class="qq" placeholder="Поиск: №, улица, ЖК, телефон…">
   <select id="so"><option value="new">Сначала новые</option><option value="pa">Дешевле</option><option value="pd">Дороже</option><option value="m2">Дешевле за м²</option><option value="sd">Больше площадь</option><option value="sa">Меньше площадь</option></select>
   <button id="rs" class="rs">Сбросить</button>
  </div>
 </div>
 <p class="note">☑️ Отметьте квартиры галочкой «В подборку» — внизу появится кнопка, чтобы отправить их клиенту одной ссылкой.</p>
 <div class="grid" id="g"></div>
 <p style="text-align:center"><button id="more" class="rs" style="display:none">Показать ещё</button></p>
</div></div>
<div class="selbar" id="selbar"><div class="wrap">
 <b id="selc"></b>
 <input id="who" placeholder="Имя клиента (необязательно)">
 <button class="go" id="mk">📋 Скопировать ссылку на подборку</button>
 <button class="cl" id="clr">Очистить</button>
</div></div>
<div class="toast" id="toast"></div>
<script>
const BASE='__BASE__';
const $=id=>document.getElementById(id);let D=[],lim=30,DL='';const R=new Set();
const F=['mn','mx','sn','sx','ln','lx','fb','kk','sr','pd','ds','st','q','so'],C=['nf','nl'];
const fmt=v=>Number(v).toLocaleString('ru-RU');
const esc=s=>String(s||'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const num=id=>+$(id).value||0;
const st={get:k=>{try{return localStorage.getItem(k)}catch(e){return null}},set:(k,v)=>{try{localStorage.setItem(k,v)}catch(e){}},del:k=>{try{localStorage.removeItem(k)}catch(e){}}};
let SEL=new Set(JSON.parse(st.get('kvsel')||'[]'));
function toast(t){const e=$('toast');e.textContent=t;e.style.display='block';clearTimeout(e._t);e._t=setTimeout(()=>e.style.display='none',2000);}
async function copy(t,msg){try{await navigator.clipboard.writeText(t);toast(msg)}catch(e){prompt('Скопируйте ссылку:',t)}}
const b64=s=>Uint8Array.from(atob(s),c=>c.charCodeAt(0));
async function hk(raw){return crypto.subtle.importKey('raw',raw,{name:'HMAC',hash:'SHA-256'},false,['sign'])}
async function decrypt(blob,pw){
 const enc=new TextEncoder();
 const base=await crypto.subtle.importKey('raw',enc.encode(pw),'PBKDF2',false,['deriveBits']);
 const kb=await crypto.subtle.deriveBits({name:'PBKDF2',salt:b64(blob.salt),iterations:blob.iter,hash:'SHA-256'},base,256);
 const k=await hk(kb);
 const ek=await hk(await crypto.subtle.sign('HMAC',k,enc.encode('enc')));
 const mk=await hk(await crypto.subtle.sign('HMAC',k,enc.encode('mac')));
 const nonce=b64(blob.nonce),ct=b64(blob.ct),tag=new Uint8Array(b64(blob.tag));
 const nc=new Uint8Array(nonce.length+ct.length);nc.set(nonce);nc.set(ct,nonce.length);
 const t2=new Uint8Array(await crypto.subtle.sign('HMAC',mk,nc));
 if(t2.length!==tag.length||t2.some((x,i)=>x!==tag[i]))throw new Error('bad');
 const n=Math.ceil(ct.length/32),out=new Uint8Array(ct.length);
 for(let s=0;s<n;s+=2048){const ps=[];for(let i=s;i<Math.min(n,s+2048);i++){const m=new Uint8Array(nonce.length+4);m.set(nonce);new DataView(m.buffer).setUint32(nonce.length,i);ps.push(crypto.subtle.sign('HMAC',ek,m))}
  const ks=await Promise.all(ps);ks.forEach((b,j)=>{const a=new Uint8Array(b),o=(s+j)*32;for(let x=0;x<32&&o+x<ct.length;x++)out[o+x]=ct[o+x]^a[x]})}
 const txt=await new Response(new Blob([out]).stream().pipeThrough(new DecompressionStream('gzip'))).text();
 return JSON.parse(txt);
}
async function open(pw){
 $('err').textContent='Открываю…';
 try{const r=await fetch('baza.dat?'+Date.now(),{cache:'no-store'});const blob=await r.json();D=await decrypt(blob,pw);}
 catch(e){$('err').textContent=e.message==='bad'?'Неверный пароль':'Не удалось открыть базу';st.del('kvpw');return}
 st.set('kvpw',pw);$('login').style.display='none';$('app').style.display='block';init();
}
function ago(iso){if(!iso)return'';const m=Math.round((Date.now()-Date.parse(iso))/60000);if(isNaN(m))return'';return m<60?m+' мин назад':m<2880?Math.round(m/60)+' ч назад':Math.round(m/1440)+' дн назад'}
function fill(id,vals){const s=$(id);[...new Set(vals.filter(Boolean))].sort().forEach(v=>{const o=document.createElement('option');o.value=o.textContent=v;s.appendChild(o)});}
function setDL(v){DL=v;document.querySelectorAll('#tabs button').forEach(b=>b.classList.toggle('on',b.dataset.dl===v));$('pl').firstChild.textContent=v==='r'?'Цена, грн/мес':v==='s'?'Цена, $':'Цена';}
function save(){const p=new URLSearchParams();if(DL)p.set('dl',DL);F.forEach(k=>{if($(k).value&&!(k==='so'&&$(k).value==='new'))p.set(k,$(k).value)});C.forEach(k=>{if($(k).checked)p.set(k,1)});if(R.size)p.set('r',[...R].join(','));history.replaceState(null,'',p.toString()?'#'+p:location.pathname);}
function load(){const p=new URLSearchParams(location.hash.slice(1));setDL(p.get('dl')||'');F.forEach(k=>{if(p.get(k))$(k).value=p.get(k)});C.forEach(k=>{$(k).checked=!!p.get(k)});(p.get('r')||'').split(',').filter(Boolean).forEach(r=>R.add(r));document.querySelectorAll('#rooms button').forEach(b=>b.classList.toggle('on',R.has(b.dataset.r)));}
const KD={owner:'<span class="kd owner">👤 Владелец</span>',agent:'<span class="kd agent">🏢 Риелтор</span>','':'<span class="kd none">❔ не указано</span>'};
const unit=o=>o.un==='грн'?' грн/мес':' $';
function hist(o){if(!o.hs||!o.hs.length)return'';const first=o.hs[0][1];if(!o.p||!first)return'';const d=Math.round((o.p-first)/first*100);
 return d<0?`<span class="kd down">📉 было ${fmt(first)}${unit(o)} (${d}%)</span>`:d>0?`<span class="kd up">📈 было ${fmt(first)}${unit(o)} (+${d}%)</span>`:''}
function card(o){const pm=o.p&&o.s&&o.un==='$'?fmt(Math.round(o.p/o.s))+' $/м²':'';const fresh=o.cr&&(Date.now()-Date.parse(o.cr))<7200000;
return `<div class="item ${o.rm?'isrm':''} ${SEL.has(o.n)?'sel':''}"><div class="ph">${o.i?`<img src="${esc(o.i)}" loading="lazy" referrerpolicy="no-referrer" alt="" onerror="this.style.visibility='hidden'">`:''}<span class="deal ${o.dl==='r'?'rent':''}">${o.dl==='r'?'Аренда':'Продажа'} · ${esc(o.src)}</span><span class="no">#к${o.n}</span>
${o.rm?'':`<label class="pick"><input type="checkbox" data-sel="${o.n}" ${SEL.has(o.n)?'checked':''}> В подборку</label>`}</div>
<div class="ib"><div class="price">${o.p?fmt(o.p)+unit(o):'Цена ?'}</div>${pm?`<div class="note">${pm}</div>`:''}
<div class="ttl">${esc(o.t)}</div><div class="addr">${esc(o.a)}</div>
<div class="chips">${o.c.map(c=>`<span class="chip">${esc(c)}</span>`).join('')}</div>
<div style="margin-top:8px;display:flex;gap:6px;flex-wrap:wrap;align-items:center">${o.rm?`<span class="kd rm">❌ снято ${ago(o.rm)}</span>`:''}${hist(o)}${KD[o.k]||KD['']} ${o.w?`<span class="note">${esc(o.w)}</span>`:''}</div>
<div class="when">${o.cr?`<span class="${fresh?'fresh':''}">${fresh?'🆕 ':''}Опубликовано ${ago(o.cr)}</span> · `:''}в базе ${ago(o.d)}</div>
${o.ph?`<div style="margin-top:6px">☎️ <a href="tel:${esc(o.ph)}"><b>${esc(o.ph)}</b></a> ${esc(o.sn)}</div>`:o.sn?`<div class="note" style="margin-top:6px">Продавец: ${esc(o.sn)}</div>`:''}
<div class="acts"><a class="pri" href="${esc(o.url)}" target="_blank" rel="noreferrer">Оригинал ↗</a><button data-cl="${esc(o.cl)}">📋 Ссылка клиенту</button><a href="${esc(o.cl)}" target="_blank">👁</a></div></div></div>`}
function selbar(){const n=SEL.size;$('selbar').style.display=n?'block':'none';$('selc').textContent='В подборке: '+n;st.set('kvsel',JSON.stringify([...SEL]));}
function draw(){const mn=num('mn'),mx=num('mx'),sn=num('sn'),sx=num('sx'),ln=num('ln'),lx=num('lx'),fb=num('fb'),kk=$('kk').value,sr=$('sr').value,pd=num('pd'),dsv=$('ds').value,stt=$('st').value,s=$('q').value.trim().toLowerCase(),nf=$('nf').checked,nl=$('nl').checked,now=Date.now();
let L=D.filter(o=>(!DL||o.dl===DL)&&(!dsv||o.ds===dsv)&&(!R.size||[...R].some(r=>r==='4'?+o.r>=4:o.r===r))
 &&(stt==='all'||(stt==='rm'?o.rm:stt==='down'?(!o.rm&&o.hs&&o.hs.length&&o.p<o.hs[0][1]):!o.rm))
 &&(!mn||(o.p&&o.p>=mn))&&(!mx||(o.p&&o.p<=mx))&&(!sn||(o.s&&o.s>=sn))&&(!sx||(o.s&&o.s<=sx))
 &&(!ln||(o.l&&o.l>=ln))&&(!lx||(o.l&&o.l<=lx))&&(!fb||(o.f&&o.f>=fb))&&(!nf||(o.l&&o.l>1))&&(!nl||(o.l&&o.f&&o.l<o.f))
 &&(!kk||(kk==='none'?!o.k:o.k===kk))&&(!sr||o.src===sr)&&(!pd||(now-Date.parse(o.d))<=pd*3600000)
 &&(!s||(('#к'+o.n+' к'+o.n+' '+o.n+' '+o.t+' '+o.a+' '+o.c.join(' ')+' '+o.ph+' '+o.sn).toLowerCase().includes(s))));
const so=$('so').value,big=1e12,pm=o=>o.p&&o.s?o.p/o.s:big;
L.sort({new:(a,b)=>b.n-a.n,pa:(a,b)=>(a.p||big)-(b.p||big),pd:(a,b)=>(b.p||0)-(a.p||0),m2:(a,b)=>pm(a)-pm(b),sd:(a,b)=>(b.s||0)-(a.s||0),sa:(a,b)=>(a.s||big)-(b.s||big)}[so]);
$('cnt').textContent=L.length+' из '+D.length;
$('g').innerHTML=L.slice(0,lim).map(card).join('')||'<p class="note">Ничего не найдено</p>';
$('more').style.display=L.length>lim?'inline-block':'none';save();selbar();}
function init(){fill('sr',D.map(o=>o.src));fill('ds',D.map(o=>o.ds));load();
 const alive=new Set(D.filter(o=>!o.rm).map(o=>o.n));SEL=new Set([...SEL].filter(n=>alive.has(n)));
 F.concat(C).forEach(x=>$(x).addEventListener('input',()=>{lim=30;draw()}));
 document.querySelectorAll('#rooms button').forEach(b=>b.onclick=()=>{const r=b.dataset.r;R.has(r)?R.delete(r):R.add(r);b.classList.toggle('on');lim=30;draw()});
 document.querySelectorAll('#tabs button').forEach(b=>b.onclick=()=>{setDL(b.dataset.dl);$('mn').value='';$('mx').value='';lim=30;draw()});
 $('rs').onclick=()=>{F.forEach(k=>$(k).value=k==='so'?'new':'');C.forEach(k=>$(k).checked=false);R.clear();setDL('');document.querySelectorAll('#rooms button').forEach(b=>b.classList.remove('on'));lim=30;draw()};
 $('more').onclick=()=>{lim+=30;draw()};
 $('g').addEventListener('click',ev=>{const b=ev.target.closest('[data-cl]');if(b)copy(b.dataset.cl,'Ссылка для клиента скопирована')});
 $('g').addEventListener('change',ev=>{const c=ev.target.closest('[data-sel]');if(!c)return;const n=+c.dataset.sel;c.checked?SEL.add(n):SEL.delete(n);c.closest('.item').classList.toggle('sel',c.checked);selbar()});
 $('mk').onclick=()=>{const p=new URLSearchParams();p.set('ids',[...SEL].join(','));const w=$('who').value.trim();if(w)p.set('n',w);
  copy(new URL('podborka.html#'+p.toString().replace(/%2C/g,','),location.href).href,'Ссылка на подборку скопирована — отправьте клиенту')};
 $('clr').onclick=()=>{SEL.clear();$('who').value='';draw()};
 $('out').onclick=()=>{st.del('kvpw');location.reload()};draw();}
$('go').onclick=()=>open($('pw').value);$('pw').addEventListener('keydown',e=>{if(e.key==='Enter')open($('pw').value)});
const saved=st.get('kvpw');if(saved)open(saved);
</script></body></html>"""


# ---------------------------------------------------------------- главное

def signature(o):
    p = o.get("params") or {}
    area = next((v for k, v in p.items() if "площ" in k.lower()), "")
    area = re.search(r"\d+", str(area))
    p = price_view(o)[0]
    if not area or not p:
        return None
    return f'{"r" if is_rent(o) else "s"}|{area.group(0)}|{int(p)}'


CFG = {}


DOWN_HOURS = 3


def down_sources(db, problems, worked, now=None):
    """Сайты, которые молчат дольше DOWN_HOURS. Разовый сбой одного поиска — не повод для тревоги:
    следующий запуск через 10 минут всё доберёт."""
    now = now or time.time()
    since = db.setdefault("down_since", {})
    for name in worked:
        since.pop(name, None)
    for name in problems:
        if name not in worked:
            since.setdefault(name, now)
    return sorted(n for n, t in since.items() if now - t >= DOWN_HOURS * 3600)


def main():
    cfg = load_json(CONFIG_FILE, None)
    if not cfg:
        sys.exit("Нет config.json")
    CFG.update(cfg)
    db = load_db()
    base = site_url(cfg)
    load_rates(db)

    if SITE_ONLY:
        build_site(cfg, db)
        build_admin(cfg, db, base)
        return

    sigs = {signature(o): o["num"] for o in db["objects"].values() if signature(o) and not o.get("removed")}
    new_total, limit, problems = 0, int(cfg.get("max_new_per_run", 25)), []
    worked = set()  # сайты, где открылся хотя бы один поиск

    for s in cfg.get("searches", []):
        url = (s.get("url") or "").strip()
        if not url.startswith("http"):
            continue
        info = source_of(url)
        if not info:
            log(f"Неизвестный сайт: {url}")
            continue
        code, name, base_url, pattern = info
        pattern = s.get("link_regex") or pattern
        category = s.get("category") or "Квартири"
        telegram_on = s.get("telegram", True)  # False — только сайт и База, без Telegram
        district_default = s.get("district", "")
        log(f"\n== {name}: {url}")
        links, labels = [], {}
        for n in range(1, int(s.get("pages", cfg.get("pages", 2))) + 1):
            try:
                page = fetch(with_page(url, n))
            except Exception as ex:  # noqa
                log(f"  ошибка: {ex}")
                break
            found = [u for u in find_links(page, pattern, base_url) if u not in links]
            hrefs = [(m.start(), m.group(1)) for m in re.finditer(pattern, page)]
            for i, (pos, h) in enumerate(hrefs):
                u = (h if h.startswith("http") else base_url + h).replace("://m.olx.ua", "://www.olx.ua")
                end = hrefs[i + 1][0] if i + 1 < len(hrefs) else pos + 3000
                if u not in labels:
                    labels[u] = card_label(page[pos:end])
            log(f"  стр. {n}: ссылок {len(found)}")
            if not found:  # для отладки: что сайт отдал вместо списка
                t = re.search(r"<title>(.*?)</title>", page, re.S | re.I)
                hrefs = re.findall(r'href=["\']([^"\']+)', page)
                log(f"    страница {len(page)} байт, заголовок: {strip_tags(t.group(1))[:100] if t else '-'}")
                log(f"    финальный адрес: {LAST_URL.get(with_page(url, n), '?')}")
                log(f"    примеры ссылок: {[h for h in hrefs if 'obj' in h or 'flat' in h][:5] or hrefs[:8]}")
            if not found:
                break
            links += found
            time.sleep(2)
        if not links:
            problems.append(name)
            continue
        worked.add(name)

        for link in links:
            if new_total >= limit:
                break
            key = listing_key(code, link)
            if key in db["objects"] or key in db.setdefault("skipped", []):
                continue
            try:
                page = fetch(link)
            except Exception as ex:  # noqa
                log(f"  {link}: {ex}")
                continue
            d = parse_listing(code, link, page)
            d["seller_kind"], d["seller_why"] = seller_kind(d, labels.get(link))
            if not d["title"]:
                log(f"  {link}: не удалось разобрать")
                continue
            if not floor_ok(cfg, d):
                log(f"  пропуск (дом {building_floors(d)} эт.): {d['title'][:60]}")
                db["skipped"].append(key)
                db["skipped"] = db["skipped"][-5000:]
                continue
            num = db["next_num"]
            db["next_num"] += 1
            o = {"num": num, "key": key, "source": code, "source_name": name, "url": link,
                 "added": now_iso(), "title": d["title"], "description": d["description"],
                 "price": d["price"], "currency": d["currency"], "photos": d["photos"],
                 "params": d["params"], "address": d["address"], "seller_name": d["seller_name"],
                 "seller_kind": d["seller_kind"], "seller_why": d["seller_why"],
                 "created": d.get("created", ""), "category": category,
                 "district": d.get("district") or district_default, "tg": False}
            if admin_pw() and d.get("seller_phone"):
                o["seller_phone"] = d["seller_phone"]  # база зашифрована — можно хранить
            sig = signature(o)
            dup = sigs.get(sig) if sig else None
            if sig and not dup:
                sigs[sig] = num
            card = f"{base}/o/{num}.html"
            log(f"  + #к{num} {d['title'][:70]} | {d['price']} {d['currency']} | тел: {d['seller_phone'] or '—'}")
            if telegram_on and tg_allowed(cfg, o) and too_old_for_tg(cfg, o):
                age = age_minutes(o.get("created")) or 0
                log(f"    в канал не шлю: создано {age // 1440} дн {age % 1440 // 60} ч назад, "
                    f"обновлено {d.get('refreshed') or '?'} — это старое поднятое объявление")
            elif telegram_on and tg_allowed(cfg, o):
                o["tg"] = True
                mid = post_to_channel(cfg, o, d["seller_phone"], card, dup)
                if mid:
                    o["msg_id"] = mid
            db["objects"][key] = o
            new_total += 1
            save_db(db)  # сохраняем после каждого, чтобы не потерять номера
            time.sleep(2)

    try:
        recheck(cfg, db)
    except Exception as ex:  # noqa — перепроверка не должна ломать основной сбор
        log(f"перепроверка: ошибка {ex}")
    today = datetime.date.today().isoformat()
    bad = down_sources(db, problems, worked)
    if bad and db.get("warned") != today:
        tg("sendMessage", chat_id=os.environ.get("TG_CHAT_ID"),
           text=f"⚠️ Уже больше {DOWN_HOURS} часов не получается собрать объявления с: " + ", ".join(bad) +
                ".\nСкорее всего, сайт не пускает сборщик или изменил страницу.")
        db["warned"] = today

    save_db(db)
    build_site(cfg, db)
    build_admin(cfg, db, base)
    log(f"\nГотово. Новых: {new_total}. Всего в базе: {len(db['objects'])}")


if __name__ == "__main__":
    main()
