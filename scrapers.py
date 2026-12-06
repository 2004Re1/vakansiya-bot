"""
Scrapers: one function per job site.

Every scraper returns a list of vacancies. Each vacancy is a dict with the same keys:
    title    job title
    company  company name ("" if the site does not show it)
    date     posting date as "YYYY-MM-DD", or None if the site shows no date
    salary   salary text, or None if no salary is listed
    url      link to the original posting
    site     site name, for example "boss.az"

Because every scraper returns the same format, you can fix or add one site
without touching the others. To add a site, write a new function below, add it
to SCRAPERS at the bottom of this file, and add its name to ENABLED_SITES in
config.py.

How each site was checked (in a real browser, December 2026):
  jobsearch.az  JSON API, IT category filter (categories=1076)
  smartjob.az   JSON API that the page uses to load its list
  busy.az       JSON API that the page uses to load its list
  work.az       vacancy data embedded in the page's HTML
  boss.az       HTML with stable data-cy test attributes
  cyberjob.az   plain HTML
  hellojob.az   plain HTML
  glorri.az     JSON API that the page uses to load its list
  careers.bir.az  Kapital Bank's HR API that the page uses, filtered to IT
Anything I could not confirm is marked with "# VERIFY".
"""

import json
import logging
import re
import time
from datetime import date, datetime, timedelta
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

import config

log = logging.getLogger("scrapers")


class SiteError(Exception):
    """A site answered, but not with anything we could use."""


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

class Client:
    """Makes requests to one site with a browser-like User-Agent, a timeout,
    and a pause between requests so we never hammer the server."""

    def __init__(self, referer=None):
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": config.USER_AGENT,
            "Accept-Language": "az,en;q=0.8,ru;q=0.6",
        })
        if referer:
            self.session.headers["Referer"] = referer
        self._last_request = 0.0

    def get(self, url, params=None, headers=None):
        wait = config.PAUSE_BETWEEN_REQUESTS - (time.monotonic() - self._last_request)
        if wait > 0:
            time.sleep(wait)
        self._last_request = time.monotonic()
        response = self.session.get(url, params=params, headers=headers,
                                    timeout=config.REQUEST_TIMEOUT)
        response.raise_for_status()
        return response

    def get_json(self, url, params=None, headers=None):
        response = self.get(url, params=params, headers=headers)
        try:
            return response.json()
        except ValueError:
            raise SiteError(f"expected JSON but got {response.headers.get('content-type')} "
                            f"from {response.url}") from None

    def get_soup(self, url, params=None):
        response = self.get(url, params=params)
        return BeautifulSoup(response.text, "html.parser")


def today_baku():
    return datetime.now(config.BAKU_TZ).date()


def cutoff_date():
    """Vacancies posted before this date are too old."""
    return today_baku() - timedelta(days=config.MAX_AGE_DAYS)


def clean(text):
    """Collapse spaces and line breaks into single spaces."""
    if text is None:
        return ""
    return re.sub(r"\s+", " ", str(text)).strip()


def text_of(parent, selector):
    """Text of the first element matching a CSS selector, or ""."""
    element = parent.select_one(selector)
    return clean(element.get_text(" ")) if element else ""


def az_lower(text):
    # Python lowercases "İ" to "i" plus a combining dot, so replace it first.
    return text.replace("İ", "i").replace("I", "ı").lower()


AZ_MONTHS = {
    "yanvar": 1, "fevral": 2, "mart": 3, "aprel": 4, "may": 5, "iyun": 6,
    "iyul": 7, "avqust": 8, "sentyabr": 9, "oktyabr": 10, "noyabr": 11, "dekabr": 12,
}
AZ_MONTHS_SHORT = {
    "yan": 1, "fev": 2, "mar": 3, "apr": 4, "may": 5, "iyn": 6,
    "iyl": 7, "avq": 8, "sen": 9, "okt": 10, "noy": 11, "dek": 12,
}


