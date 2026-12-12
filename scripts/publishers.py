# -*- coding: utf-8 -*-
"""Multi-publisher API clients (Springer Nature Meta/OpenAccess & Wiley TDM).

All external HTTP calls strictly enforce host allowlists, redirect scrubbing,
standard-library-only execution, and local black-box ~/.env credential isolation.
"""

import datetime
import hashlib
import http.client
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path

import elsevier

SPRINGER_DOI_PREFIXES = (
    "10.1007/",
    "10.1038/",
    "10.1186/",
    "10.1617/",
    "10.1023/",
    "10.1057/",
    "10.1361/",
)
SPRINGER_GOLD_OA_PREFIXES = (
    "10.1038/s41524-",
    "10.1038/s41534-",
    "10.1038/s41467-",
    "10.1038/s41598-",
    "10.1038/npj",
    "10.1186/",
)
WILEY_DOI_PREFIXES = (
    "10.1002/",
    "10.1111/",
    "10.1046/",
    "10.1365/",
    "10.15252/",
)

SPRINGER_VENUE_HINTS = (
    "npj",
    "nature",
    "springer",
    "computational mechanics",
    "applied composite materials",
    "advanced composites and hybrid materials",
    "journal of materials science",
    "international journal of fracture",
    "acta mechanica",
    "archive of applied mechanics",
    "transport in porous media",
)

ALLOWED_SPRINGER_URLS = (
    "https://api.springernature.com/meta/v2/json",
    "https://api.springernature.com/openaccess/jats",
    "https://api.springernature.com/openaccess/json",
)
WILEY_TDM_PREFIX = "https://api.wiley.com/onlinelibrary/tdm/v1/articles/"

SPRINGER_DAILY_LIMIT = 500
DEFAULT_SPRINGER_RESERVE = 50
DEFAULT_SPRINGER_MAX_CALLS = 150
DEFAULT_SPRINGER_MAX_RESULTS = 75
SPRINGER_PACING_SECONDS = 0.65

WILEY_WINDOW_SECONDS = 600
WILEY_WINDOW_MAX_CALLS = 55
WILEY_PACING_SECONDS = 6.5

TTL_DAYS = 7


def is_springer_doi(doi):
    norm = elsevier.normalize_doi(doi)
    return norm.startswith(SPRINGER_DOI_PREFIXES)


def is_springer_gold_oa_doi(doi):
    norm = elsevier.normalize_doi(doi)
    return norm.startswith(SPRINGER_GOLD_OA_PREFIXES)


def is_wiley_doi(doi):
    norm = elsevier.normalize_doi(doi)
    return norm.startswith(WILEY_DOI_PREFIXES)


def _utc_today_str():
    return elsevier._now_utc().strftime("%Y-%m-%d")


def _validate_springer_url(url):
    parts = urllib.parse.urlsplit(str(url or ""))
    if parts.scheme.lower() != "https" or (parts.hostname or "").lower() != "api.springernature.com":
        raise ValueError("Blocked non-Springer URL host/scheme: " + str(parts.netloc or url))
    normalized = urllib.parse.urlunsplit((parts.scheme.lower(), parts.hostname.lower(), parts.path, "", ""))
    if not any(normalized.startswith(prefix) for prefix in ALLOWED_SPRINGER_URLS):
        raise ValueError("Blocked non-literature Springer endpoint: " + parts.path)
    return True


def _validate_wiley_url(url, initial=False):
    parts = urllib.parse.urlsplit(str(url or ""))
    host = (parts.hostname or "").lower()
    if parts.scheme.lower() != "https":
        raise ValueError("Blocked non-HTTPS Wiley URL scheme: " + str(parts.scheme))
    if initial:
        normalized = urllib.parse.urlunsplit((parts.scheme.lower(), host, parts.path, "", ""))
        if not normalized.startswith(WILEY_TDM_PREFIX):
            raise ValueError("Blocked non-TDM initial Wiley URL: " + parts.path)
        return True
    if host != "wiley.com" and not host.endswith(".wiley.com"):
        raise ValueError("Blocked non-Wiley redirect host: " + host)
    return True


class _SpringerStrictRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block redirects leaving allowed Springer API endpoints."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        try:
            _validate_springer_url(resolved)
        except ValueError:
            raise urllib.error.HTTPError(
                resolved,
                code,
                "Blocked cross-host Springer redirect for credential safety",
                headers,
                fp,
            )
        return super().redirect_request(req, fp, code, msg, headers, resolved)


