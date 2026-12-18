#!/usr/bin/env python3
"""
Lietuvos darbo skelbimų paieška (paleidžiama kas valandą per GitHub Actions).

Eiga:
  1. Kiekvieno portalo kategorijos / paieškos SĄRAŠE perskaitomos skelbimų kortelės
     (pavadinimas, įmonė, atlyginimas, miestas, skelbimo amžius).
  2. Netinkami atmetami jau sąraše (pavadinimas, miestas, atlyginimas, anoniminė įmonė) –
     taip neeikvojamos užklausos.
  3. Likę nauji skelbimai atidaromi: aprašymas, žymės (vokiečių k., nuotolinis), santrauka.
  4. Skelbimai, kurių nebėra sąraše, patikrinami – jei nebeaktyvūs, pašalinami.
  5. Rezultatas -> docs/data/jobs.json (jį rodo GitHub Pages puslapis).
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import re
import sys
import time
import unicodedata
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, quote_plus, urljoin
from zoneinfo import ZoneInfo

import yaml
from bs4 import BeautifulSoup

try:  # curl_cffi apsimeta tikra naršykle – mažiau blokavimų (Cloudflare)
    from curl_cffi import requests as http
    HTTP_KW = {"impersonate": "chrome"}
except ImportError:  # pragma: no cover
    import requests as http
    HTTP_KW = {}

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.yaml"
JOBS_PATH = ROOT / "docs" / "data" / "jobs.json"
STATE_PATH = ROOT / "state" / "state.json"

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"),
    "Accept-Language": "lt-LT,lt;q=0.9,en;q=0.8",
}
ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"), None)
EXPIRED_MARKERS = [
    "skelbimas nebegalioja", "skelbimas nebeaktyvus", "skelbimo galiojimas baigesi",
    "skelbimo galiojimo laikas baigesi", "galiojimo laikas pasibaige", "skelbimas pasibaige",
    "skelbimas isimtas", "skelbimas nerastas", "darbo skelbimas nebegalioja",
    "this job ad has expired", "vacancy has expired", "job ad is no longer active",
    "this vacancy is no longer available", "ad has expired",
]
BLOCK_MARKERS = ["just a moment", "cf-chl", "challenge-platform", "attention required"]
PLACE_RX = re.compile(
    r"(vilni|kaun|klaip|siaul|panev|alyt|marijamp|utenoj|uten|trak|elektren|nuotol|hibrid|remote|"
    r"namuose|uzsien|miesto|rajono|savivald)", re.I)


# ----------------------------------------------------------------- pagalbinės
def log(*a):
    print(*a, flush=True)


def clean(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(s or "").translate(ZERO_WIDTH)).strip()


def norm(s: str) -> str:
    """Mažosios raidės be diakritikų – patogu lyginti ('Vadovas' == 'vadovas', 'š' == 's')."""
    s = unicodedata.normalize("NFKD", (s or "").translate(ZERO_WIDTH))
    return "".join(c for c in s if not unicodedata.combining(c)).lower()


def has_term(text_norm: str, term: str) -> bool:
    """Ar tekste yra žodis, prasidedantis 'term' ('atrank' -> atrankos; 'hr' netinka 'chrome')."""
    return re.search(r"(?<![a-z0-9])" + re.escape(norm(term)), text_norm) is not None


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat() if dt else None


def parse_dt(s) -> datetime | None:
    if not s:
        return None
    s = str(s).strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d", "%Y.%m.%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(s[:10], fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def is_blocked(status: int, text: str) -> bool:
    head = norm(text[:6000])
    return status in (403, 429, 503) or (any(m in head for m in BLOCK_MARKERS) and "jobposting" not in head)


# --------------------------------------------------------------- HTTP / naršyklė
class Fetcher:
    def __init__(self, delay: float):
        self.delay = delay
        self.session = http.Session()
        self._last = 0.0
        self._pw = self._browser = None

    def _wait(self):
        wait = self.delay - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.time()

    def get(self, url: str):
        """Paprasta užklausa. Grąžina (status, final_url, text); status 0 – tinklo klaida."""
        self._wait()
        try:
            r = self.session.get(url, headers=HEADERS, timeout=30, allow_redirects=True, **HTTP_KW)
            return r.status_code, str(r.url), r.text or ""
        except Exception as e:  # noqa: BLE001
            log(f"  ! klaida {url}: {e}")
            return 0, url, ""

    def render(self, url: str, wait_for: str | None = None):
        """Atidaro puslapį tikroje naršyklėje (JavaScript puslapiams). Reikia Playwright."""
        self._wait()
        try:
            if self._browser is None:
                from playwright.sync_api import sync_playwright
                self._pw = sync_playwright().start()
                self._browser = self._pw.chromium.launch()
            page = self._browser.new_page(locale="lt-LT", user_agent=HEADERS["User-Agent"])
            try:
                resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
                try:
                    if wait_for:
                        page.wait_for_selector(wait_for, timeout=15000)
                    else:
                        page.wait_for_load_state("networkidle", timeout=15000)
                except Exception:  # noqa: BLE001 – rodom, ką spėjo įkelti
                    pass
                return (resp.status if resp else 200), page.url, page.content()
            finally:
                page.close()
        except Exception as e:  # noqa: BLE001
            log(f"  ! naršyklės klaida {url}: {e}")
            return 0, url, ""

    def fetch(self, url: str, mode: str = "auto", wait_for: str | None = None, need=None):
        """mode: never – tik HTTP; always – tik naršyklė; auto – HTTP, o jei puslapis tuščias
        ar užblokuotas (need(text) == False) – naršyklė."""
        if mode == "always":
            return self.render(url, wait_for)
        st, fu, tx = self.get(url)
        ok = st == 200 and not is_blocked(st, tx) and (need(tx) if need else True)
        if ok or mode == "never" or st in (404, 410):
            return st, fu, tx
        r = self.render(url, wait_for)
        return r if (r[0] == 200 and not is_blocked(*r[::2])) else (st, fu, tx)

    def close(self):
        try:
            if self._browser:
                self._browser.close()
            if self._pw:
                self._pw.stop()
        except Exception:  # noqa: BLE001
            pass


# ------------------------------------------------------------------ atlyginimas
NUM = r"\d[\d \u00a0]{0,6}(?:[.,]\d{1,2})?"
SAL_RANGE = re.compile(rf"({NUM})\s*(?:-|–|—|iki)\s*({NUM})\s*(?:€|eur)", re.I)
SAL_EUR_RANGE = re.compile(rf"(?:€|eur)\s*({NUM})\s*(?:-|–|—)\s*({NUM})", re.I)
SAL_FROM = re.compile(rf"(?:nuo|from)\s*(?:€\s*)?({NUM})\s*(?:€|eur)?", re.I)
SAL_SINGLE = re.compile(rf"({NUM})\s*(?:€|eur)\s*(?:/\s*)?(?:mėn|men|val|h\b|per mėn)", re.I)
SAL_EUR_SINGLE = re.compile(rf"(?:€|eur)\s*({NUM})(?!\s*[-–—\d])", re.I)
NET_RX = re.compile(r"i rankas|(?<!ne)atskaicius mokescius|po mokesciu|\bneto\b|\bnet salary|\bnet\b")
GROSS_RX = re.compile(r"neatskaicius mokesciu|pries mokescius|ant popieriaus|\bbruto\b|\bbrutto\b|\bgross\b")

# --- 2026 m. Lietuvos mokesčiai (atnaujinkite pasikeitus įstatymams) ---
SODRA_EMPLOYEE = 0.195      # darbuotojo VSD + PSD įmokos
GPM_RATE = 0.20             # GPM iki 36 VDU per metus
NPD_MAX, MMA = 747.0, 1153.0


def _num(x) -> float | None:
    try:
        return float(str(x).replace(" ", "").replace("\u00a0", "").replace(",", "."))
    except (TypeError, ValueError):
        return None


def salary_type_of(text: str) -> str | None:
    """'bruto' / 'neto' / None. Pirmiausia žiūri šalia atlyginimo sumos."""
    nt = norm(text)
    m = re.search(r"\d[\d \u00a0]{2,6}\s*(?:€|eur)|(?:€|eur)\s*\d", nt)
    windows = [nt[max(0, m.start() - 120): m.end() + 120]] if m else []
    for w in windows + [nt]:
        g, n = GROSS_RX.search(w), NET_RX.search(w)
        if g and (not n or g.start() <= n.start()):
            return "bruto"
        if n:
            return "neto"
    return None


def parse_salary(text: str) -> dict:
    """Iš teksto: salary_min, salary_max, salary_period ('mėn.'/'val.')."""
    out = {"salary_min": None, "salary_max": None, "salary_period": "mėn."}
    t = clean(text)[:20000]
    m = SAL_RANGE.search(t) or SAL_EUR_RANGE.search(t)
    if m:
        out["salary_min"], out["salary_max"] = _num(m.group(1)), _num(m.group(2))
    else:
        m = SAL_FROM.search(t) or SAL_SINGLE.search(t) or SAL_EUR_SINGLE.search(t)
        if m:
            out["salary_min"] = _num(m.group(1))
    if m:
        around = norm(t[max(0, m.start() - 30): m.end() + 30])
        if re.search(r"/\s*val|per val|/\s*h\b|hour|valandin", around):
            out["salary_period"] = "val."
    for k in ("salary_min", "salary_max"):
        v = out[k]
        if v is not None and not ((3 <= v <= 300) if out["salary_period"] == "val." else (300 <= v <= 60000)):
            out[k] = None
    if out["salary_min"] is None:
        out["salary_max"] = None
    if out["salary_max"] is None:
        out["salary_max"] = out["salary_min"]
    if out["salary_min"] and out["salary_max"] and out["salary_max"] < out["salary_min"]:
        out["salary_min"], out["salary_max"] = out["salary_max"], out["salary_min"]
    return out


def monthly(v, period):
    if v is None:
        return None
    return v * 168 if period == "val." else v


def gross_to_net(g: float | None) -> float | None:
    """Mėnesio atlyginimas 'ant popieriaus' -> 'į rankas' (be pensijų kaupimo 3 %)."""
    if g is None:
        return None
    npd = NPD_MAX if g <= MMA else max(0.0, NPD_MAX - 0.49 * (g - MMA))
    return round(g - g * SODRA_EMPLOYEE - max(0.0, g - npd) * GPM_RATE)


def add_net_salary(job: dict):
    """net_min / net_max – EUR/mėn. į rankas. Nežinomas tipas laikomas bruto
    (Lietuvoje skelbimuose dažniausiai nurodoma suma neatskaičius mokesčių)."""
    for src_k, dst_k in (("salary_min", "net_min"), ("salary_max", "net_max")):
        v = monthly(job.get(src_k), job.get("salary_period"))
        job[dst_k] = v if (v is None or job.get("salary_type") == "neto") else gross_to_net(v)
    job["net_estimated"] = job.get("salary_type") != "neto" and job.get("net_min") is not None


# -------------------------------------------------------------- sąrašų kortelės
AGE_RX = re.compile(r"(?:pries|paskelbta pries)\s*(?:apie\s*)?(\d+)\s*(min|val|d|dien|sav|men)")


def card_age(text_norm: str, now: datetime) -> datetime | None:
    m = AGE_RX.search(text_norm)
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2)
    delta = {"min": timedelta(minutes=n), "val": timedelta(hours=n), "d": timedelta(days=n),
             "dien": timedelta(days=n), "sav": timedelta(weeks=n), "men": timedelta(days=30 * n)}[unit]
    return now - delta


VALID_RX = re.compile(r"(?:galioja iki|baigiasi|deadline|skelbimas galioja iki)\s*:?\s*(\d{4}[-.]\d{2}[-.]\d{2})")
LEFT_RX = re.compile(r"liko\s*(\d+)\s*(?:d|dien)")


def valid_until(text_norm: str, now: datetime) -> datetime | None:
    m = VALID_RX.search(text_norm)
    if m:
        dt = parse_dt(m.group(1).replace(".", "-"))
        return dt + timedelta(hours=23, minutes=59) if dt else None
    m = LEFT_RX.search(text_norm)
    return now + timedelta(days=int(m.group(1))) if m else None


def is_place(s: str) -> bool:
    """Ar eilutė – tik vietovė(s), pvz. „Vilniuje“, „Vilnius / Hibridinis“, „Trakų rajono, Vilniaus miesto“."""
    words = [w for w in re.split(r"[\s,/|•()-]+", norm(s)) if w]
    return bool(words) and len(s) < 120 and all(PLACE_RX.match(w) or w in ("ir", "lt") or
                                                 re.match(r"\w+(je|uose|iuose|oje|ėje)$", w) for w in words)


def card_date(text: str) -> datetime | None:
    m = re.search(r"\b(20\d\d-\d\d-\d\d)\b", text)
    return parse_dt(m.group(1)) if m else None


def is_anonymous(company: str | None, markers: list[str]) -> bool:
    c = norm(company or "")
    return not c or any(norm(m) in c for m in markers)


def parse_cards(name: str, src: dict, page_url: str, text: str, now: datetime) -> list[dict]:
    """Iš sąrašo puslapio išrenka skelbimų korteles."""
    soup = BeautifulSoup(text, "html.parser")
    pattern = re.compile(src["link_pattern"], re.I)
    skip = {norm(s) for s in src.get("skip_strings", [])} | {"issaugoti", "isiminti", "•", "|"}
    cards, seen = [], set()
    levels = int(src.get("card_parent_levels", 0))
    if levels:  # kortelė = nuorodos N-asis tėvinis elementas (kai kortelė neturi savo žymos)
        elements = []
        for a in soup.find_all("a", href=True):
            if pattern.search(urljoin(page_url, a["href"])):
                el = a
                for _ in range(levels):
                    el = el.parent or el
                elements.append(el)
    else:
        elements = soup.find_all(src.get("card_tag", "article"))
    for el in elements:
        links = ([el] if el.name == "a" and el.get("href") else []) + el.find_all("a", href=True)
        url, m = None, None
        for a in links:
            u = urljoin(page_url, a["href"]).split("#")[0]
            m = pattern.search(u)
            if m:
                url = u
                break
        if not url or m.group(1) in seen:
            continue
        jid = m.group(1)
        strs = [clean(s) for s in el.stripped_strings]
        strs = [s for s in strs if s and norm(s) not in skip and len(s) > 1]
        h = el.find(["h1", "h2", "h3", "h4"])
        title = clean(h.get_text(" ")) if h else next((s for s in strs if len(s) > 3), "")
        if not title:
            continue
        seen.add(jid)
        idx = next((i for i, s in enumerate(strs) if s == title or title.startswith(s)), -1)
        company = strs[idx + 1] if 0 <= idx < len(strs) - 1 else None
        if company and (is_place(company) or re.search(r"\d+\s*€|€\s*\d|^(pries|paskelbta)", norm(company))):
            company = None  # tai buvo miestas, atlyginimas ar data, o ne įmonė
        card_text = " | ".join(strs)
        city = next((s for s in strs[idx + 1:] if s != company and is_place(s)), None)
        sal = parse_salary(card_text)
        stype = salary_type_of(card_text) if sal["salary_min"] else None
        cards.append({
            "_card_has_location": src.get("card_has_location", True),
            "id": f"{name}:{jid}", "source": name, "url": url, "title": title, "company": company,
            "city": city, "card_text": card_text, **sal,
            "salary_type": stype or (src.get("default_salary_type") if sal["salary_min"] else None),
            "posted_at": iso(card_age(norm(card_text), now) or card_date(card_text)),
            "valid_through": iso(valid_until(norm(card_text), now)),
        })
    return cards


def uzt_url(keyword: str, page: int, municipalities: list[str]) -> str:
    q = {"pageNo": page - 1, "municipalityCodes": municipalities, "professionFieldCodes": [],
         "salaryTypes": [], "keyword": keyword}
    if page == 1:
        q.pop("pageNo")
    raw = base64.b64encode(zlib.compress(json.dumps(q, separators=(",", ":")).encode())).decode()
    return "https://uzt.lt/app/laisvos-darbo-vietos?query=" + quote(raw, safe="")


def list_urls(src: dict, queries: list[str]):
    """Generuoja (raktas, puslapis, url) visiems sąrašo puslapiams."""
    size = int(src.get("page_size", 30))
    pages = range(1, int(src.get("max_pages", 3)) + 1)
    if src.get("type") == "uzt":
        for kw in src.get("keywords", []):
            for p in pages:
                yield kw, p, uzt_url(kw, p, src.get("municipality_codes", []))
        return
    for tpl in src.get("list_urls", []):
        qs = queries if "{q}" in tpl else [None]
        for q in qs:
            for p in pages:
                url = tpl.format(q=quote_plus(q or ""), page=p, offset=(p - 1) * size)
                yield tpl if q is None else q, p, url
                if url == tpl.format(q=quote_plus(q or ""), page=p + 1, offset=p * size):
                    break  # šablone nėra puslapio numerio


def collect_source(name: str, src: dict, queries: list[str], f: Fetcher, now: datetime):
    """Grąžina (kortelės, ar_šaltinis_veikė)."""
    cards: dict[str, dict] = {}
    worked = False
    mode = src.get("render", "auto")
    stop_key, key_seen = None, {}
    for key, page, url in list_urls(src, queries):
        if key == stop_key:
            continue
        seen_here = key_seen.setdefault(key, set())
        st, fu, tx = f.fetch(url, mode, src.get("wait_for"),
                             need=lambda t, u=url: bool(parse_cards(name, src, u, t, now)))
        got = parse_cards(name, src, fu or url, tx, now) if st == 200 else []
        new = [c for c in got if c["id"] not in cards]
        fresh_for_key = [c for c in got if c["id"] not in seen_here]
        seen_here.update(c["id"] for c in got)
        for c in new:
            cards[c["id"]] = c
        if st == 200 and got:
            worked = True
        log(f"  [{name}] {str(key)[:40]!r} p.{page}: HTTP {st}, kortelių {len(got)}, naujų {len(new)}")
        if not fresh_for_key:
            stop_key = key  # toliau puslapių nebėra / jie kartojasi
    return list(cards.values()), worked


# ------------------------------------------------------------ skelbimo puslapis
def _iter_jsonld(soup: BeautifulSoup):
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or tag.get_text() or "")
        except (json.JSONDecodeError, TypeError):
            continue
        stack = [data]
        while stack:
            d = stack.pop()
            if isinstance(d, list):
                stack.extend(d)
            elif isinstance(d, dict):
                yield d
                if "@graph" in d:
                    stack.append(d["@graph"])


def find_jobposting(soup: BeautifulSoup) -> dict | None:
    for d in _iter_jsonld(soup):
        t = d.get("@type")
        if t == "JobPosting" or (isinstance(t, list) and "JobPosting" in t):
            return d
    return None


def html_to_text(s: str) -> str:
    if not s:
        return ""
    soup = BeautifulSoup(s, "html.parser")
    for el in soup.find_all(["br", "li", "p", "div", "h1", "h2", "h3", "h4", "tr"]):
        el.insert_before("\n")
    text = soup.get_text(" ").translate(ZERO_WIDTH)
    text = re.sub(r"[ \t\u00a0]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()


REQ_HEADS = re.compile(r"^(reikalavimai|ko tikimes|mes tikimes|ko mes tikimes|ko tikimes is taves|tikimes, kad|"
                       r"requirements|what we expect|we expect|you have|your profile|tavo profilis)")
OTHER_HEADS = re.compile(r"^(siulome|mes siulome|ka mes siulome|imone siulo|atlyginimas|we offer|what we offer|"
                         r"benefits|apie mus|apie imone|about us|funkcijos|darbo pobudis|pagrindines funkcijos|"
                         r"responsibilities|your tasks|tavo uzduotys|kontaktai|papildoma informacija)")
ABOUT_HEADS = re.compile(r"^(apie mus|apie imone|apie kompanija|about us|about the company|kas mes esame|who we are)")


def _lines(text: str) -> list[str]:
    return [l.strip(" •·-–*\t") for l in text.split("\n") if l.strip(" •·-–*\t")]


def extract_requirements(text: str, limit: int = 6) -> list[str]:
    out, inside = [], False
    for l in _lines(text):
        nl = norm(l)
        if len(l) < 70 and REQ_HEADS.match(nl):
            inside = True
            continue
        if inside:
            if len(l) < 70 and OTHER_HEADS.match(nl):
                break
            if 8 < len(l) < 250 and not l.endswith(":"):
                out.append(l)
            if len(out) >= limit:
                break
    return out


ACTIVITY_HINTS = re.compile(
    r"(uzsiima|specializuojasi|gamina|gamintoj|teikia .{0,40}paslaug|tiekej|veikianti|veikia .{0,30}(rinkoj|salyse)|"
    r"imone yra|esame .{0,40}(imone|bendrove|grupe|lyder)|is a leading|we are a|company is|provides|specializes)")


def extract_company_activity(jp: dict | None, text: str) -> str | None:
    org = (jp or {}).get("hiringOrganization")
    if isinstance(org, dict) and org.get("description"):
        return html_to_text(org["description"])[:350]
    lines = _lines(text)
    for i, l in enumerate(lines):  # pastraipa po antrašte „Apie mus“
        if len(l) < 40 and ABOUT_HEADS.match(norm(l)) and i + 1 < len(lines) and len(lines[i + 1]) > 40:
            return lines[i + 1][:350]
    for l in lines:
        if 40 < len(l) < 700 and ACTIVITY_HINTS.search(norm(l)):
            return l[:350]
    return None


def table_fields(soup: BeautifulSoup) -> dict:
    """Lentelės eilutės „Antraštė: reikšmė“ (pvz. lrvalstybe.lt) -> {norm(antraštė): reikšmė}."""
    out = {}
    for tr in soup.find_all("tr"):
        th, td = tr.find("th"), tr.find("td")
        if th and td:
            k = norm(clean(th.get_text(" "))).rstrip(": ")
            if k and k not in out:
                out[k] = clean(td.get_text(" "))
    return out


def apply_table_fields(d: dict, tf: dict):
    def find(*keys):
        return next((v for k, v in tf.items() for key in keys if key in k and v), None)
    if (v := find("konkursa inicijuojanti istaiga", "darbdavys", "istaiga")) and not d.get("company"):
        d["company"] = v
    if v := find("darbo vieta (miestas)", "darbo vieta", "miestas"):
        d.setdefault("city", v[:80])
    if v := find("skelbimo data", "paskelbta"):
        d.setdefault("posted_at", iso(parse_dt(v)))
    if v := find("galioja iki", "dokumentai teikiami iki", "pateikti iki"):
        d.setdefault("valid_through", iso((parse_dt(v.replace(".", "-")) or now_utc()) + timedelta(hours=23)))
    for k, v in tf.items():
        if ("alga" in k or "uzmokest" in k or "atlyginim" in k) and re.search(r"\d{3}", v):
            nums = [_num(x) for x in re.findall(r"\d[\d \u00a0]{2,6}(?:[.,]\d{1,2})?", v)]
            nums = [n for n in nums if n and 300 <= n <= 60000]
            if nums:
                d["salary_min"], d["salary_max"] = min(nums), max(nums)
                d["salary_period"] = "mėn."
                d["salary_type"] = salary_type_of(k + " " + v) or "bruto"
                break


def extract_detail(page_html: str) -> dict:
    soup = BeautifulSoup(page_html, "html.parser")
    tf = table_fields(soup)
    jp = find_jobposting(soup)
    if jp and jp.get("description"):
        desc = html_to_text(jp["description"])
    else:
        for t in soup(["script", "style", "nav", "header", "footer", "noscript", "iframe", "form"]):
            t.decompose()
        main = soup.find("article") or soup.find("main") or soup.body or soup
        desc = html_to_text(str(main))
    desc = desc[:15000]
    d = {"_text": desc, "company_activity": extract_company_activity(jp, desc),
         "requirements": extract_requirements(desc)}
    if jp:
        org = jp.get("hiringOrganization")
        d["company"] = clean(org.get("name")) if isinstance(org, dict) else None
        d["title"] = clean(jp.get("title") or "")
        d["posted_at"] = iso(parse_dt(jp.get("datePosted")))
        d["valid_through"] = iso(parse_dt(jp.get("validThrough")))
        et = jp.get("employmentType")
        d["employment_type"] = ", ".join(map(str, et)) if isinstance(et, list) else et
        locs = jp.get("jobLocation")
        locs = locs if isinstance(locs, list) else [locs] if locs else []
        cities = []
        for l in locs:
            addr = l.get("address") if isinstance(l, dict) else None
            c = addr.get("addressLocality") if isinstance(addr, dict) else None
            if c and c not in cities:
                cities.append(c)
        if jp.get("jobLocationType") == "TELECOMMUTE":
            cities.append("Nuotoliu")
        d["city"] = ", ".join(cities) or None
        bs = jp.get("baseSalary")
        if isinstance(bs, dict):
            v = bs.get("value")
            if isinstance(v, dict):
                d["salary_min"] = _num(v.get("minValue")) or _num(v.get("value"))
                d["salary_max"] = _num(v.get("maxValue")) or d["salary_min"]
                if "hour" in norm(str(v.get("unitText", ""))):
                    d["salary_period"] = "val."
    apply_table_fields(d, tf)
    if not d.get("valid_through"):
        page_text = norm(soup.get_text(" ")[:30000]) if not jp else ""
        d["valid_through"] = iso(valid_until(norm(desc) + " " + page_text, now_utc()))
    if not d.get("salary_min"):
        d.update({k: v for k, v in parse_salary(desc).items() if v})
    st = salary_type_of(desc)
    if st and not d.get("salary_type"):
        d["salary_type"] = st
    return {k: v for k, v in d.items() if v not in (None, "", [])}


# ---------------------------------------------------------------------- filtrai
def card_prefilter(c: dict, flt: dict) -> tuple[bool, str]:
    """Pigus patikrinimas pagal sąrašo kortelę (prieš atidarant skelbimą)."""
    title = norm(c["title"])
    if (w := flt.get("title_include_any")) and not any(has_term(title, x) for x in w):
        return False, "pavadinimas netinka"
    if (w := flt.get("title_exclude_any")) and any(has_term(title, x) for x in w):
        return False, "pavadinime draudžiamas žodis"
    if flt.get("require_company", True) and is_anonymous(c.get("company"), flt.get("anonymous_company_markers", [])):
        return False, "įmonė nenurodyta (anoniminis skelbimas)"
    if (w := flt.get("cities")) and c.get("_card_has_location", True) \
            and not any(has_term(norm(c["card_text"]), x) for x in w):
        return False, "netinka vieta"
    min_net = float(flt.get("min_net_salary") or 0)
    if min_net and c.get("salary_min"):
        tmp = dict(c)
        add_net_salary(tmp)
        top = tmp.get("net_max") or tmp.get("net_min")
        if top is not None and top < min_net:
            return False, f"per mažas atlyginimas (~{top:.0f} € į rankas)"
    return True, ""


def passes_filters(job: dict, flt: dict, check_city: bool = False) -> tuple[bool, str]:
    """Galutinis patikrinimas su visu skelbimo tekstu."""
    blob = norm(" ".join(str(job.get(k) or "") for k in ("title", "company", "city", "_text")))
    if check_city and (w := flt.get("cities")):
        place = norm(f"{job.get('city') or ''} {job.get('title') or ''} {(job.get('_text') or '')[:3000]}")
        if not any(has_term(place, x) for x in w):
            return False, "netinka vieta"
    if (w := flt.get("include_any")) and not any(has_term(blob, x) for x in w):
        return False, "nėra nė vieno reikiamo žodžio"
    if (w := flt.get("include_all")) and not all(has_term(blob, x) for x in w):
        return False, "trūksta privalomų žodžių"
    if (w := flt.get("exclude_any")) and any(has_term(blob, x) for x in w):
        return False, "yra draudžiamas žodis"
    if flt.get("require_company", True) and is_anonymous(job.get("company"), flt.get("anonymous_company_markers", [])):
        return False, "įmonė nenurodyta"
    min_net = float(flt.get("min_net_salary") or 0)
    if min_net:
        add_net_salary(job)
        top = job.get("net_max") or job.get("net_min")
        if top is None and not flt.get("allow_missing_salary", True):
            return False, "nenurodytas atlyginimas"
        if top is not None and top < min_net:
            return False, f"per mažas atlyginimas (~{top:.0f} € į rankas)"
    return True, ""


def flag_terms(job: dict, cfg: dict):
    blob = norm(" ".join(str(job.get(k) or "") for k in ("title", "city", "employment_type", "card_text", "_text")))
    job["flags"] = [name for name, terms in (cfg.get("priority_flags") or {}).items()
                    if any(has_term(blob, t) for t in terms)]


# ------------------------------------------------------------------ AI santrauka
AI_PROMPT = """Iš šio darbo skelbimo išgauk informaciją. Atsakyk TIK JSON objektu, be jokio kito teksto:
{{"imones_veikla": str|null (1 sakinys: kuo užsiima samdanti įmonė; jei nenurodyta – null),
"atlyginimas_nuo": number|null, "atlyginimas_iki": number|null, "atlyginimo_periodas": "mėn."|"val."|null,
"atlyginimo_tipas": "bruto"|"neto"|null, "darbo_forma": str|null (pvz. "pilnas etatas, hibridinis"),
"pagrindiniai_reikalavimai": [iki 5 trumpų punktų], "santrauka": str (2 sakiniai: ką reikės daryti ir kam tinka)}}
Visas reikšmes rašyk lietuviškai, net jei skelbimas angliškas.