def month_number(word):
    for name, number in AZ_MONTHS.items():
        if word.startswith(name):
            return number
    return AZ_MONTHS_SHORT.get(word.rstrip(".")[:3])


def parse_date(text, today=None):
    """Turn the date formats used by these sites into "YYYY-MM-DD".
    Handles: ISO timestamps, "Bu gün", "Dünən", "3 gün əvvəl", "5 saat əvvəl",
    "04.12.2026", "26 noyabr 2026", "04 dekabr", "2 dek".
    Returns None if the text is not a date."""
    if not text:
        return None
    today = today or today_baku()
    raw = clean(text)
    s = az_lower(raw)

    # ISO timestamps, e.g. "2026-12-04T10:28:23.000Z" or "2027-01-03 00:00:00"
    if re.match(r"^\d{4}-\d{2}-\d{2}", raw):
        try:
            moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return raw[:10]
        if moment.tzinfo:
            moment = moment.astimezone(config.BAKU_TZ)
        return moment.date().isoformat()

    if "bu gün" in s or "bugün" in s or "bu gun" in s:
        return today.isoformat()
    if "dünən" in s or "dunen" in s:
        return (today - timedelta(days=1)).isoformat()

    # "3 gün əvvəl", "5 saat əvvəl", "2 həftə əvvəl", "1 ay əvvəl"
    m = re.search(r"(\d+)\s*([^\d\s]+)\s+(?:əvvəl|evvel)", s)
    if m:
        amount, unit = int(m.group(1)), m.group(2)
        if unit.startswith(("dəq", "deq", "san", "saat")):
            return today.isoformat()
        if unit.startswith(("gün", "gun")):
            return (today - timedelta(days=amount)).isoformat()
        if unit.startswith(("həftə", "hefte")):
            return (today - timedelta(weeks=amount)).isoformat()
        if unit.startswith("ay"):
            return (today - timedelta(days=30 * amount)).isoformat()

    # "04.12.2026", "04/12/2026"
    m = re.search(r"\b(\d{1,2})[./](\d{1,2})[./](\d{4})\b", s)
    if m:
        try:
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1))).isoformat()
        except ValueError:
            return None

    # "26 noyabr 2026", "04 dekabr", "2 dek"
    for m in re.finditer(r"\b(\d{1,2})\s+([a-zəöüğışç]+)\.?(?:\s+(\d{4}))?", s):
        month = month_number(m.group(2))
        if not month:
            continue
        try:
            if m.group(3):
                return date(int(m.group(3)), month, int(m.group(1))).isoformat()
            # No year shown: use this year, or last year if that date is in the future.
            guess = date(today.year, month, int(m.group(1)))
            if guess > today + timedelta(days=1):
                guess = date(today.year - 1, month, int(m.group(1)))
            return guess.isoformat()
        except ValueError:
            return None
    return None


NEGOTIABLE_WORDS = ("razılaşma", "razilasma", "müzakirə", "muzakire", "negotiable", "договор")


def clean_salary(text):
    """Salary text, or None when no amount is listed.
    "By agreement" (Razılaşma ilə) counts as no salary, to keep messages short."""
    s = clean(text)
    if not s or s in ("0", "-"):
        return None
    if any(word in az_lower(s) for word in NEGOTIABLE_WORDS):
        return None
    if re.fullmatch(r"\d+(?:[.,]\d+)?", s):
        s += " AZN"
    return s


def salary_range(low, high):
    """Build salary text from minimum/maximum numbers (0 or None = unknown)."""
    if low and high:
        return f"{low}–{high} AZN" if low != high else f"{low} AZN"
    if low:
        return f"{low} AZN-dən"
    if high:
        return f"{high} AZN-dək"
    return None


def make_vacancy(site, title, company, posted, salary, url):
    """Build a vacancy in the common format."""
    return {
        "title": clean(title)[:200],
        "company": clean(company)[:120],
        "date": posted,
        "salary": salary,
        "url": url,
        "site": site,
    }