class _WileySafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow *.wiley.com pre-signed CDN redirects while stripping TDM token off api.wiley.com."""

    @staticmethod
    def _strip_token(hdr_map):
        if not hdr_map:
            return
        for k in list(hdr_map.keys()):
            if k.lower() in ("wiley-tdm-client-token", "authorization"):
                hdr_map.pop(k, None)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        try:
            _validate_wiley_url(resolved, initial=False)
        except ValueError:
            self._strip_token(getattr(req, "headers", None))
            self._strip_token(getattr(req, "unredirected_hdrs", None))
            raise urllib.error.HTTPError(
                resolved,
                code,
                "Blocked cross-host Wiley redirect for credential safety",
                headers,
                fp,
            )
        new_host = (urllib.parse.urlsplit(resolved).hostname or "").lower()
        if new_host != "api.wiley.com":
            self._strip_token(getattr(req, "headers", None))
            self._strip_token(getattr(req, "unredirected_hdrs", None))
        new_req = super().redirect_request(req, fp, code, msg, headers, resolved)
        if new_req is not None and new_host != "api.wiley.com":
            self._strip_token(getattr(new_req, "headers", None))
            self._strip_token(getattr(new_req, "unredirected_hdrs", None))
        return new_req


def _format_springer_creator(name):
    s = " ".join(str(name or "").split())
    if "," in s:
        parts = [p.strip() for p in s.split(",", 1)]
        if parts[0] and parts[1]:
            return parts[1] + " " + parts[0]
    return s


def parse_springer_meta_record(rec):
    """Extract normalized bibliographic metadata and full abstract from a Springer Meta v2 record."""
    if not isinstance(rec, dict):
        return {}
    doi = elsevier.normalize_doi(rec.get("doi") or rec.get("identifier"))
    raw_abs = rec.get("abstract") or ""
    if isinstance(raw_abs, dict):
        raw_abs = raw_abs.get("$") or raw_abs.get("p") or ""
    elif isinstance(raw_abs, list):
        raw_abs = " ".join(str(x.get("$") if isinstance(x, dict) else x) for x in raw_abs)
    abstract = " ".join(str(raw_abs).split())

    authors = []
    raw_creators = rec.get("creators")
    if isinstance(raw_creators, dict):
        raw_creators = [raw_creators]
    if isinstance(raw_creators, list):
        for c in raw_creators:
            raw_name = c.get("creator") if isinstance(c, dict) else str(c)
            fmt = _format_springer_creator(raw_name)
            if fmt and fmt not in authors:
                authors.append(fmt)

    volume = str(rec.get("volume") or "").strip()
    issue = str(rec.get("number") or "").strip()
    sp = str(rec.get("startingPage") or "").strip()
    ep = str(rec.get("endingPage") or "").strip()
    anum = str(rec.get("article-number") or "").strip()
    if sp and ep and sp != ep:
        pages = "{}-{}".format(sp, ep)
    else:
        pages = sp or anum

    online_date = str(rec.get("onlineDate") or "").strip()
    published_date = str(rec.get("publicationDate") or online_date or "").strip()
    raw_print = str(rec.get("printDate") or rec.get("coverDate") or "").strip()
    print_date = raw_print[:7] if (volume and len(raw_print) >= 7) else ""

    keywords = []
    raw_kw = rec.get("keyword")
    if isinstance(raw_kw, str):
        keywords = [k.strip() for k in raw_kw.split(",") if k.strip()]
    elif isinstance(raw_kw, list):
        for k in raw_kw:
            s = " ".join(str(k or "").split())
            if s and s not in keywords:
                keywords.append(s)

    title = rec.get("title") or ""
    if isinstance(title, dict):
        title = title.get("$") or ""

    oa_val = str(rec.get("openaccess") or "").strip().lower()
    is_oa = True if oa_val == "true" else False if oa_val == "false" else None

    return {
        "doi": doi,
        "title": " ".join(str(title).split()),
        "authors": authors,
        "keywords": keywords,
        "volume": volume,
        "issue": issue,
        "pages_or_number": pages,
        "print_date": print_date,
        "print_date_source": "springer-print-date" if print_date else "",
        "online_date": online_date,
        "published_date": published_date,
        "abstract": abstract,
        "abstract_source": "Springer Meta" if abstract else "",
        "document_type": str(rec.get("contentType") or rec.get("publicationType") or "").strip(),
        "publicationName": str(rec.get("publicationName") or "").strip(),
        "issn": str(rec.get("issn") or "").strip(),
        "eIssn": str(rec.get("eIssn") or "").strip(),
        "is_oa": is_oa,
    }


def _strip_ns(tag):
    return tag.split("}", 1)[-1] if "}" in str(tag) else str(tag)


def _itertext_clean(elem):
    if elem is None:
        return ""
    return " ".join("".join(elem.itertext()).split())


def parse_springer_jats_xml(xml_bytes, doi="", env_path=None):
    """Parse Springer OpenAccess JATS XML into normalized full-text structure."""
    text_xml = xml_bytes.decode("utf-8", errors="replace")
    root = ET.fromstring(text_xml)
    articles = [el for el in root.iter() if _strip_ns(el.tag) == "article"]
    if not articles:
        return None
    art = articles[0]

    art_doi = ""
    title = ""
    abstract = ""
    volume = ""
    issue = ""
    fpage = ""
    lpage = ""
    eloc = ""
    pub_date = ""
    pub_name = ""

    for el in art.iter():
        t = _strip_ns(el.tag)
        if t == "article-id" and el.attrib.get("pub-id-type") == "doi" and not art_doi:
            art_doi = elsevier.normalize_doi(el.text or "")
        elif t == "journal-title" and not pub_name:
            pub_name = _itertext_clean(el)
        elif t == "article-title" and not title:
            title = _itertext_clean(el)
        elif t == "abstract" and not abstract:
            abstract = _itertext_clean(el)
        elif t == "volume" and not volume:
            volume = _itertext_clean(el)
        elif t == "issue" and not issue:
            issue = _itertext_clean(el)
        elif t == "fpage" and not fpage:
            fpage = _itertext_clean(el)
        elif t == "lpage" and not lpage:
            lpage = _itertext_clean(el)
        elif t == "elocation-id" and not eloc:
            eloc = _itertext_clean(el)

    for pd in art.iter():
        if _strip_ns(pd.tag) == "pub-date":
            y = m = d = ""
            for ch in pd:
                ct = _strip_ns(ch.tag)
                if ct == "year":
                    y = (ch.text or "").strip()
                elif ct == "month":
                    m = (ch.text or "").strip().zfill(2)
                elif ct == "day":
                    d = (ch.text or "").strip().zfill(2)
            if y:
                pub_date = "-".join(p for p in (y, m, d) if p)
                if pd.attrib.get("pub-type") in ("ppub", "epub"):
                    break

    pages = ("{}-{}".format(fpage, lpage) if (fpage and lpage and fpage != lpage) else fpage) or eloc

    body_parts = []
    formulas = []
    bodies = [el for el in art.iter() if _strip_ns(el.tag) == "body"]
    if bodies:
        body_el = bodies[0]
        for el in body_el.iter():
            t = _strip_ns(el.tag)
            if t in ("title", "p"):
                txt = _itertext_clean(el)
                if txt:
                    body_parts.append(txt)
            elif t in ("tex-math", "disp-formula") and len(formulas) < 30:
                ftxt = _itertext_clean(el)
                if ftxt and ftxt not in formulas:
                    formulas.append(ftxt[:500])

    body_text = "\n".join(body_parts)

    refs = []
    for ref_el in art.iter():
        if _strip_ns(ref_el.tag) != "ref":
            continue
        r_doi = ""
        r_year = ""
        r_title = ""
        for sub in ref_el.iter():
            st = _strip_ns(sub.tag)
            if st == "pub-id" and sub.attrib.get("pub-id-type") == "doi" and not r_doi:
                r_doi = elsevier.normalize_doi(sub.text or "")
            elif st == "year" and not r_year:
                r_year = _itertext_clean(sub)[:4]
            elif st == "article-title" and not r_title:
                r_title = _itertext_clean(sub)
        refs.append({
            "id": ref_el.attrib.get("id") or "",
            "doi": r_doi,
            "year": r_year,
            "title": r_title,
            "raw": _itertext_clean(ref_el)[:400],
        })

    result = {
        "doi": art_doi or elsevier.normalize_doi(doi),
        "title": title,
        "publicationName": pub_name,
        "volume": volume,
        "issue": issue,
        "pageRange": pages,
        "pubDate": pub_date,
        "abstract": abstract,
        "body_text": elsevier.sanitize_text(body_text, env_path=env_path),
        "orig_len": len(body_text),
        "has_body": bool(body_parts),
        "formulas": [elsevier.sanitize_text(f, env_path=env_path) for f in formulas],
        "references": refs,
        "ref_count": len(refs),
    }
    return result


class SpringerClient:
    """Daily-quota-guarded, cache-aware client for Springer Meta v2 & OpenAccess JATS APIs."""

    def __init__(
        self,
        cache_root,
        max_calls=DEFAULT_SPRINGER_MAX_CALLS,
        reserve=DEFAULT_SPRINGER_RESERVE,
        allow_below_reserve=False,
        offline=False,
        refresh=False,
        pacing=SPRINGER_PACING_SECONDS,
        env_path=None,
    ):
        self.root = Path(cache_root) / "springer"
        self.meta_q_dir = self.root / "meta_queries"
        self.meta_doi_dir = self.root / "meta_dois"
        self.oa_jats_dir = self.root / "oa_jats"
        self.quota_path = self.root / "quota_state.json"
        self.max_calls = int(max_calls)
        self.reserve = int(reserve)
        self.allow_below_reserve = bool(allow_below_reserve)
        self.offline = bool(offline)
        self.refresh = bool(refresh)
        self.pacing = float(pacing)
        self.env_path = env_path
        self.calls_used = 0
        self.meta_calls = 0
        self.oa_calls = 0
        self.cache_hits = 0
        self._last_call_ts = 0.0
        self.quota_state = self._load_quota_state()

    def has_meta_key(self):
        secrets = elsevier._read_secret_dict(self.env_path)
        return bool(secrets.get("SPRINGER_META_API_KEY") or secrets.get("SPRINGER_API_KEY"))

    def has_oa_key(self):
        secrets = elsevier._read_secret_dict(self.env_path)
        return bool(secrets.get("SPRINGER_OA_API_KEY") or secrets.get("SPRINGER_API_KEY"))

    def _get_key(self, bucket):
        secrets = elsevier._read_secret_dict(self.env_path)
        if bucket == "springer_meta":
            return secrets.get("SPRINGER_META_API_KEY") or secrets.get("SPRINGER_API_KEY") or ""
        return secrets.get("SPRINGER_OA_API_KEY") or secrets.get("SPRINGER_API_KEY") or ""

    def _load_quota_state(self):
        if self.quota_path.is_file():
            try:
                data = elsevier._load_json(self.quota_path)
                if isinstance(data, dict):
                    return data
            except (OSError, ValueError):
                pass
        return {"endpoints": {}}

    def _save_quota_state(self):
        elsevier._save_json(self.quota_path, self.quota_state)

    def _bucket_state(self, bucket):
        today = _utc_today_str()
        ep = self.quota_state.setdefault("endpoints", {}).setdefault(bucket, {})
        if ep.get("date_utc") != today:
            ep["date_utc"] = today
            ep["used_today"] = 0
            ep["daily_limit"] = SPRINGER_DAILY_LIMIT
            ep["remaining_est"] = SPRINGER_DAILY_LIMIT
        return ep

    def _pre_call_guard(self, bucket, pending_est=0):
        if self.offline:
            raise ValueError("Offline mode forbids live Springer network calls.")
        ep = self._bucket_state(bucket)
        used = int(ep.get("used_today") or 0)
        rem = max(0, SPRINGER_DAILY_LIMIT - used)
        if self.calls_used >= self.max_calls:
            raise elsevier.QuotaPause({
                "status": "paused_quota_guard",
                "reason": "max_calls_reached",
                "message": "Springer 本轮调用已达上限（{} 次），已保留缓存并暂停。".format(self.max_calls),
                "calls_used_this_run": self.calls_used,
                "max_calls": self.max_calls,
                "endpoint": bucket,
                "remaining_daily_est": rem,
                "daily_limit": SPRINGER_DAILY_LIMIT,
                "reserve_floor": self.reserve,
                "pending_calls_estimated": pending_est,
                "resume_hint": "确认继续后可按相同命令（或提高 --springer-max-calls）续传。",
            })
        if rem <= self.reserve and not self.allow_below_reserve:
            raise elsevier.QuotaPause({
                "status": "paused_quota_guard",
                "reason": "daily_reserve_reached",
                "message": "Springer {} 接口今日预估剩余额度（{}）已触及保底红线（{}），已保留缓存并暂停。".format(
                    bucket, rem, self.reserve
                ),
                "calls_used_this_run": self.calls_used,
                "max_calls": self.max_calls,
                "endpoint": bucket,
                "remaining_daily_est": rem,
                "daily_limit": SPRINGER_DAILY_LIMIT,
                "reserve_floor": self.reserve,
                "pending_calls_estimated": pending_est,
                "resume_hint": "次日 UTC 00:00（北京时间 08:00）自动回满 500 次，或确认后带 --allow-below-reserve 续跑。",
            })

    def _record_call(self, bucket, exhausted=False):
        ep = self._bucket_state(bucket)
        used = SPRINGER_DAILY_LIMIT if exhausted else (int(ep.get("used_today") or 0) + 1)
        ep["used_today"] = used
        ep["daily_limit"] = SPRINGER_DAILY_LIMIT
        ep["remaining_est"] = max(0, SPRINGER_DAILY_LIMIT - used)
        ep["updated_at"] = elsevier._now_utc_iso()
        self._save_quota_state()

    def _request(self, base_url, params_without_key, bucket, pending_est=0):
        _validate_springer_url(base_url)
        self._pre_call_guard(bucket, pending_est=pending_est)
        api_key = self._get_key(bucket)
        if not api_key:
            raise ValueError("Springer API key unavailable for " + bucket)

        full_params = dict(params_without_key)
        full_params["api_key"] = api_key
        full_url = base_url + "?" + urllib.parse.urlencode(full_params)
        opener = urllib.request.build_opener(_SpringerStrictRedirectHandler())

        for attempt in range(3):
            elapsed = time.time() - self._last_call_ts
            if self.pacing > 0 and elapsed < self.pacing:
                time.sleep(self.pacing - elapsed)
            req = urllib.request.Request(
                full_url,
                headers={"User-Agent": "composites-literature-search/3.0"},
                method="GET",
            )
            try:
                with opener.open(req, timeout=30) as resp:
                    raw_bytes = resp.read()
                    self._last_call_ts = time.time()
                    self.calls_used += 1
                    if bucket == "springer_meta":
                        self.meta_calls += 1
                    else:
                        self.oa_calls += 1
                    self._record_call(bucket, exhausted=False)
                    return getattr(resp, "status", 200), raw_bytes
            except urllib.error.HTTPError as exc:
                self._last_call_ts = time.time()
                self.calls_used += 1
                if bucket == "springer_meta":
                    self.meta_calls += 1
                else:
                    self.oa_calls += 1
                body_err = b""
                try:
                    body_err = exc.read()
                except Exception:
                    pass
                self._record_call(bucket, exhausted=(exc.code == 429))
                if exc.code == 429:
                    if attempt < 2:
                        delay = elsevier._parse_int(elsevier._header_get(exc.headers, "Retry-After"))
                        time.sleep(min(float(delay), 20.0) if delay else float(2 ** attempt))
                        continue
                    raise elsevier.QuotaPause({
                        "status": "paused_quota_guard",
                        "reason": "http_429_rate_or_daily_limit",
                        "message": "Springer {} 接口返回 HTTP 429 限流/日额上限，已保存缓存并暂停。".format(bucket),
                        "endpoint": bucket,
                        "calls_used_this_run": self.calls_used,
                        "resume_hint": "若当日 500 次已耗尽，请于北京时间次日 08:00 后继续。",
                    })
                if exc.code in (500, 502, 503, 504) and attempt < 2:
                    time.sleep(float(2 ** attempt))
                    continue
                msg = elsevier.sanitize_text(
                    "HTTP {} {}".format(exc.code, body_err.decode("utf-8", errors="replace")[:160]),
                    self.env_path,
                )
                return exc.code, json.dumps({"_http_error": exc.code, "error": msg}).encode("utf-8")
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
                self._last_call_ts = time.time()
                if attempt < 2 and not isinstance(exc, ValueError):
                    time.sleep(float(2 ** attempt))
                    continue
                raise ValueError(elsevier.sanitize_text(str(exc), self.env_path)) from None

        return 0, b'{"_http_error": 0, "error": "Request retries exhausted"}'

    def meta_search_page(self, query_str, start=1, p=25, pending_est=0):
        """Fetch or replay one Springer Meta v2 JSON page (7-day cache; never stores api_key)."""
        eff_p = max(1, min(int(p), 25))
        eff_s = max(1, int(start))
        blob = {"q": query_str, "s": eff_s, "p": eff_p}
        h = hashlib.sha256(json.dumps(blob, sort_keys=True).encode("utf-8")).hexdigest()
        page_path = self.meta_q_dir / (h + ".json")

        if page_path.is_file():
            cached = elsevier._load_json(page_path)
            if self.offline or (not self.refresh and elsevier._is_fresh(cached.get("_retrieved_at"), TTL_DAYS)):
                self.cache_hits += 1
                return cached, True
        if self.offline:
            return None, False

        url = "https://api.springernature.com/meta/v2/json"
        code, raw_bytes = self._request(
            url, {"q": query_str, "s": eff_s, "p": eff_p}, bucket="springer_meta", pending_est=pending_est
        )
        try:
            payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        except ValueError:
            return {"_http_error": code, "error": "Invalid JSON from Springer Meta API"}, False
        if code == 200 and isinstance(payload, dict) and "records" in payload:
            wrapped = dict(payload)
            wrapped["_retrieved_at"] = elsevier._now_utc_iso()
            wrapped["_query"] = query_str
            wrapped["_s"] = eff_s
            wrapped["_p"] = eff_p
            elsevier._save_json(page_path, wrapped)
            return wrapped, False
        return {"_http_error": code, "error": payload.get("error") or ("HTTP " + str(code))}, False

    def get_oa_jats(self, doi, known_is_oa=None, pending_est=0):
        """Fetch and cache Springer OpenAccess JATS XML parsed JSON for an OA 10.1007/10.1038 DOI."""
        norm = elsevier.normalize_doi(doi)
        if not is_springer_doi(norm):
            return None
        slug = elsevier.sanitize_doi(norm)
        target_path = self.oa_jats_dir / (slug + "__JATS.json")

        if target_path.is_file():
            try:
                cached = elsevier._load_json(target_path)
                if cached.get("_cache_marker") == "not_oa":
                    if self.offline or (
                        not self.refresh and elsevier._is_fresh((cached.get("_cache_meta") or {}).get("retrieved_at"), TTL_DAYS)
                    ):
                        self.cache_hits += 1
                        return cached
                elif cached.get("has_body") or cached.get("title"):
                    if self.offline or not self.refresh:
                        self.cache_hits += 1
                        return cached
            except (OSError, ValueError):
                pass

        if known_is_oa is False and not is_springer_gold_oa_doi(norm):
            return {"_cache_marker": "not_oa_skipped", "doi": norm}
        if self.offline or not self.has_oa_key():
            return None

        url = "https://api.springernature.com/openaccess/jats"
        code, raw_bytes = self._request(
            url, {"q": "doi:" + norm, "s": 1, "p": 1}, bucket="springer_oa", pending_est=pending_est
        )
        if code == 200:
            try:
                parsed = parse_springer_jats_xml(raw_bytes, doi=norm, env_path=self.env_path)
            except ET.ParseError as exc:
                return {"_http_error": 500, "error": "JATS XML parse error: " + str(exc)}
            if parsed is None:
                marker = {
                    "_cache_marker": "not_oa",
                    "doi": norm,
                    "_cache_meta": {"retrieved_at": elsevier._now_utc_iso()},
                }
                elsevier._save_json(target_path, marker)
                return marker
            parsed["_cache_meta"] = {"retrieved_at": elsevier._now_utc_iso(), "view": "JATS"}
            elsevier._save_json(target_path, parsed)
            return parsed
        try:
            err_obj = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        except ValueError:
            err_obj = {"_http_error": code, "error": "HTTP " + str(code)}
        return err_obj

    def summary(self):
        return {
            "enabled": True,
            "calls_used": self.calls_used,
            "meta_calls": self.meta_calls,
            "oa_calls": self.oa_calls,
            "cache_hits": self.cache_hits,
            "max_calls": self.max_calls,
            "reserve_floor": self.reserve,
            "daily_limit": SPRINGER_DAILY_LIMIT,
            "quota_state": self.quota_state.get("endpoints") or {},
        }


def detect_springer_journals(journals, pool):
    """Identify which journals in the search plan belong to Springer Nature."""
    springer_jids = set()
    for row in pool.values():
        doi = elsevier.normalize_doi(row.get("doi") or row.get("record_id"))
        if is_springer_doi(doi):
            springer_jids.add(row.get("journal_id"))
    matched = []
    for j in journals:
        if j["id"] in springer_jids:
            matched.append(j)
            continue
        blob = " ".join(str(j.get(k) or "") for k in ("title", "publisher", "id")).lower()
        if any(hint in blob for hint in SPRINGER_VENUE_HINTS):
            matched.append(j)
    return matched


def _springer_quote(terms):
    parts = []
    for t in terms:
        clean_t = " ".join(str(t).replace('"', "").split())
        if clean_t:
            parts.append('"{}"'.format(clean_t))
    return " OR ".join(parts)


def springer_boolean_queries(plan):
    """Build Springer Meta v2 keyword clauses respecting query length bounds."""
    custom = plan.get("springer_queries")
    if isinstance(custom, list) and custom:
        for q in custom:
            qs = str(q).strip()
            if qs:
                yield qs
        return
    for direct in elsevier._chunks(plan.get("direct_terms", []), 8):
        clause = _springer_quote(direct)
        if clause:
            yield "({})".format(clause)
    for mats in elsevier._chunks(plan.get("material_terms", []), 6):
        for exps in elsevier._chunks(plan.get("expansion_terms", []), 6):
            mc = _springer_quote(mats)
            ec = _springer_quote(exps)
            if mc and ec:
                yield "(({}) AND ({}))".format(mc, ec)


def springer_meta_search_plan(client, journals, years, plan, pool, consumer_fn, max_results=DEFAULT_SPRINGER_MAX_RESULTS):
    """Run Springer Meta v2 search ONLY across detected Springer/Nature journals in plan."""
    statuses = []
    if not client or (not client.offline and not client.has_meta_key()):
        return statuses
    target_journals = detect_springer_journals(journals, pool)
    if not target_journals:
        return statuses

    adjacent = sorted({y + d for y in years for d in (-1, 0, 1)})
    date_clause = "datefrom:{}-01-01 AND dateto:{}-12-31".format(min(adjacent), max(adjacent))
    queries = list(springer_boolean_queries(plan))
    batches = elsevier._chunks(target_journals, 8)

    for b_idx, batch in enumerate(batches):
        by_issn = {}
        issn_parts = []
        for j in batch:
            raw_issns = j["issn"] if isinstance(j["issn"], list) else [j["issn"]]
            for s in raw_issns:
                by_issn[elsevier.normalize_issn_key(s)] = j
                issn_parts.append("issn:" + str(s).upper())
        issn_clause = "(" + " OR ".join(issn_parts) + ")"
        scope = "|".join(j["id"] for j in batch)

        for q_idx, qbody in enumerate(queries):
            full_q = "{} AND {} AND {}".format(issn_clause, date_clause, qbody)
            stat = {
                "source": "Springer Meta search",
                "journal_id": scope,
                "years": adjacent,
                "status": "missing",
                "count": 0,
                "expected": None,
                "error": "",
                "retrieved_at": elsevier._now_utc_iso(),
                "query": full_q,
                "pages": [],
            }
            start = 1
            seen_dois = set()
            try:
                while True:
                    rem_q = (len(batches) - b_idx - 1) * len(queries) + (len(queries) - q_idx - 1)
                    data, _ = client.meta_search_page(full_q, start=start, p=25, pending_est=max(1, rem_q))
                    if data is None:
                        stat["error"] = "No matching offline Springer Meta snapshot"
                        break
                    if "_http_error" in data:
                        stat["status"] = "partial" if seen_dois else "error"
                        stat["error"] = str(data.get("error") or ("HTTP " + str(data["_http_error"])))
                        break
                    res_meta = (data.get("result") or [{}])[0]
                    total = elsevier._parse_int(res_meta.get("total")) or 0
                    stat["expected"] = total
                    stat["retrieved_at"] = data.get("_retrieved_at") or stat["retrieved_at"]
                    recs = data.get("records") or []
                    if not recs:
                        stat["status"] = "complete"
                        break
                    for rec in recs:
                        parsed = parse_springer_meta_record(rec)
                        j_match = (
                            by_issn.get(elsevier.normalize_issn_key(parsed.get("issn")))
                            or by_issn.get(elsevier.normalize_issn_key(parsed.get("eIssn")))
                        )
                        if not j_match:
                            # If batch has a single journal whose Meta record omitted matching ISSN string, skip unmatched.
                            continue
                        doi = parsed.get("doi") or ""
                        if doi:
                            seen_dois.add(doi)
                        consumer_fn(j_match, parsed, qbody)
                    stat["count"] = len(seen_dois)
                    start += len(recs)
                    if start > total:
                        stat["status"] = "complete"
                        break
                    if max_results and (start - 1) >= max_results:
                        stat["status"] = "capped"
                        stat["error"] = "Springer per-query cap ({}) reached.".format(max_results)
                        break
            except elsevier.QuotaPause:
                statuses.append(stat)
                raise
            statuses.append(stat)
    return statuses


def _apply_springer_meta_to_row(row, parsed, stats):
    changed = False
    if parsed.get("abstract") and not (row.get("abstract") or "").strip():
        row["abstract"] = parsed["abstract"]
        row["abstract_source"] = "Springer Meta"
        stats["abstracts_added"] += 1
        changed = True
    if len(parsed.get("authors") or []) > len(row.get("authors") or []):
        row["authors"] = parsed["authors"]
        stats["authors_updated"] += 1
        changed = True
    if parsed.get("keywords"):
        kws = row.setdefault("keywords", [])
        for kw in parsed["keywords"]:
            if kw not in kws:
                kws.append(kw)
                changed = True
    if parsed.get("volume") and not (row.get("volume") or "").strip():
        row["volume"] = parsed["volume"]
        changed = True
    if parsed.get("issue") and not (row.get("issue") or "").strip():
        row["issue"] = parsed["issue"]
        changed = True
    if parsed.get("pages_or_number") and not (row.get("pages_or_number") or "").strip():
        row["pages_or_number"] = parsed["pages_or_number"]
        changed = True
    if parsed.get("volume") and parsed.get("print_date") and not (row.get("print_date") or "").strip():
        row["print_date"] = parsed["print_date"]
        row["print_date_source"] = "springer-print-date"
        stats["dates_added"] += 1
        changed = True
    if parsed.get("is_oa") is not None and row.get("is_oa") is None:
        row["is_oa"] = parsed["is_oa"]
        changed = True
    if parsed.get("abstract") and "Springer Meta" not in row.setdefault("channels", []):
        row["channels"].append("Springer Meta")
    if changed:
        stats["updated"] += 1


def backfill_candidates_springer_meta(client, candidates, batch_size=18):
    """Backfill Springer/Nature candidate abstracts & metadata via per-DOI cache and batched OR queries."""
    stats = {
        "eligible": 0,
        "batches": 0,
        "updated": 0,
        "abstracts_added": 0,
        "authors_updated": 0,
        "dates_added": 0,
        "cached_doi_hits": 0,
    }
    if not client or (not client.offline and not client.has_meta_key()):
        return stats

    by_doi = {}
    to_fetch = []
    for row in candidates:
        doi = elsevier.normalize_doi(row.get("doi") or row.get("record_id"))
        if not is_springer_doi(doi):
            continue
        needs_abs = not (row.get("abstract") or "").strip()
        needs_date = not (row.get("print_date") or "").strip()
        needs_authors = len(row.get("authors") or []) <= 1
        if not (needs_abs or needs_date or needs_authors):
            continue
        stats["eligible"] += 1
        slug = elsevier.sanitize_doi(doi)
        cache_path = client.meta_doi_dir / (slug + ".json")
        if cache_path.is_file() and (client.offline or not client.refresh):
            try:
                cached = elsevier._load_json(cache_path)
                if cached.get("_cache_marker") == "not_found":
                    if client.offline or elsevier._is_fresh((cached.get("_cache_meta") or {}).get("retrieved_at"), TTL_DAYS):
                        stats["cached_doi_hits"] += 1
                        continue
                elif cached.get("doi"):
                    stats["cached_doi_hits"] += 1
                    client.cache_hits += 1
                    _apply_springer_meta_to_row(row, cached, stats)
                    continue
            except (OSError, ValueError):
                pass
        if not client.offline:
            by_doi[doi] = row
            to_fetch.append(doi)

    if not to_fetch or client.offline:
        return stats

    batches = elsevier._chunks(to_fetch, max(1, min(int(batch_size), 20)))
    for idx, chunk in enumerate(batches):
        q = " OR ".join("doi:" + d for d in chunk)
        code, raw_bytes = client._request(
            "https://api.springernature.com/meta/v2/json",
            {"q": q, "s": 1, "p": 25},
            bucket="springer_meta",
            pending_est=len(batches) - idx,
        )
        stats["batches"] += 1
        if code != 200:
            continue
        try:
            payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        found_in_chunk = set()
        for rec in payload.get("records") or []:
            parsed = parse_springer_meta_record(rec)
            edoi = parsed.get("doi")
            if not edoi:
                continue
            found_in_chunk.add(edoi)
            parsed["_cache_meta"] = {"retrieved_at": elsevier._now_utc_iso()}
            elsevier._save_json(client.meta_doi_dir / (elsevier.sanitize_doi(edoi) + ".json"), parsed)
            if edoi in by_doi:
                _apply_springer_meta_to_row(by_doi[edoi], parsed, stats)
        for missing_doi in chunk:
            if missing_doi not in found_in_chunk:
                marker = {
                    "_cache_marker": "not_found",
                    "doi": missing_doi,
                    "_cache_meta": {"retrieved_at": elsevier._now_utc_iso()},
                }
                elsevier._save_json(client.meta_doi_dir / (elsevier.sanitize_doi(missing_doi) + ".json"), marker)
    return stats


class WileyTDMClient:
    """Rate-limited, IP-entitlement-aware client for Wiley TDM full-text PDF downloads."""

    def __init__(
        self,
        cache_root,
        offline=False,
        refresh=False,
        pacing=WILEY_PACING_SECONDS,
        env_path=None,
    ):
        self.root = Path(cache_root) / "wiley"
        self.pdf_dir = self.root / "pdfs"
        self.meta_dir = self.root / "meta"
        self.quota_path = self.root / "quota_state.json"
        self.offline = bool(offline)
        self.refresh = bool(refresh)
        self.pacing = float(pacing)
        self.env_path = env_path
        self.calls_used = 0
        self.downloaded = 0
        self.cache_hits = 0
        self.off_campus_403_tripped = False
        self._last_call_ts = 0.0
        self.quota_state = self._load_quota_state()

    def _get_token(self):
        secrets = elsevier._read_secret_dict(self.env_path)
        return secrets.get("TDM_API_TOKEN") or ""

    def has_valid_token(self):
        tok = self._get_token()
        if not tok:
            return False
        try:
            uuid.UUID(tok)
            return True
        except ValueError:
            return False

    def _load_quota_state(self):
        if self.quota_path.is_file():
            try:
                data = elsevier._load_json(self.quota_path)
                if isinstance(data, dict):
                    return data
            except (OSError, ValueError):
                pass
        return {"recent_timestamps": [], "total_downloaded": 0}

    def _save_quota_state(self):
        elsevier._save_json(self.quota_path, self.quota_state)

    def _prune_window(self, now_ts):
        ts_list = [float(t) for t in (self.quota_state.get("recent_timestamps") or []) if (now_ts - float(t)) < WILEY_WINDOW_SECONDS]
        self.quota_state["recent_timestamps"] = ts_list
        return ts_list

    def _wait_for_window_slot(self):
        now_ts = time.time()
        ts_list = self._prune_window(now_ts)
        if len(ts_list) >= WILEY_WINDOW_MAX_CALLS:
            oldest = min(ts_list)
            sleep_sec = max(1.0, (oldest + WILEY_WINDOW_SECONDS + 1.0) - now_ts)
            if sleep_sec <= 65.0:
                time.sleep(sleep_sec)
            else:
                raise elsevier.QuotaPause({
                    "status": "paused_quota_guard",
                    "reason": "wiley_10min_rate_window",
                    "message": "Wiley TDM 10 分钟窗口请求数已达 {} 次上限，已暂停避免限流。".format(WILEY_WINDOW_MAX_CALLS),
                    "wait_seconds_estimated": int(sleep_sec),
                    "resume_hint": "等待约 {} 秒后重试即可，已下载 PDF 自动命中缓存。".format(int(sleep_sec)),
                })
        elapsed = time.time() - self._last_call_ts
        if self.pacing > 0 and elapsed < self.pacing and self.calls_used > 0:
            time.sleep(self.pacing - elapsed)

    def download_pdf(self, doi, known_is_oa=None):
        """Download and cache a Wiley article PDF via TDM API."""
        norm = elsevier.normalize_doi(doi)
        if not is_wiley_doi(norm):
            return {"status": "unsupported_prefix", "doi": norm}
        slug = elsevier.sanitize_doi(norm)
        pdf_path = self.pdf_dir / (slug + ".pdf")
        meta_path = self.meta_dir / (slug + ".json")

        if pdf_path.is_file() and not self.refresh:
            try:
                sz = pdf_path.stat().st_size
                if sz > 1024:
                    with pdf_path.open("rb") as fh:
                        head = fh.read(5)
                    if head == b"%PDF-":
                        self.cache_hits += 1
                        return {"status": "cached", "doi": norm, "pdf_path": str(pdf_path), "bytes": sz}
            except OSError:
                pass

        manual_url = "https://onlinelibrary.wiley.com/doi/epdf/" + norm
        if self.offline:
            return {"status": "offline_miss", "doi": norm, "manual_url": manual_url}
        if not self.has_valid_token():
            return {"status": "no_valid_token", "doi": norm, "manual_url": manual_url}
        if self.off_campus_403_tripped and known_is_oa is not True:
            return {"status": "skipped_off_campus_403", "doi": norm, "manual_url": manual_url}

        token = self._get_token()
        encoded = urllib.parse.quote(norm, safe="")
        url = WILEY_TDM_PREFIX + encoded
        _validate_wiley_url(url, initial=True)
        opener = urllib.request.build_opener(_WileySafeRedirectHandler())
        last_result = {"status": "network_error", "doi": norm, "manual_url": manual_url}

        for attempt in range(3):
            self._wait_for_window_slot()
            req = urllib.request.Request(
                url,
                headers={
                    "Wiley-TDM-Client-Token": token,
                    "User-Agent": "TDMClient/1.2.0",
                    "Accept": "application/pdf,*/*",
                },
                method="GET",
            )
            try:
                with opener.open(req, timeout=60) as resp:
                    raw = resp.read()
                    self._last_call_ts = time.time()
                    self.calls_used += 1
                    ts_list = self._prune_window(self._last_call_ts)
                    ts_list.append(self._last_call_ts)
                    if raw[:5] == b"%PDF-":
                        elsevier._atomic_write(pdf_path, raw)
                        self.downloaded += 1
                        self.quota_state["total_downloaded"] = int(self.quota_state.get("total_downloaded") or 0) + 1
                        elsevier._save_json(meta_path, {
                            "doi": norm,
                            "status": "downloaded",
                            "bytes": len(raw),
                            "pdf_path": str(pdf_path),
                            "retrieved_at": elsevier._now_utc_iso(),
                        })
                        self._save_quota_state()
                        return {"status": "downloaded", "doi": norm, "pdf_path": str(pdf_path), "bytes": len(raw)}
                    self._save_quota_state()
                    last_result = {
                        "status": "unexpected_payload",
                        "doi": norm,
                        "bytes": len(raw),
                        "error": "Response bytes lacked %PDF- header (len={})".format(len(raw)),
                        "manual_url": manual_url,
                    }
                    if attempt < 2:
                        time.sleep(self.pacing)
                        continue
                    return last_result
            except urllib.error.HTTPError as exc:
                self._last_call_ts = time.time()
                self.calls_used += 1
                ts_list = self._prune_window(self._last_call_ts)
                ts_list.append(self._last_call_ts)
                self._save_quota_state()
                if exc.code == 403:
                    if known_is_oa is not True:
                        self.off_campus_403_tripped = True
                    return {"status": "forbidden_403", "doi": norm, "manual_url": manual_url}
                if exc.code == 404:
                    return {"status": "not_found_404", "doi": norm, "manual_url": manual_url}
                if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                    time.sleep(max(self.pacing, float(2 ** attempt)))
                    continue
                return {
                    "status": "http_error_" + str(exc.code),
                    "doi": norm,
                    "error": elsevier.sanitize_text("HTTP {}: {}".format(exc.code, getattr(exc, "reason", "")), self.env_path),
                    "manual_url": manual_url,
                }
            except (urllib.error.URLError, TimeoutError, OSError, ValueError, http.client.HTTPException) as exc:
                self._last_call_ts = time.time()
                err_msg = elsevier.sanitize_text("{}: {}".format(type(exc).__name__, exc), self.env_path)
                last_result = {
                    "status": "network_error",
                    "doi": norm,
                    "error": err_msg,
                    "manual_url": manual_url,
                }
                if isinstance(exc, ValueError) and str(exc).startswith("Blocked"):
                    return last_result
                if attempt < 2:
                    time.sleep(max(self.pacing, float(2 ** attempt)))
                    continue
                return last_result
        return last_result

    def summary(self):
        ts_list = self._prune_window(time.time())
        cached_count = len(list(self.pdf_dir.glob("*.pdf"))) if self.pdf_dir.is_dir() else 0
        return {
            "enabled": self.has_valid_token(),
            "calls_used": self.calls_used,
            "downloaded": self.downloaded,
            "cache_hits": self.cache_hits,
            "off_campus_403_tripped": self.off_campus_403_tripped,
            "window_calls_10m": len(ts_list),
            "window_limit_10m": WILEY_WINDOW_MAX_CALLS,
            "cached_pdfs": cached_count,
        }


def extract_pdf_text_snippets(pdf_path, kw_re=None, max_snips=8):
    """Best-effort stdlib-only FlateDecode ASCII text extraction from a cached PDF."""
    path = Path(pdf_path)
    if not path.is_file():
        return 0, []
    try:
        raw = path.read_bytes()
    except OSError:
        return 0, []

    chunks = []
    for match in re.finditer(rb"stream[\r\n]+(.*?)[\r\n]+endstream", raw, flags=re.S):
        stream_data = match.group(1)
        try:
            decompressed = zlib.decompress(stream_data)
        except zlib.error:
            decompressed = stream_data
        # Extract literal strings inside PDF text-showing operators (...)
        literals = re.findall(rb"\(([^()\\]{4,240})\)", decompressed)
        if literals:
            text_piece = " ".join(lit.decode("latin-1", errors="ignore") for lit in literals)
            printable = re.sub(r"[^\x20-\x7E]+", " ", text_piece)
            printable = " ".join(printable.split())
            if len(printable) >= 30 and sum(c.isalpha() for c in printable) >= len(printable) * 0.45:
                chunks.append(printable)
        if sum(len(c) for c in chunks) > 120000:
            break

    full_ascii = " ".join(chunks)
    snips = []
    if len(full_ascii) > 100 and kw_re:
        for sent in re.split(r"(?<=[.!?])\s+", full_ascii):
            if 40 <= len(sent) <= 320 and kw_re.search(sent):
                snips.append(sent.strip())
                if len(snips) >= max_snips:
                    break
    return len(full_ascii), snips