Pavadinimas: {title}
Įmonė: {company}
Skelbimas:
{text}"""


def ai_summarize(job: dict, model: str) -> dict | None:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return None
    import requests
    body = {"model": model, "max_tokens": 900, "messages": [{"role": "user", "content": AI_PROMPT.format(
        title=job.get("title"), company=job.get("company") or "-", text=job.get("_text", "")[:8000])}]}
    try:
        r = requests.post("https://api.anthropic.com/v1/messages", json=body, timeout=60, headers={
            "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
        r.raise_for_status()
        txt = "".join(b.get("text", "") for b in r.json().get("content", []))
        m = re.search(r"\{.*\}", txt, re.S)
        return json.loads(m.group(0)) if m else None
    except Exception as e:  # noqa: BLE001
        log(f"  ! AI santraukos klaida: {e}")
        return None


def apply_ai(job: dict, ai: dict | None):
    if not ai:
        return
    for field, key in (("company_activity", "imones_veikla"), ("employment_type", "darbo_forma"),
                       ("requirements", "pagrindiniai_reikalavimai"), ("summary", "santrauka")):
        if ai.get(key) not in (None, "", []):
            job[field] = ai[key]
    if ai.get("atlyginimas_nuo") or ai.get("atlyginimas_iki"):
        job["salary_min"] = _num(ai.get("atlyginimas_nuo")) or _num(ai.get("atlyginimas_iki"))
        job["salary_max"] = _num(ai.get("atlyginimas_iki")) or job["salary_min"]
        job["salary_period"] = ai.get("atlyginimo_periodas") or job.get("salary_period") or "mėn."
        if ai.get("atlyginimo_tipas"):
            job["salary_type"] = ai["atlyginimo_tipas"]
    job["ai"] = True


# ------------------------------------------------------------- aktyvumo patikra
def check_active(job: dict, src: dict, f: Fetcher) -> str:
    """'active' | 'inactive' | 'unknown' (blokuota / tinklo klaida – nieko nedarome)."""
    vt = parse_dt(job.get("valid_through"))
    if vt and vt < now_utc() - timedelta(hours=12):
        return "inactive"
    st, final_url, text = f.fetch(job["url"], src.get("render", "auto"), src.get("detail_wait_for"))
    if st in (404, 410):
        return "inactive"
    if st == 0 or st >= 500 or is_blocked(st, text):
        return "unknown"
    jid = job["id"].split(":", 1)[1]
    path = lambda u: re.sub(r"^https?://(www\.)?", "", re.sub(r"[?#].*$", "", u)).rstrip("/")
    if jid not in final_url and path(final_url) != path(job["url"]):
        return "inactive"  # nukreipė į paiešką / pagrindinį puslapį
    soup = BeautifulSoup(text, "html.parser")
    jp = find_jobposting(soup)
    if jp:
        vt = parse_dt(jp.get("validThrough"))
        return "inactive" if vt and vt < now_utc() - timedelta(hours=12) else "active"
    body = norm(soup.get_text(" ")[:40000])
    return "inactive" if any(m in body for m in EXPIRED_MARKERS) else "active"


# ------------------------------------------------------------------ pagrindinis
PUBLIC_FIELDS = ["id", "source", "url", "title", "company", "company_activity", "city", "employment_type",
                 "salary_min", "salary_max", "salary_period", "salary_type", "net_min", "net_max",
                 "net_estimated", "requirements", "summary", "flags", "posted_at", "valid_through",
                 "first_seen", "last_seen", "last_checked", "ai"]


def main():
    cfg = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    tz = ZoneInfo(cfg.get("timezone", "Europe/Vilnius"))
    flt = cfg.get("filters", {}) or {}
    f = Fetcher(float(cfg.get("request_delay_sec", 1.5)))
    now = now_utc()

    db = load_json(JOBS_PATH, {"jobs": []})
    jobs: dict[str, dict] = {j["id"]: j for j in db.get("jobs", [])}
    state = load_json(STATE_PATH, {})
    cfg_hash = hashlib.sha1(json.dumps([flt, cfg.get("priority_flags"), cfg.get("sources")],
                                       sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:12]
    rejected: dict[str, str] = state.get("rejected", {})
    bootstrap = state.get("config_hash") != cfg_hash
    if bootstrap:
        log("Nustatymai pasikeitė – visi skelbimai bus įvertinti iš naujo.")
        rejected = {}

    try:
        # 1. Sąrašai
        cards: dict[str, dict] = {}
        ok_sources = set()
        for name, src in (cfg.get("sources") or {}).items():
            if not src.get("enabled"):
                continue
            log(f"== {name}")
            got, worked = collect_source(name, src, cfg.get("queries", []), f, now)
            if worked:
                ok_sources.add(name)
            for c in got:
                cards.setdefault(c["id"], c)
        log(f"Sąrašuose rasta kortelių: {len(cards)}")

        # 2. Atranka pagal kortelę
        candidates, removed = [], 0
        for cid, c in cards.items():
            ok, why = card_prefilter(c, flt)
            if not ok:
                if cid in jobs:  # pagal naujus nustatymus nebetinka
                    jobs.pop(cid)
                    removed += 1
                continue
            if cid in jobs:
                j = jobs[cid]
                j["last_seen"] = j["last_checked"] = iso(now)
                for k in ("title", "company", "city"):
                    j[k] = j.get(k) if (k == "city" and not c.get("_card_has_location", True)) else (c.get(k) or j.get(k))
                continue
            if cid in rejected:
                continue
            candidates.append(c)
        log(f"Tinkamų naujų kandidatų pagal korteles: {len(candidates)}")

        # 3. Naujų skelbimų atidarymas
        added = 0
        srcs = cfg.get("sources") or {}
        for c in candidates[: int(cfg.get("max_new_details_per_run", 60))]:
            src = srcs[c["source"]]
            st, fu, tx = f.fetch(c["url"], src.get("render", "auto"), src.get("detail_wait_for"),
                                 need=lambda t: len(t) > 2000)
            if st != 200 or is_blocked(st, tx):
                log(f"  - {c['id']}: nepavyko atidaryti (HTTP {st}), bandysime kitą kartą")
                continue
            d = extract_detail(tx)
            job = {**d, **{k: v for k, v in c.items() if v not in (None, "", [])}}
            # skelbimo puslapio duomenys tikslesni už kortelės, jei kortelėje jų nebuvo
            for k in ("posted_at", "valid_through", "employment_type"):
                job[k] = c.get(k) or d.get(k)
            if not c.get("salary_min") and d.get("salary_min"):
                for k in ("salary_min", "salary_max", "salary_period", "salary_type"):
                    job[k] = d.get(k, job.get(k))
                job["salary_type"] = job.get("salary_type") or src.get("default_salary_type")
            chk_city = not src.get("card_has_location", True)
            ok, why = passes_filters(job, flt, chk_city)
            if ok and (cfg.get("ai_summary") or {}).get("enabled", True):
                apply_ai(job, ai_summarize(job, cfg["ai_summary"].get("model", "claude-haiku-5-5")))
                if job.get("ai"):
                    ok, why = passes_filters(job, flt, chk_city)
            if not ok:
                rejected[c["id"]] = iso(now)
                log(f"  x {c['id']} {job['title'][:60]!r}: {why}")
                continue
            add_net_salary(job)
            flag_terms(job, cfg)
            job["first_seen"] = iso(now)
            if bootstrap and not job.get("posted_at"):
                job["first_seen"] = iso(now - timedelta(days=1))  # nežinomos datos senas skelbimas – į archyvą
            job["last_seen"] = job["last_checked"] = iso(now)
            jobs[c["id"]] = {k: job.get(k) for k in PUBLIC_FIELDS}
            added += 1
            log(f"  + {c['id']} {job['title'][:60]!r} | {job.get('company')} | "
                f"{job.get('net_min')}–{job.get('net_max')} € į rankas | {job.get('flags')}")

        # 4. Ar dingę iš sąrašų skelbimai dar aktyvūs
        recheck_after = timedelta(hours=float(cfg.get("recheck_after_hours", 6)))
        to_check = sorted(
            (j for j in jobs.values() if j["id"] not in cards and j["source"] in ok_sources
             and now - (parse_dt(j.get("last_checked")) or now - recheck_after * 2) >= recheck_after),
            key=lambda j: j.get("last_checked") or "")
        for j in to_check[: int(cfg.get("max_rechecks_per_run", 100))]:
            st = check_active(j, srcs.get(j["source"], {}), f)
            if st == "inactive":
                jobs.pop(j["id"], None)
                removed += 1
                log(f"  - pašalintas (nebeaktyvus): {j['id']} {j['title'][:60]!r}")
            elif st == "active":
                j["last_checked"] = iso(now)
        max_age = timedelta(days=int(cfg.get("archive_max_age_days", 60)))
        for jid, j in list(jobs.items()):
            first = parse_dt(j.get("posted_at")) or parse_dt(j.get("first_seen")) or now
            if now - first > max_age or j["source"] not in srcs or not srcs[j["source"]].get("enabled"):
                jobs.pop(jid)
                removed += 1
        rejected = {k: v for k, v in rejected.items() if now - (parse_dt(v) or now) < timedelta(days=30)}
    finally:
        f.close()

    # 5. Įrašymas
    out = sorted(jobs.values(), key=lambda j: j.get("first_seen") or "", reverse=True)
    save_json(JOBS_PATH, {
        "updated_at": iso(now), "timezone": str(tz), "sources_ok": sorted(ok_sources),
        "sources_enabled": [n for n, s in srcs.items() if s.get("enabled")],
        "priority_flags": list((cfg.get("priority_flags") or {}).keys()),
        "min_net_salary": flt.get("min_net_salary"),
        "external_links": cfg.get("external_links") or [],
        "goatcounter": ((cfg.get("goatcounter") or {}).get("code") or "").strip(), "jobs": out,
    })
    save_json(STATE_PATH, {"config_hash": cfg_hash, "rejected": rejected})
    (ROOT / "state" / "rejected.json").unlink(missing_ok=True)  # senos versijos failas
    log(f"Baigta: +{added} naujų, -{removed} pašalinta, iš viso {len(out)}. Veikę šaltiniai: {sorted(ok_sources)}")
    missing = [n for n, s in srcs.items() if s.get("enabled") and n not in ok_sources]
    if missing:
        log(f"ĮSPĖJIMAS: šie šaltiniai negrąžino skelbimų: {missing}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