def reached_old_vacancies(page):
    """True when the LAST dated vacancy on a page is older than MAX_AGE_DAYS.
    We look at the last one because pinned or premium ads at the top of a
    list can be older than the rest of the page."""
    dated = [v["date"] for v in page if v["date"]]
    return bool(dated) and dated[-1] < cutoff_date().isoformat()


def find_dict_list(data, required_keys):
    """Search JSON for the first list of objects that have all required keys."""
    if isinstance(data, list):
        if data and all(isinstance(x, dict) for x in data) and \
                all(k in data[0] for k in required_keys):
            return data
        for x in data:
            found = find_dict_list(x, required_keys)
            if found is not None:
                return found
    elif isinstance(data, dict):
        for value in data.values():
            found = find_dict_list(value, required_keys)
            if found is not None:
                return found
    return None


def next_page_objects(html, required_keys):
    """Read the JSON data that Next.js pages embed in their HTML
    (the self.__next_f.push(...) scripts) and return every object that has
    all the required keys."""
    chunks = re.findall(r'self\.__next_f\.push\(\[1,\s*("(?:[^"\\]|\\.)*")\]\)', html)
    text = "".join(json.loads(chunk) for chunk in chunks)
    decoder = json.JSONDecoder()
    found = []
    for match in re.finditer(r'\{"id":', text):
        try:
            obj, _ = decoder.raw_decode(text, match.start())
        except ValueError:
            continue
        if isinstance(obj, dict) and all(k in obj for k in required_keys):
            found.append(obj)
    return found


# ---------------------------------------------------------------------------
# 1. jobsearch.az
# ---------------------------------------------------------------------------
# jobsearch.az/vacancies lists every kind of job. We filter it to IT with the
# site's own category parameter: categories=1076 is the category
# "İT, Proqram Təminatı və Məlumat Analitikası". I found it by choosing that
# category on the site and watching the request the page sent.

JOBSEARCH_API = "https://jobsearch.az/api-az/vacancies-az"
JOBSEARCH_IT_CATEGORY = "1076"


def scrape_jobsearch():
    site = "jobsearch.az"
    client = Client(referer="https://jobsearch.az/vacancies")
    headers = {
        "Accept": "application/json, text/plain, */*",
        # VERIFY: without this header the server may return its web page instead of JSON.
        "X-Requested-With": "XMLHttpRequest",
    }
    url = JOBSEARCH_API
    params = {"hl": "az", "q": "", "posted_date": "", "seniority": "",
              "categories": JOBSEARCH_IT_CATEGORY, "industries": "", "ads": "",
              "location": "", "job_type": "", "salary": "", "order_by": ""}
    vacancies = []
    for _ in range(config.MAX_PAGES):
        data = client.get_json(url, params=params, headers=headers)
        page = []
        for item in data.get("items") or []:
            slug = item.get("slug")
            page.append(make_vacancy(
                site,
                item.get("title"),
                (item.get("company") or {}).get("title"),
                parse_date(item.get("created_at")),
                clean_salary(item.get("salary")),
                f"https://jobsearch.az/vacancies/{slug}" if slug else None,
            ))
        vacancies += page
        next_link = data.get("next")
        if not page or not next_link or reached_old_vacancies(page):
            break
        # "next" points to another host; the website sends the same query to
        # jobsearch.az/api-az, so we do the same.
        url = JOBSEARCH_API + "?" + urlsplit(next_link).query
        params = None
    return vacancies


# ---------------------------------------------------------------------------
# 2. smartjob.az
# ---------------------------------------------------------------------------
# The list page is drawn by JavaScript; the data comes from /api/jobs.

SMARTJOB_PAGE = ("https://smartjob.az/vakansiyalar?mainCategory="
                 "IT%20%26%20Development%20(Proqramla%C5%9Fd%C4%B1rma)")
