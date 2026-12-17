#!/usr/bin/env python3
"""
Lietuvos darbo skelbimų paieška.

Kas valandą (per GitHub Actions):
  1. ieško skelbimų pagal config.yaml frazes portaluose (cvbankas.lt, cvonline.lt, ...);
  2. naujus skelbimus atidaro, išgauna informaciją ir patikrina pagal reikalavimus;
  3. tinkamiems sudaro santrauką (pozicija, įmonė, įmonės veikla, atlyginimas, reikalavimai);
  4. jau turimus skelbimus, kurių nebėra paieškoje, patikrina – jei nebeaktyvūs, pašalina;
  5. įrašo rezultatą į docs/data/jobs.json (jį rodo GitHub Pages puslapis).
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote_plus, urljoin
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
STATE_PATH = ROOT / "state" / "rejected.json"

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"),
    "Accept-Language": "lt-LT,lt;q=0.9,en;q=0.8",
}

EXPIRED_MARKERS = [
    "skelbimas nebegalioja", "skelbimas nebeaktyvus", "skelbimo galiojimas baigesi",
    "skelbimo galiojimo laikas baigesi", "galiojimo laikas pasibaige", "skelbimas pasibaige",
    "skelbimas isimtas", "skelbimas nerastas", "darbo skelbimas nebegalioja",
    "this job ad has expired", "vacancy has expired", "job ad is no longer active",
    "this vacancy is no longer available", "ad has expired",
]
BLOCK_MARKERS = ["just a moment", "cf-chl", "challenge-platform", "attention required", "captcha"]


# ----------------------------------------------------------------- pagalbinės
def log(*a):
    print(*a, flush=True)


def norm(s: str) -> str:
    """Mažosios raidės be diakritikų – patogu lyginti ('Vadovas' == 'vadovas', 'š' == 's')."""
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in s if not unicodedata.combining(c)).lower()


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def parse_dt(s) -> datetime | None:
    if not s:
        return None
    s = str(s).strip()
    for fmt in (None, "%Y-%m-%d", "%Y.%m.%d", "%d.%m.%Y"):
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00")) if fmt is None else datetime.strptime(s[:10], fmt)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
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


class Fetcher:
    def __init__(self, delay: float):
        self.delay = delay
        self.session = http.Session()
        self._last = 0.0

    def get(self, url: str):
        """Grąžina (status, final_url, text). status=0 – tinklo klaida."""
        wait = self.delay - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.time()
        try:
            r = self.session.get(url, headers=HEADERS, timeout=30, allow_redirects=True, **HTTP_KW)
            return r.status_code, str(r.url), r.text or ""
        except Exception as e:  # noqa: BLE001
            log(f"  ! klaida {url}: {e}")
            return 0, url, ""


def is_blocked(status: int, text: str) -> bool:
    head = norm(text[:5000])
    return status in (403, 429, 503) or any(m in head for m in BLOCK_MARKERS) and "jobposting" not in head


# ----------------------------------------------------------- paieškos sąrašai
def _stems(q: str) -> list[str]:
    """'projektų vadovas' -> ['projekt', 'vadov'] – kad tiktų ir kitos linksnių galūnės."""
    words = [w for w in re.split(r"[^\w]+", norm(q)) if len(w) >= 3]
    return [w[: max(4, len(w) - 2)] for w in words]


def title_matches(title: str, queries: list[str]) -> bool:
    tokens = re.split(r"[^\w]+", norm(title))
    for q in queries:
        stems = _stems(q)
        if stems and all(any(t.startswith(s) for t in tokens) for s in stems):
            return True
    return False


def _job_key(link: str, m: re.Match | None) -> str:
    if m and m.re.groups >= 2 and m.group(2):
        return m.group(2)
    path = re.sub(r"[?#].*$", "", link).rstrip("/")
    nums = re.findall(r"\d{4,}", path)
    return nums[-1] if nums else hashlib.sha1(path.encode()).hexdigest()[:12]


def list_source(name: str, src: dict, queries: list[str], f: Fetcher,
                title_terms: list[str] | None = None) -> dict[str, str]:
    """Portalams be patikimos raktinių žodžių paieškos: peržiūri naujausių skelbimų sąrašą
    ir pasilieka tuos, kurių pavadinime yra filters.title_include_any žodis
    (jei jis tuščias – visi paieškos frazės žodžiai)."""
    found: dict[str, str] = {}
    auto = src.get("link_pattern", "auto") == "auto"
    pattern = None if auto else re.compile(src["link_pattern"], re.I)
    base_host = re.sub(r"^https?://(www\.)?", "", src["base"]).split("/")[0]
    for page in range(1, int(src.get("max_pages", 5)) + 1):
        url = src["list_url"].format(page=page, offset=(page - 1) * int(src.get("page_size", 30)))
        status, final_url, text = f.get(url)
        if status != 200 or is_blocked(status, text):
            log(f"  [{name}] sąrašas p.{page}: nepavyko (HTTP {status})")
            break
        soup = BeautifulSoup(text, "html.parser")
        candidates = []  # (nuoroda, pavadinimas)
        if auto:  # skelbimo pavadinimas – antraštė (h2/h3), nuoroda – joje arba aplink ją
            for h in soup.find_all(["h2", "h3"]):
                a = h.find("a", href=True) or h.find_parent("a", href=True)
                if not a:
                    parent = h.parent
                    for _ in range(3):
                        if parent is None:
                            break
                        a = parent.find("a", href=True)
                        if a:
                            break
                        parent = parent.parent
                if a:
                    candidates.append((urljoin(final_url, a["href"]), h.get_text(" ", strip=True), None))
        else:
            for a in soup.find_all("a", href=True):
                link = urljoin(final_url, a["href"])
                m = pattern.search(link)
                if m:
                    t = a.get_text(" ", strip=True)
                    if len(t) < 5 and a.parent is not None:
                        t = a.parent.get_text(" ", strip=True)[:300]
                    candidates.append((link, t, m))
        page_links, kept = set(), 0
        for link, title, m in candidates:
            if base_host not in link:
                continue
            page_links.add(link)
            key = f"{name}:{_job_key(link, m)}"
            ok = (any(has_term(norm(title), t) for t in title_terms) if title_terms
                  else title_matches(title, queries))
            if key not in found and ok:
                found[key] = link.split("#")[0]
                kept += 1
        log(f"  [{name}] sąrašas p.{page}: {len(page_links)} skelbimų, tinka {kept}")
        if not page_links:
            break
    return found


def search_source(name: str, src: dict, queries: list[str], cfg: dict, f: Fetcher) -> dict[str, str]:
    """Grąžina {job_id: url} visiems paieškoje rastiems skelbimams."""
    if src.get("list_url"):
        return list_source(name, src, queries, f, (cfg.get("filters") or {}).get("title_include_any"))
    found: dict[str, str] = {}
    pattern = re.compile(src["link_pattern"], re.I)
    page_size = int(src.get("page_size", 30))
    for q in queries:
        for page in range(1, int(cfg.get("max_pages_per_query", 3)) + 1):
            url = src["search_url"].format(q=quote_plus(q), page=page, offset=(page - 1) * page_size)
            status, _, text = f.get(url)
            if status != 200 or is_blocked(status, text):
                log(f"  [{name}] '{q}' p.{page}: nepavyko (HTTP {status}{', blokuota' if is_blocked(status, text) else ''})")
                break
            text = html.unescape(text).replace("\\/", "/")
            new = 0
            for m in pattern.finditer(text):
                link, jid = m.group(1), m.group(2)
                key = f"{name}:{jid}"
                if key not in found:
                    found[key] = urljoin(src["base"], link)
                    new += 1
            log(f"  [{name}] '{q}' p.{page}: +{new}")
            if new == 0:
                break
    return found


# ------------------------------------------------------ skelbimo išgavimas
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
    for br in soup.find_all(["br", "li", "p", "div", "h1", "h2", "h3", "h4"]):
        br.insert_before("\n")
    text = soup.get_text(" ")
    text = re.sub(r"[ \t\u00a0]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def _num(x) -> float | None:
    try:
        return float(str(x).replace(" ", "").replace("\u00a0", "").replace(",", "."))
    except (TypeError, ValueError):
        return None


SAL_RANGE = re.compile(r"(\d[\d \u00a0]{2,6})\s*(?:-|–|—|iki)\s*(\d[\d \u00a0]{2,6})\s*(?:€|eur)", re.I)
SAL_FROM = re.compile(r"(?:nuo|from)\s*(\d[\d \u00a0]{2,6})\s*(?:€|eur)", re.I)
SAL_SINGLE = re.compile(r"(\d[\d \u00a0]{2,6})\s*(?:€|eur)\s*(?:/\s*)?(?:mėn|men|per mėn|bruto|neto|gross|net)", re.I)


NET_RX = re.compile(r"i rankas|(?<!ne)atskaicius mokescius|po mokesciu|\bneto\b|\bnet salary|\bnet\b")
GROSS_RX = re.compile(r"neatskaicius mokesciu|pries mokescius|ant popieriaus|\bbruto\b|\bbrutto\b|\bgross\b")


def salary_type_of(text: str) -> str | None:
    """'bruto' / 'neto' / None. Pirmiausia žiūri šalia atlyginimo sumos."""
    nt = norm(text)
    m = re.search(r"\d[\d \u00a0]{2,6}\s*(?:€|eur)", nt)
    windows = [nt[max(0, m.start() - 120): m.end() + 120]] if m else []
    for w in windows + [nt]:
        g, n = GROSS_RX.search(w), NET_RX.search(w)
        if g and (not n or g.start() <= n.start()):
            return "bruto"
        if n:
            return "neto"
    return None


# --- 2026 m. Lietuvos mokesčiai (atnaujinkite pasikeitus įstatymams) ---
SODRA_EMPLOYEE = 0.195      # darbuotojo VSD + PSD įmokos
GPM_RATE = 0.20             # GPM iki 36 VDU per metus
NPD_MAX, MMA = 747.0, 1153.0


def gross_to_net(g: float | None) -> float | None:
    """Mėnesio atlyginimas 'ant popieriaus' -> 'į rankas' (be pensijų kaupimo 3 %)."""
    if g is None:
        return None
    npd = NPD_MAX if g <= MMA else max(0.0, NPD_MAX - 0.49 * (g - MMA))
    return round(g - g * SODRA_EMPLOYEE - max(0.0, g - npd) * GPM_RATE)


def add_net_salary(job: dict):
    """Užpildo net_min / net_max (EUR/mėn. į rankas). Jei tipas nežinomas – laikoma, kad bruto
    (Lietuvoje skelbimuose dažniausiai nurodoma suma neatskaičius mokesčių)."""
    for src_k, dst_k in (("salary_min", "net_min"), ("salary_max", "net_max")):
        v = monthly(job.get(src_k), job.get("salary_period"))
        job[dst_k] = v if (v is None or job.get("salary_type") == "neto") else gross_to_net(v)
    job["net_estimated"] = job.get("salary_type") != "neto" and job.get("net_min") is not None


def extract_salary(jp: dict | None, text: str) -> dict:
    out = {"salary_min": None, "salary_max": None, "salary_period": "mėn.", "salary_type": None}
    if jp and isinstance(jp.get("baseSalary"), dict):
        bs = jp["baseSalary"]
        v = bs.get("value", {})
        if isinstance(v, dict):
            out["salary_min"] = _num(v.get("minValue")) or _num(v.get("value"))
            out["salary_max"] = _num(v.get("maxValue")) or out["salary_min"]
            unit = norm(str(v.get("unitText", "")))
        else:
            out["salary_min"] = out["salary_max"] = _num(v)
            unit = ""
        if "hour" in unit:
            out["salary_period"] = "val."
    if out["salary_min"] is None:
        t = text[:20000]
        m = SAL_RANGE.search(t)
        if m:
            out["salary_min"], out["salary_max"] = _num(m.group(1)), _num(m.group(2))
        elif (m := SAL_FROM.search(t)) or (m := SAL_SINGLE.search(t)):
            out["salary_min"] = _num(m.group(1))
        if m:
            around = norm(t[max(0, m.start() - 40): m.end() + 40])
            if re.search(r"/\s*val|per val|/\s*h\b|hour", around):
                out["salary_period"] = "val."
    out["salary_type"] = salary_type_of(text[:20000])
    # atmetam nerealius skaičius (pvz. telefono nr. dalis)
    for k in ("salary_min", "salary_max"):
        if out[k] is not None and not (3 <= out[k] <= 50000):
            out[k] = None
    if out["salary_min"] and out["salary_max"] and out["salary_max"] < out["salary_min"]:
        out["salary_min"], out["salary_max"] = out["salary_max"], out["salary_min"]
    return out


SECTION_HEADS = r"(reikalavimai[^\n]{0,30}|ko tikimes[^\n]{0,30}|mes tikimes[^\n]{0,30}|ko mes tikimes[^\n]{0,20}|requirements[^\n]{0,30}|what we expect[^\n]{0,20}|we expect[^\n]{0,20}|you have[^\n]{0,20})"
NEXT_HEADS = r"(siulome|mes siulome|ka mes siulome|atlyginimas|we offer|what we offer|benefits|apie mus|apie imone|about us|funkcijos|darbo pobudis|responsibilities)"


def extract_requirements(text: str, limit: int = 6) -> list[str]:
    lines = [l.strip(" •·-–*\t") for l in text.split("\n")]
    out, inside = [], False
    for l in lines:
        nl = norm(l)
        if not l:
            continue
        if re.match(SECTION_HEADS, nl) and len(l) < 60:
            inside = True
            continue
        if inside:
            if re.match(NEXT_HEADS, nl) and len(l) < 60:
                break
            if 8 < len(l) < 250:
                out.append(l)
            if len(out) >= limit:
                break
    return out


ACTIVITY_HINTS = re.compile(
    r"(apie mus|apie imone|apie kompanija|imone yra|imone uzsiima|uzsiima|specializuojasi|gamina|"
    r"teikia .{0,40}paslaug|veikiame|veikianti|lyderis|lyderiu|grupe|about us|is a leading|"
    r"we are a|company is|specialises|specializes|provides)", re.I)


def extract_company_activity(jp: dict | None, text: str) -> str | None:
    if jp:
        org = jp.get("hiringOrganization")
        if isinstance(org, dict) and org.get("description"):
            return html_to_text(org["description"])[:350]
    for para in text.split("\n"):
        p = para.strip()
        if 40 < len(p) < 700 and ACTIVITY_HINTS.search(norm(p)):
            return p[:350]
    return None


def extract_job(url: str, page_html: str) -> dict:
    soup = BeautifulSoup(page_html, "html.parser")
    jp = find_jobposting(soup)

    def meta(prop):
        t = soup.find("meta", attrs={"property": prop}) or soup.find("meta", attrs={"name": prop})
        return t.get("content", "").strip() if t else ""

    title = (jp or {}).get("title") or meta("og:title") or (soup.h1.get_text(" ", strip=True) if soup.h1 else "")
    org = (jp or {}).get("hiringOrganization")
    company = org.get("name") if isinstance(org, dict) else (org if isinstance(org, str) else None)

    city = None
    loc = (jp or {}).get("jobLocation")
    locs = loc if isinstance(loc, list) else [loc] if loc else []
    cities = []
    for l in locs:
        if isinstance(l, dict):
            addr = l.get("address") or {}
            c = addr.get("addressLocality") if isinstance(addr, dict) else None
            if c and c not in cities:
                cities.append(c)
    if (jp or {}).get("jobLocationType") == "TELECOMMUTE":
        cities.append("Nuotoliu")
    city = ", ".join(cities) or None

    if jp and jp.get("description"):
        desc = html_to_text(jp["description"])
    else:
        for t in soup(["script", "style", "nav", "header", "footer", "noscript"]):
            t.decompose()
        main = soup.find("main") or soup.find("article") or soup.body or soup
        desc = html_to_text(str(main))
    desc = desc[:15000]

    job = {
        "url": url,
        "title": html.unescape(title or "").strip()[:200],
        "company": html.unescape(company or "").strip() or None,
        "city": city,
        "posted_at": (parse_dt((jp or {}).get("datePosted")) and iso(parse_dt(jp["datePosted"]))) or None,
        "valid_through": (parse_dt((jp or {}).get("validThrough")) and iso(parse_dt(jp["validThrough"]))) or None,
        "employment_type": (jp or {}).get("employmentType"),
        "company_activity": extract_company_activity(jp, desc),
        "requirements": extract_requirements(desc),
        "_text": desc,
        "_has_jsonld": jp is not None,
    }
    if isinstance(job["employment_type"], list):
        job["employment_type"] = ", ".join(map(str, job["employment_type"]))
    if not job["company"] and job["title"] and " - " in job["title"]:
        # dažnas og:title formatas: "Pozicija - Įmonė"
        job["title"], job["company"] = [s.strip() for s in job["title"].rsplit(" - ", 1)]
    job.update(extract_salary(jp, desc))
    return job


# --------------------------------------------------------------- filtrai
def monthly(v, period):
    if v is None:
        return None
    return v * 168 if period == "val." else v


def has_term(text_norm: str, term: str) -> bool:
    """Ar tekste yra žodis, prasidedantis 'term' (pvz. 'atrank' -> atrankos, atrankų;
    'hr' netiks žodžiui 'chrome')."""
    return re.search(r"(?<![a-z0-9])" + re.escape(norm(term)), text_norm) is not None


def flag_terms(job: dict, cfg: dict):
    """Prioritetų žymės (pvz. vokiečių kalba, nuotolinis darbas)."""
    blob = norm(" ".join(str(job.get(k) or "") for k in ("title", "city", "employment_type", "_text")))
    job["flags"] = [name for name, terms in (cfg.get("priority_flags") or {}).items()
                    if any(has_term(blob, t) for t in terms)]


def passes_filters(job: dict, flt: dict) -> tuple[bool, str]:
    title = norm(job.get("title", ""))
    blob = norm(" ".join(str(job.get(k) or "") for k in ("title", "company", "city", "_text")))
    if (w := flt.get("title_include_any")) and not any(has_term(title, x) for x in w):
        return False, "pavadinime nėra reikiamų žodžių"
    if (w := flt.get("include_any")) and not any(has_term(blob, x) for x in w):
        return False, "nėra nė vieno reikiamo žodžio"
    if (w := flt.get("include_all")) and not all(has_term(blob, x) for x in w):
        return False, "trūksta privalomų žodžių"
    if (w := flt.get("exclude_any")) and any(has_term(blob, x) for x in w):
        return False, "yra draudžiamas žodis"
    if (w := flt.get("title_exclude_any")) and any(has_term(title, x) for x in w):
        return False, "pavadinime yra draudžiamas žodis"
    if (w := flt.get("cities")):
        place = norm((job.get("city") or "") + " " + job.get("_text", "")[:3000])
        if not any(has_term(place, c) for c in w):
            return False, "netinka miestas"
    min_net = float(flt.get("min_net_salary") or 0)
    if min_net:
        add_net_salary(job)
        top = job.get("net_max") or job.get("net_min")
        if top is None and not flt.get("allow_missing_salary", True):
            return False, "nenurodytas atlyginimas"
        if top is not None and top < min_net:
            return False, f"per mažas atlyginimas (~{top:.0f} € į rankas)"
    return True, ""


# --------------------------------------------------------- AI santrauka
AI_PROMPT = """Iš šio darbo skelbimo išgauk informaciją. Atsakyk TIK JSON objektu, be jokio kito teksto:
{{"pozicija": str, "imone": str|null, "imones_veikla": str|null (1 sakinys: kuo užsiima samdanti įmonė; jei skelbime nenurodyta – null),
"atlyginimas_nuo": number|null, "atlyginimas_iki": number|null, "atlyginimo_periodas": "mėn."|"val."|null, "atlyginimo_tipas": "bruto"|"neto"|null,
"miestas": str|null, "darbo_forma": str|null (pvz. "pilnas etatas, hibridinis"),
"pagrindiniai_reikalavimai": [iki 5 trumpų punktų], "santrauka": str (2 sakiniai lietuviškai: ką reikės daryti ir kam skelbimas tinka)}}
Visas reikšmes rašyk lietuviškai, net jei skelbimas angliškas.