SMARTJOB_API = "https://smartjob.az/api/jobs"
SMARTJOB_CATEGORY = "IT & Development (Proqramlaşdırma)"


def scrape_smartjob():
    site = "smartjob.az"
    client = Client(referer=SMARTJOB_PAGE)
    vacancies = []
    for page_number in range(1, config.MAX_PAGES + 1):
        data = client.get_json(
            SMARTJOB_API,
            params={"page": page_number, "limit": 20, "mainCategory": SMARTJOB_CATEGORY},
            headers={"Accept": "application/json"},
        )
        page = []
        for job in data.get("jobs") or []:
            if job.get("isExpired"):
                continue
            slug = job.get("slug")
            page.append(make_vacancy(
                site,
                job.get("title"),
                job.get("company"),
                parse_date(job.get("publishedAt")) or parse_date(job.get("postedAt")),
                clean_salary(job.get("salary"))
                or salary_range(job.get("salaryMin"), job.get("salaryMax")),
                f"https://smartjob.az/vakansiyalar/{slug}" if slug else None,
            ))
        vacancies += page
        if not page or page_number >= (data.get("pageCount") or 1) \
                or reached_old_vacancies(page):
            break
    return vacancies


# ---------------------------------------------------------------------------
# 3. busy.az
# ---------------------------------------------------------------------------
# The list page is drawn by JavaScript; the data comes from /api/bff/api/vacancies.
# busy.az's robots.txt allows /api/ (but not the filtered page URL itself).

BUSY_PAGE = "https://busy.az/vacancies"
BUSY_API = "https://busy.az/api/bff/api/vacancies"
BUSY_CATEGORIES = ["12", "90", "92", "91", "105", "85"]   # same as the link you gave


def scrape_busy():
    site = "busy.az"
    client = Client(referer=BUSY_PAGE)
    vacancies = []
    for page_number in range(1, config.MAX_PAGES + 1):
        params = [("page", page_number), ("per_page", 24)]
        params += [("categories[]", c) for c in BUSY_CATEGORIES]
        data = client.get_json(BUSY_API, params=params, headers={"Accept": "application/json"})
        # VERIFY: each item's fields (id, slug, title, company.title, time) were
        # checked in the browser, but not the name of the list holding them,
        # so we search the response for it.
        items = find_dict_list(data, ("slug", "title")) or []
        page = []
        for item in items:
            company = item.get("company")
            if isinstance(company, dict):
                company = company.get("title") or company.get("name")
            page.append(make_vacancy(
                site,
                item.get("title"),
                company,
                parse_date(item.get("time") or item.get("created_at")),  # e.g. "3 saat əvvəl"
                clean_salary(item.get("salary")),
                f"https://busy.az/vacancy/{item.get('id')}/{item.get('slug')}",
            ))
        vacancies += page
        total = data.get("count") if isinstance(data, dict) else None
        per_page = (data.get("per_page") if isinstance(data, dict) else None) or 24
        if not page or reached_old_vacancies(page) or \
                (isinstance(total, int) and page_number * per_page >= total):
            break
    return vacancies


# ---------------------------------------------------------------------------
# 4. work.az
# ---------------------------------------------------------------------------
# The first 12 vacancies are inside the page's HTML as embedded Next.js data
# (title, slug, postDate, salary, employer). The site ignores "?page=2"; its
# "Daha çox yüklə" button calls api.work.az in a way I could not see, so only
# the first page is read (it usually covers about two weeks of IT vacancies).

WORK_URL = "https://www.work.az/vakansiyalar?categoryIds=26"
WORK_IT_CATEGORY = 26


def scrape_work():
    site = "work.az"
    client = Client(referer="https://www.work.az/")
    html = client.get(WORK_URL).text
    vacancies, seen_slugs = [], set()
    for obj in next_page_objects(html, ("slug", "title", "postDate")):
        if obj["slug"] in seen_slugs or obj.get("status", "ACTIVE") != "ACTIVE":
            continue
        category = obj.get("category") or {}
        if category.get("id") not in (None, WORK_IT_CATEGORY):
            continue
        seen_slugs.add(obj["slug"])
        # VERIFY: work.az posts many jobs from a shared account named "Vakansiyalar";
        # the real employer appears in the "seoTag" field.
        company = (obj.get("seoTag") or {}).get("name")
        if not company:
            poster = (obj.get("user") or {}).get("fullName") or ""
            company = "" if poster.lower() == "vakansiyalar" else poster
        salary = None if obj.get("salaryByAgreement") else \
            salary_range(obj.get("salaryMin"), obj.get("salaryMax"))
        vacancies.append(make_vacancy(site, obj["title"], company,
                                      parse_date(obj.get("postDate")), salary,
                                      "https://www.work.az/vakansiyalar/" + obj["slug"]))
    if vacancies:
        return vacancies

    # Fallback if the embedded data disappears: read the visible cards
    # (they show the title and date, but not the company).
    soup = BeautifulSoup(html, "html.parser")
    for link in soup.select('a[href^="/vakansiyalar/"]'):
        title = text_of(link, "h3")
        if not title:
            continue
        found_date = None
        for span in link.find_all("span"):
            found_date = parse_date(span.get_text(" "))
            if found_date:
                break
        vacancies.append(make_vacancy(site, title, "", found_date, None,
                                      urljoin("https://www.work.az", link["href"])))
    return vacancies


# ---------------------------------------------------------------------------
# 5. boss.az
# ---------------------------------------------------------------------------
# boss.az loads data with GraphQL, but its server-rendered HTML has stable
# "data-cy" test attributes, which is simpler and just as reliable.

BOSS_URL = "https://boss.az/search/vacancies"
BOSS_PARAMS = {"categoryIds": "38", "salaryFrom": "0", "salaryTo": "80000"}


def scrape_boss():
    site = "boss.az"
    client = Client(referer="https://boss.az/")
    vacancies, seen_urls = [], set()
    for page_number in range(1, config.MAX_PAGES + 1):
        params = dict(BOSS_PARAMS)
        if page_number > 1:
            params["page"] = page_number   # VERIFY: page parameter name (the IT list had only one page when checked)
        soup = client.get_soup(BOSS_URL, params=params)
        page = []
        for link in soup.select('a[href*="/vacancies/"]'):
            href = link.get("href", "")
            if not re.search(r"/vacancies/\d+/?$", href):   # skips resume cards
                continue
            url = urljoin("https://boss.az", href)
            if url in seen_urls:
                continue
            seen_urls.add(url)
            card = link.select_one('[data-cy="ad-card"]') or link
            page.append(make_vacancy(
                site,
                text_of(card, '[data-cy="ad-card-subtitle"]'),    # job title
                text_of(card, '[data-cy="ad-card-title"]'),       # company name
                parse_date(text_of(card, '[data-cy="ad-card-date"]')),  # "Bu gün, 20:32"
                clean_salary(text_of(card, '[data-cy="ad-card-salary"]')),
                url,
            ))
        vacancies += page
        if not page or reached_old_vacancies(page):
            break
    return vacancies


# ---------------------------------------------------------------------------
# 6. cyberjob.az   (an IT-only job site, so no category filter is needed)
# ---------------------------------------------------------------------------

CYBERJOB_URL = "https://cyberjob.az/vacancies"