Pavadinimas: {title}
Įmonė: {company}
Skelbimas:
{text}"""


def ai_summarize(job: dict, model: str) -> dict | None:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return None
    import requests  # paprastas HTTP klientas API kvietimui
    body = {
        "model": model,
        "max_tokens": 900,
        "messages": [{"role": "user", "content": AI_PROMPT.format(
            title=job.get("title"), company=job.get("company") or "-", text=job.get("_text", "")[:8000])}],
    }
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


def apply_ai(job: dict, ai: dict):
    if not ai:
        return
    def take(field, val):
        if val not in (None, "", []):
            job[field] = val
    take("title", ai.get("pozicija"))
    take("company", ai.get("imone"))
    take("company_activity", ai.get("imones_veikla"))
    take("city", ai.get("miestas"))
    take("employment_type", ai.get("darbo_forma"))
    take("requirements", ai.get("pagrindiniai_reikalavimai"))
    take("summary", ai.get("santrauka"))
    if ai.get("atlyginimas_nuo") or ai.get("atlyginimas_iki"):
        job["salary_min"] = _num(ai.get("atlyginimas_nuo"))
        job["salary_max"] = _num(ai.get("atlyginimas_iki")) or job["salary_min"]
        take("salary_period", ai.get("atlyginimo_periodas"))
        take("salary_type", ai.get("atlyginimo_tipas"))
    job["ai"] = True


# ------------------------------------------------- aktyvumo patikrinimas
def check_active(job: dict, f: Fetcher) -> str:
    """'active' | 'inactive' | 'unknown' (blokuota / tinklo klaida – nieko nedarom)."""
    vt = parse_dt(job.get("valid_through"))
    if vt and vt < now_utc() - timedelta(hours=12):
        return "inactive"
    status, final_url, text = f.get(job["url"])
    if status in (404, 410):
        return "inactive"
    if status == 0 or is_blocked(status, text) or status >= 500:
        return "unknown"
    jid = job["id"].split(":", 1)[1]
    path = lambda u: re.sub(r"^https?://(www\.)?", "", re.sub(r"[?#].*$", "", u)).rstrip("/")
    if jid not in final_url and path(final_url) != path(job["url"]):
        return "inactive"  # nukreipė į paiešką / pagrindinį puslapį
    soup = BeautifulSoup(text, "html.parser")
    jp = find_jobposting(soup)
    if jp:
        vt = parse_dt(jp.get("validThrough"))
        if vt and vt < now_utc() - timedelta(hours=12):
            return "inactive"
        return "active"
    body = norm(soup.get_text(" ")[:30000])
    if any(m in body for m in EXPIRED_MARKERS):
        return "inactive"
    return "active"


# -------------------------------------------------------------- pagrindinis
def main():
    cfg = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    tz = ZoneInfo(cfg.get("timezone", "Europe/Vilnius"))
    flt = cfg.get("filters", {}) or {}
    f = Fetcher(float(cfg.get("request_delay_sec", 1.5)))
    now = now_utc()

    db = load_json(JOBS_PATH, {"jobs": []})
    jobs: dict[str, dict] = {j["id"]: j for j in db.get("jobs", [])}
    rejected: dict[str, str] = load_json(STATE_PATH, {})
    first_run = not jobs and not rejected

    # 1. Paieška portaluose
    found: dict[str, str] = {}
    ok_sources = set()
    for name, src in (cfg.get("sources") or {}).items():
        if not src.get("enabled"):
            continue
        log(f"== {name}")
        res = search_source(name, src, cfg.get("queries", []), cfg, f)
        if res:
            ok_sources.add(name)
        found.update(res)
    log(f"Paieškoje rasta: {len(found)}")

    # 2. Naujų skelbimų apdorojimas
    new_ids = [k for k in found if k not in jobs and k not in rejected]
    added = 0
    for jid in new_ids[: int(cfg.get("max_new_details_per_run", 120))]:
        url = found[jid]
        status, final_url, text = f.get(url)
        if status != 200 or is_blocked(status, text):
            log(f"  - {jid}: nepavyko atidaryti (HTTP {status}), bandysim kitą kartą")
            continue
        job = extract_job(final_url or url, text)
        job["id"], job["source"] = jid, jid.split(":")[0]
        ok, why = passes_filters(job, flt)
        if not ok:
            rejected[jid] = iso(now)
            log(f"  x {jid} {job['title'][:60]!r}: {why}")
            continue
        if (cfg.get("ai_summary") or {}).get("enabled", True):
            apply_ai(job, ai_summarize(job, cfg["ai_summary"].get("model", "claude-haiku-5-5")))
        job.setdefault("summary", None)
        add_net_salary(job)          # perskaičiuojama ir po AI patikslinimo
        if job.get("ai"):            # AI galėjo patikslinti atlyginimą – patikrinam dar kartą
            ok, why = passes_filters(job, flt)
            if not ok:
                rejected[jid] = iso(now)
                log(f"  x {jid} {job['title'][:60]!r}: {why} (po AI)")
                continue
        flag_terms(job, cfg)
        job["first_seen"] = iso(now)
        if first_run and job.get("posted_at"):
            job["first_seen"] = job["posted_at"]  # pirmą kartą – skelbimo data, kad viskas nebūtų „šiandien“
        job["last_seen"] = job["last_checked"] = iso(now)
        job.pop("_text", None)
        job.pop("_has_jsonld", None)
        jobs[jid] = job
        added += 1
        log(f"  + {jid} {job['title'][:70]!r} | {job.get('company')}")

    # 3. Esamų skelbimų aktyvumas
    for jid in found:
        if jid in jobs:
            jobs[jid]["last_seen"] = jobs[jid]["last_checked"] = iso(now)
    recheck_after = timedelta(hours=float(cfg.get("recheck_after_hours", 6)))
    to_check = sorted(
        (j for j in jobs.values() if j["id"] not in found
         and now - (parse_dt(j.get("last_checked")) or now - recheck_after * 2) >= recheck_after),
        key=lambda j: j.get("last_checked") or "")
    removed = 0
    for j in to_check[: int(cfg.get("max_rechecks_per_run", 150))]:
        st = check_active(j, f)
        if st == "inactive":
            jobs.pop(j["id"], None)
            removed += 1
            log(f"  - pašalintas (nebeaktyvus): {j['id']} {j['title'][:60]!r}")
        elif st == "active":
            j["last_checked"] = iso(now)
    # skelbimai, kurių šaltinis ilgai nebeveikia ar kurie labai seni
    max_age = timedelta(days=int(cfg.get("archive_max_age_days", 60)))
    for jid, j in list(jobs.items()):
        first = parse_dt(j.get("posted_at")) or parse_dt(j.get("first_seen")) or now
        if now - first > max_age:
            jobs.pop(jid)
            removed += 1
    rejected = {k: v for k, v in rejected.items() if now - (parse_dt(v) or now) < timedelta(days=45)}

    # 4. Įrašymas
    out = sorted(jobs.values(), key=lambda j: j.get("first_seen") or "", reverse=True)
    save_json(JOBS_PATH, {
        "updated_at": iso(now),
        "timezone": str(tz),
        "queries": cfg.get("queries", []),
        "sources_ok": sorted(ok_sources),
        "priority_flags": list((cfg.get("priority_flags") or {}).keys()),
        "jobs": out,
    })
    save_json(STATE_PATH, rejected)
    log(f"Baigta: +{added} naujų, -{removed} pašalinta, iš viso {len(out)}.")
    if cfg.get("sources") and not ok_sources:
        log("ĮSPĖJIMAS: nė vienas portalas negrąžino rezultatų (galbūt blokuojama).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