def scrape_cyberjob():
    site = "cyberjob.az"
    client = Client(referer="https://cyberjob.az/")
    vacancies, seen_urls = [], set()
    for page_number in range(1, config.MAX_PAGES + 1):
        soup = client.get_soup(CYBERJOB_URL,
                               params={"page": page_number} if page_number > 1 else None)
        page = []
        for link in soup.select('a[href*="/vacancies/"]'):
            title = link.find(["h3", "h2"])
            if not title:
                continue
            url = urljoin("https://cyberjob.az", link["href"])
            if url in seen_urls:
                continue
            seen_urls.add(url)
            paragraphs = link.find_all("p")
            company = ""
            if paragraphs:   # first <p> holds <span>company</span><span>city</span>
                first_span = paragraphs[0].find("span")
                company = (first_span or paragraphs[0]).get_text(" ")
            salary = clean_salary(paragraphs[-1].get_text(" ")) if len(paragraphs) > 1 else None
            date_match = re.search(r"\d{2}\.\d{2}\.\d{4}", link.get_text(" "))
            page.append(make_vacancy(site, title.get_text(" "), company,
                                     parse_date(date_match.group(0)) if date_match else None,
                                     salary, url))
        vacancies += page
        if not page or reached_old_vacancies(page):
            break
    return vacancies


# ---------------------------------------------------------------------------
# 7. hellojob.az
# ---------------------------------------------------------------------------

HELLOJOB_URL = "https://www.hellojob.az/is-elanlari/texnologiya"


def scrape_hellojob():
    site = "hellojob.az"
    client = Client(referer="https://www.hellojob.az/")
    vacancies, seen_urls = [], set()
    for page_number in range(1, config.MAX_PAGES + 1):
        soup = client.get_soup(HELLOJOB_URL,
                               params={"page": page_number} if page_number > 1 else None)
        page = []
        for item in soup.select(".vacancies__item"):
            link = item.select_one('a[href*="/vakansiya/"]')
            if not link:
                continue
            url = urljoin("https://www.hellojob.az", link["href"])
            if url in seen_urls:
                continue
            seen_urls.add(url)
            posted = None   # e.g. "04 dekabr" in the info list, or "Bu gün"
            for element in item.select(".vacancies__info__item, .vacancies__meta-left span"):
                posted = parse_date(element.get_text(" "))
                if posted:
                    break
            page.append(make_vacancy(
                site,
                text_of(item, ".vacancies__title"),
                text_of(item, ".vacancies__company-name"),
                posted,
                clean_salary(text_of(item, ".vacancies__price")),
                url,
            ))
        vacancies += page
        if not page or reached_old_vacancies(page):
            break
    return vacancies


# ---------------------------------------------------------------------------
# 8. glorri.az
# ---------------------------------------------------------------------------
# The page loads its list from /api/jobs/public (allowed by glorri's robots.txt).
# "science-technology-engineering" is the same filter as the link you gave
# (IT, programming, data analysis, science/engineering).

GLORRI_API = "https://jobs.glorri.az/api/jobs/public"
GLORRI_FUNCTION = "science-technology-engineering"
GLORRI_PAGE_SIZE = 18


def scrape_glorri():
    site = "glorri.az"
    client = Client(referer="https://jobs.glorri.az/?jobFunctions=" + GLORRI_FUNCTION)
    vacancies = []
    for page_number in range(config.MAX_PAGES):
        params = [("jobFunctions[]", GLORRI_FUNCTION),
                  ("offset", page_number * GLORRI_PAGE_SIZE), ("limit", GLORRI_PAGE_SIZE)]
        data = client.get_json(GLORRI_API, params=params, headers={"Accept": "application/json"})
        items = data.get("entities") or []
        page = []
        for job in items:
            if job.get("isProAd"):
                continue   # paid "Pro" ads appear in every category, even non-IT ones
            company = job.get("company") or {}
            slug, company_slug = job.get("slug"), company.get("slug")
            page.append(make_vacancy(
                site,
                job.get("title"),
                company.get("name"),
                parse_date(job.get("postedDate")),
                None,   # the list shows no salary
                f"https://jobs.glorri.az/vacancies/{company_slug}/{slug}"
                if slug and company_slug else None,
            ))
        vacancies += page
        if len(items) < GLORRI_PAGE_SIZE or reached_old_vacancies(page):
            break
    return vacancies


# ---------------------------------------------------------------------------
# 9. careers.bir.az   (Kapital Bank group: Bir, Birbank, m10, Birmarket ...)
# ---------------------------------------------------------------------------
# The page loads its list from Kapital Bank's HR API. These "FieldIds" are the
# site's own IT directions: 19 Kibertəhlükəsizlik, 37 İT proqramlaşdırma,
# 38 İnformasiya texnologiyaları, 40 Datanın idarə edilməsi.
# The list shows no posting date (only a deadline), so the bot uses the day it
# first saw each vacancy (shown with "~").

BIR_API = "https://apihr.kapitalbank.az/api/Vacancy/vacancies"
BIR_IT_FIELDS = ["19", "37", "38", "40"]
BIR_PAGE_SIZE = 16


def scrape_bir():
    site = "careers.bir.az"
    client = Client(referer="https://careers.bir.az/vacancies")
    today = today_baku().isoformat()
    vacancies = []
    for page_number in range(config.MAX_PAGES):
        params = [("Skip", page_number * BIR_PAGE_SIZE), ("Take", BIR_PAGE_SIZE),
                  ("SortField", "id"), ("OrderBy", "true")]
        params += [("FieldIds", field) for field in BIR_IT_FIELDS]
        data = client.get_json(BIR_API, params=params,
                               headers={"Accept": "application/json",
                                        "Origin": "https://careers.bir.az"})
        # VERIFY: each vacancy's fields (id, header, endDate, companyDto.displayName)
        # were checked in the browser, but not the name of the list holding them,
        # so we search the response for it.
        items = find_dict_list(data, ("id", "header")) or []
        for item in items:
            if (item.get("endDate") or "9999")[:10] < today:
                continue   # application deadline has passed
            company = (item.get("companyDto") or {}).get("displayName") or "Kapital Bank"
            vacancies.append(make_vacancy(site, item.get("header"), company, None, None,
                                          f"https://careers.bir.az/vacancies/{item.get('id')}"))
        if len(items) < BIR_PAGE_SIZE:
            break
    return vacancies


# ---------------------------------------------------------------------------
# Registry: site name -> scraper function
# ---------------------------------------------------------------------------

SCRAPERS = {
    "jobsearch.az": scrape_jobsearch,
    "smartjob.az": scrape_smartjob,
    "busy.az": scrape_busy,
    "work.az": scrape_work,
    "boss.az": scrape_boss,
    "cyberjob.az": scrape_cyberjob,
    "hellojob.az": scrape_hellojob,
    "glorri.az": scrape_glorri,
    "careers.bir.az": scrape_bir,
}


def run_site(name):
    """Run one scraper, drop broken rows and duplicates.
    Raises an error if nothing usable was found."""
    vacancies, seen = [], set()
    for v in SCRAPERS[name]():
        if not v["title"]:
            continue
        key = v["url"] or (v["title"], v["company"])
        if key in seen:
            continue
        seen.add(key)
        vacancies.append(v)
    if not vacancies:
        raise SiteError("0 vacancies found - the page layout may have changed")
    return vacancies


def run_all(names):
    """Run several scrapers. One failing site never stops the others.
    Returns {name: {"ok": bool, "vacancies": [...], "error": str or None}}."""
    results = {}
    for name in names:
        if name not in SCRAPERS:
            log.error("[%s] no scraper with this name in SCRAPERS", name)
            results[name] = {"ok": False, "vacancies": [], "error": "unknown site name"}
            continue
        try:
            vacancies = run_site(name)
            log.info("[%s] %d vacancies", name, len(vacancies))
            results[name] = {"ok": True, "vacancies": vacancies, "error": None}
        except Exception as error:   # any failure: site down, blocked, layout changed
            log.error("[%s] failed: %s", name, error)
            results[name] = {"ok": False, "vacancies": [], "error": str(error)[:200]}
    return results
