"""Black-box Elsevier API gateway (Scopus Search & ScienceDirect Article Retrieval).

Security guarantees:
- Secrets (ELSEVIER_API_KEY, optional ELSEVIER_INST_TOKEN, optional OPENALEX_API_KEY)
  are loaded strictly inside Python scripts from os.environ or ~/.env and are NEVER
  accepted via CLI arguments, printed, logged, or written to cache/manifest files.
- HTTP requests are restricted to an explicit https://api.elsevier.com/content/ allowlist
  with cross-host redirect blocking so credentials cannot leave Elsevier literature APIs.
- Per-run call caps and weekly X-RateLimit-Remaining reserve floors pause cleanly with
  exit code 3 so the user can confirm before continuing or lowering the reserve floor.
"""

import argparse
import datetime
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

CN_TZ = datetime.timezone(datetime.timedelta(hours=8))
DEFAULT_MAX_CALLS = 600
DEFAULT_RESERVE = 2000
DEFAULT_SCOPUS_MAX_RESULTS = 200
DEFAULT_PACING_SECONDS = 0.26
TTL_DAYS = 7

ALLOWED_ELSEVIER_PREFIXES = (
    "https://api.elsevier.com/content/search/scopus",
    "https://api.elsevier.com/content/search/sciencedirect",
    "https://api.elsevier.com/content/article/doi/",
)

SECRET_ENV_KEYS = (
    "ELSEVIER_API_KEY",
    "ELSEVIER_INST_TOKEN",
    "ELSEVIER_INSTTOKEN",
    "OPENALEX_API_KEY",
)

_ORIG_URLOPEN = urllib.request.urlopen


class QuotaPause(Exception):
    """Raised when a per-run call cap or weekly reserve floor triggers a user pause."""

    def __init__(self, payload):
        self.payload = payload
        super().__init__(payload.get("message") or payload.get("reason") or "paused_quota_guard")


def _now_utc():
    return datetime.datetime.now(datetime.timezone.utc)


def _now_utc_iso():
    return _now_utc().isoformat(timespec="seconds")


def _epoch_to_shanghai_iso(epoch):
    if epoch is None:
        return ""
    try:
        dt = datetime.datetime.fromtimestamp(float(epoch), tz=datetime.timezone.utc).astimezone(CN_TZ)
        return dt.isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError):
        return ""


def _default_env_path():
    override = os.environ.get("CLS_ENV_FILE")
    return Path(override) if override else (Path.home() / ".env")


def _read_secret_dict(env_path=None):
    """Load supported credential keys in memory only; swallow sandbox permission errors."""
    secrets = {}
    target = Path(env_path) if env_path else _default_env_path()
    try:
        if target.is_file():
            raw_text = target.read_text(encoding="utf-8-sig", errors="ignore")
            for raw_line in raw_text.splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if k not in SECRET_ENV_KEYS:
                    continue
                v = v.strip()
                if len(v) >= 2 and ((v[0] == v[-1] == '"') or (v[0] == v[-1] == "'")):
                    v = v[1:-1]
                if v:
                    secrets[k] = v
    except (OSError, PermissionError):
        pass

    for k in SECRET_ENV_KEYS:
        val = (os.environ.get(k) or "").strip()
        if val:
            secrets[k] = val
    return secrets


def _known_secrets(env_path=None):
    secrets = _read_secret_dict(env_path)
    vals = []
    for k in SECRET_ENV_KEYS:
        v = secrets.get(k, "")
        if len(v) >= 6 and v not in vals:
            vals.append(v)
    return vals


def has_credential(name, env_path=None):
    """Return boolean availability of a credential without exposing its value."""
    secrets = _read_secret_dict(env_path)
    if name == "ELSEVIER_INST_TOKEN":
        return bool(secrets.get("ELSEVIER_INST_TOKEN") or secrets.get("ELSEVIER_INSTTOKEN"))
    return bool(secrets.get(name))


def get_openalex_key(env_path=None):
    """Return optional OPENALEX_API_KEY from environment or ~/.env."""
    return _read_secret_dict(env_path).get("OPENALEX_API_KEY", "")


def _get_elsevier_creds(env_path=None):
    secrets = _read_secret_dict(env_path)
    api_key = secrets.get("ELSEVIER_API_KEY", "")
    inst_token = secrets.get("ELSEVIER_INST_TOKEN") or secrets.get("ELSEVIER_INSTTOKEN") or ""
    return api_key, inst_token


def sanitize_text(text, env_path=None):
    """Strip any known secret value or auth header hint from diagnostic text."""
    out = "" if text is None else str(text)
    for secret in _known_secrets(env_path):
        if secret in out:
            out = out.replace(secret, "[REDACTED]")
    out = re.sub(r"(?i)(X-ELS-(?:APIKey|Insttoken)\s*[:=]\s*)\S+", r"\1[REDACTED]", out)
    out = re.sub(r"(?i)(api[_-]?key\s*[:=]\s*)\S+", r"\1[REDACTED]", out)
    return out


def verify_no_secret_leak(paths, env_path=None):
    """Scan files under paths against in-memory secrets; never prints secret strings."""
    secrets = _known_secrets(env_path)
    scanned = 0
    flagged = []
    candidates = []
    for raw_p in paths:
        p = Path(raw_p)
        if not p.exists():
            continue
        if p.is_file():
            candidates.append(p)
        else:
            for item in p.rglob("*"):
                if item.is_file():
                    candidates.append(item)
    for fpath in candidates:
        scanned += 1
        if not secrets:
            continue
        try:
            content = fpath.read_text(encoding="utf-8", errors="ignore")
        except (OSError, PermissionError):
            continue
        if any(s in content for s in secrets):
            flagged.append(str(fpath))
    return {"leak_count": len(flagged), "scanned_files": scanned, "flagged_paths": flagged}


def _validate_elsevier_url(url):
    parts = urllib.parse.urlsplit(str(url or ""))
    if parts.scheme.lower() != "https" or (parts.hostname or "").lower() != "api.elsevier.com":
        raise ValueError("Blocked non-Elsevier URL host/scheme: " + str(parts.netloc or url))
    normalized = urllib.parse.urlunsplit((parts.scheme.lower(), parts.hostname.lower(), parts.path, "", ""))
    if not any(normalized.startswith(prefix) for prefix in ALLOWED_ELSEVIER_PREFIXES):
        raise ValueError("Blocked non-literature Elsevier endpoint: " + parts.path)
    return True


class _NoCrossHostAuthRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Strip auth headers and abort if an HTTP redirect leaves allowed Elsevier endpoints."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        try:
            _validate_elsevier_url(resolved)
        except ValueError:
            for hdr_map in (getattr(req, "headers", {}), getattr(req, "unredirected_hdrs", {})):
                for k in list(hdr_map.keys()):
                    if k.lower() in ("x-els-apikey", "x-els-insttoken", "authorization"):
                        hdr_map.pop(k, None)
            raise urllib.error.HTTPError(
                resolved,
                code,
                "Blocked cross-host redirect for credential safety",
                headers,
                fp,
            )
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _atomic_write(path, data_bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=str(path.parent), delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data_bytes)
        except BaseException:
            stream.close()
            tmp.unlink()
            raise
    try:
        os.replace(str(tmp), str(path))
    finally:
        if tmp.exists():
            tmp.unlink()


def _save_json(path, obj):
    payload = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_write(path, payload)


def _load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def normalize_doi(value):
    return re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", str(value or "").strip(), flags=re.I).lower()


def sanitize_doi(doi):
    return re.sub(r"[^a-zA-Z0-9._-]", "_", normalize_doi(doi))


def normalize_issn_key(value):
    return re.sub(r"[^0-9X]", "", str(value or "").upper())


def _is_fresh(retrieved_at_iso, ttl_days=TTL_DAYS):
    if not retrieved_at_iso:
        return False
    try:
        stamp = datetime.datetime.fromisoformat(str(retrieved_at_iso).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=datetime.timezone.utc)
        return (_now_utc() - stamp) < datetime.timedelta(days=ttl_days)
    except ValueError:
        return False


def _header_get(headers, name):
    if not headers:
        return ""
    if hasattr(headers, "get"):
        val = headers.get(name)
        if val is not None:
            return str(val).strip()
    target = name.lower()
    for k, v in getattr(headers, "items", lambda: [])():
        if str(k).lower() == target:
            return str(v).strip()
    return ""


def _parse_int(value):
    try:
        s = str(value or "").strip()
        return int(float(s)) if s else None
    except ValueError:
        return None


def parse_article_payload(payload, doi=""):
    """Extract normalized bibliographic metadata, abstract, and text length from ScienceDirect JSON."""
    if not isinstance(payload, dict):
        return {}
    if "_cache_marker" in payload:
        return dict(payload)
    if "full-text-retrieval-response" in payload:
        root = payload.get("full-text-retrieval-response") or {}
        core = root.get("coredata") or {}
        raw_abs = core.get("dc:description") or ""
        if isinstance(raw_abs, dict):
            raw_abs = raw_abs.get("$") or ""
        elif not isinstance(raw_abs, str):
            raw_abs = json.dumps(raw_abs, ensure_ascii=False)
        raw_orig = root.get("originalText") or ""
        if not isinstance(raw_orig, str):
            raw_orig = ""
        title = core.get("dc:title") or ""
        if isinstance(title, dict):
            title = title.get("$") or ""
        cover_date = str(core.get("prism:coverDate") or "").strip()
        volume = str(core.get("prism:volume") or "").strip()
        issue = str(core.get("prism:issueIdentifier") or "").strip()
        pages = str(core.get("prism:pageRange") or core.get("articleNumber") or "").strip()
        pub_type = str(core.get("pubType") or core.get("prism:aggregationType") or "").strip()
        return {
            "doi": normalize_doi(core.get("prism:doi") or doi),
            "title": " ".join(str(title).split()),
            "publicationName": str(core.get("prism:publicationName") or "").strip(),
            "coverDate": cover_date,
            "volume": volume,
            "issue": issue,
            "pageRange": pages,
            "pubType": pub_type,
            "abstract": " ".join(str(raw_abs).split()),
            "originalText": raw_orig,
            "orig_len": len(raw_orig),
        }
    return {
        "doi": normalize_doi(payload.get("doi") or doi),
        "title": " ".join(str(payload.get("title") or "").split()),
        "publicationName": str(payload.get("publicationName") or "").strip(),
        "coverDate": str(payload.get("coverDate") or "").strip(),
        "volume": str(payload.get("volume") or "").strip(),
        "issue": str(payload.get("issue") or payload.get("issueIdentifier") or "").strip(),
        "pageRange": str(payload.get("pageRange") or "").strip(),
        "pubType": str(payload.get("pubType") or "").strip(),
        "abstract": " ".join(str(payload.get("abstract") or "").split()),
        "originalText": str(payload.get("originalText") or ""),
        "orig_len": len(str(payload.get("originalText") or "")),
    }


def _article_cache_reusable(path, offline=False, refresh=False):
    if not path.is_file():
        return False
    if offline:
        return True
    if refresh:
        return False
    try:
        raw = _load_json(path)
    except (OSError, ValueError):
        return False
    meta = raw.get("_cache_meta") or {}
    parsed = parse_article_payload(raw)
    if parsed.get("_cache_marker"):
        return _is_fresh(meta.get("retrieved_at"), TTL_DAYS)
    pub_type = (parsed.get("pubType") or "").lower()
    if parsed.get("volume") and pub_type not in ("err", "erratum"):
        return True
    # Articles in press (empty volume) or errata use 7-day TTL instead of infinite cache.
    return _is_fresh(meta.get("retrieved_at"), TTL_DAYS) if meta.get("retrieved_at") else True


class ElsevierClient:
    """Rate-limited, quota-guarded, cache-aware Elsevier HTTP client."""

    def __init__(
        self,
        cache_root,
        max_calls=DEFAULT_MAX_CALLS,
        reserve=DEFAULT_RESERVE,
        allow_below_reserve=False,
        offline=False,
        refresh=False,
        pacing=DEFAULT_PACING_SECONDS,
        env_path=None,
    ):
        self.root = Path(cache_root) / "elsevier"
        self.scopus_dir = self.root / "scopus"
        self.art_dir = self.root / "articles"
        self.quota_path = self.root / "quota_state.json"
        self.max_calls = int(max_calls)
        self.reserve = int(reserve)
        self.allow_below_reserve = bool(allow_below_reserve)
        self.offline = bool(offline)
        self.refresh = bool(refresh)
        self.pacing = float(pacing)
        self.env_path = env_path
        self.calls_used = 0
        self.scopus_calls = 0
        self.article_calls = 0
        self.cache_hits = 0
        self._last_call_ts = 0.0
        self.quota_state = self._load_quota_state()

    def _load_quota_state(self):
        if self.quota_path.is_file():
            try:
                data = _load_json(self.quota_path)
                if isinstance(data, dict):
                    return data
            except (OSError, ValueError):
                pass
        return {"endpoints": {}}

    def _save_quota_state(self):
        _save_json(self.quota_path, self.quota_state)

    def _record_headers(self, bucket, headers):
        lim = _parse_int(_header_get(headers, "X-RateLimit-Limit"))
        rem = _parse_int(_header_get(headers, "X-RateLimit-Remaining"))
        rst = _parse_int(_header_get(headers, "X-RateLimit-Reset"))
        if lim is None and rem is None and rst is None:
            return
        ep = self.quota_state.setdefault("endpoints", {}).setdefault(bucket, {})
        if lim is not None:
            ep["limit"] = lim
        if rem is not None:
            ep["remaining"] = rem
        if rst is not None:
            ep["reset_epoch"] = rst
            ep["reset_shanghai"] = _epoch_to_shanghai_iso(rst)
        ep["updated_at"] = _now_utc_iso()
        self._save_quota_state()

    def _pre_call_guard(self, bucket, pending_est=0, resume_hint=""):
        if self.offline:
            raise ValueError("Offline mode forbids live Elsevier network calls.")
        if self.calls_used >= self.max_calls:
            ep = (self.quota_state.get("endpoints") or {}).get(bucket) or {}
            raise QuotaPause({
                "status": "paused_quota_guard",
                "reason": "max_calls_reached",
                "message": "Elsevier 单次调用已达上限（{} 次），已保留缓存并暂停。".format(self.max_calls),
                "calls_used_this_run": self.calls_used,
                "max_calls": self.max_calls,
                "endpoint": bucket,
                "remaining_weekly": ep.get("remaining"),
                "limit_weekly": ep.get("limit"),
                "reserve_floor": self.reserve,
                "reset_shanghai": ep.get("reset_shanghai") or "",
                "pending_calls_estimated": pending_est,
                "resume_hint": resume_hint or "确认继续后可按相同命令（或提高 --elsevier-max-calls）续传，已缓存条目不会重复扣费。",
            })
        ep = (self.quota_state.get("endpoints") or {}).get(bucket) or {}
        rem = ep.get("remaining")
        rst = ep.get("reset_epoch")
        not_expired = (rst is None) or (time.time() < float(rst))
        if rem is not None and not_expired and int(rem) <= self.reserve and not self.allow_below_reserve:
            raise QuotaPause({
                "status": "paused_quota_guard",
                "reason": "weekly_reserve_reached",
                "message": "Elsevier {} 接口本周剩余额度（{}）已触及保底红线（{}），已保留缓存并暂停。".format(
                    bucket, rem, self.reserve
                ),
                "calls_used_this_run": self.calls_used,
                "max_calls": self.max_calls,
                "endpoint": bucket,
                "remaining_weekly": rem,
                "limit_weekly": ep.get("limit"),
                "reserve_floor": self.reserve,
                "reset_shanghai": ep.get("reset_shanghai") or "",
                "pending_calls_estimated": pending_est,
                "resume_hint": resume_hint or "如需动用保底额度继续，请用户确认后传入 --allow-below-reserve --elsevier-reserve 500。",
            })

    def _open_request(self, req):
        if urllib.request.urlopen is _ORIG_URLOPEN:
            opener = urllib.request.build_opener(_NoCrossHostAuthRedirectHandler())
            return opener.open(req, timeout=35)
        return urllib.request.urlopen(req, timeout=35)

    def _request_json(self, url, bucket, pending_est=0, resume_hint=""):
        _validate_elsevier_url(url)
        self._pre_call_guard(bucket, pending_est=pending_est, resume_hint=resume_hint)
        api_key, inst_token = _get_elsevier_creds(self.env_path)
        if not api_key:
            raise ValueError("ELSEVIER_API_KEY unavailable for online Elsevier query.")

        headers = {
            "X-ELS-APIKey": api_key,
            "Accept": "application/json",
            "User-Agent": "composites-literature-search/2.0",
        }
        if inst_token:
            headers["X-ELS-Insttoken"] = inst_token

        for attempt in range(3):
            elapsed = time.time() - self._last_call_ts
            if self.pacing > 0 and elapsed < self.pacing:
                time.sleep(self.pacing - elapsed)
            req = urllib.request.Request(url, headers=headers, method="GET")
            try:
                with self._open_request(req) as resp:
                    raw_bytes = resp.read()
                    resp_headers = getattr(resp, "headers", {})
                    self._last_call_ts = time.time()
                    self.calls_used += 1
                    if bucket == "scopus":
                        self.scopus_calls += 1
                    else:
                        self.article_calls += 1
                    self._record_headers(bucket, resp_headers)
                    return getattr(resp, "status", 200), json.loads(raw_bytes.decode("utf-8", errors="replace"))
            except urllib.error.HTTPError as exc:
                self._last_call_ts = time.time()
                self.calls_used += 1
                if bucket == "scopus":
                    self.scopus_calls += 1
                else:
                    self.article_calls += 1
                if exc.headers:
                    self._record_headers(bucket, exc.headers)
                if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                    delay = _parse_int(_header_get(exc.headers, "Retry-After"))
                    time.sleep(min(float(delay), 20.0) if delay else float(2 ** attempt))
                    continue
                msg = sanitize_text("HTTP {} {}".format(exc.code, getattr(exc, "reason", "")), self.env_path)
                return exc.code, {"_http_error": exc.code, "error": msg}
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
                self._last_call_ts = time.time()
                if attempt < 2 and not isinstance(exc, ValueError):
                    time.sleep(float(2 ** attempt))
                    continue
                raise ValueError(sanitize_text(str(exc), self.env_path)) from None

        return 0, {"_http_error": 0, "error": "Request retries exhausted"}

    def get_article(self, doi, view="META_ABS", pending_est=0):
        """Fetch and cache META_ABS or FULL JSON for a 10.1016/ DOI."""
        norm = normalize_doi(doi)
        if not norm.startswith("10.1016/"):
            return None
        slug = sanitize_doi(norm)
        full_path = self.art_dir / "{}__{}.json".format(slug, "FULL")
        target_path = self.art_dir / "{}__{}.json".format(slug, view)

        # Reuse FULL cache when only META_ABS is requested (0 API calls).
        if view == "META_ABS" and _article_cache_reusable(full_path, offline=self.offline, refresh=self.refresh):
            self.cache_hits += 1
            return _load_json(full_path)
        if _article_cache_reusable(target_path, offline=self.offline, refresh=self.refresh):
            self.cache_hits += 1
            return _load_json(target_path)
        if self.offline:
            return None

        url = "https://api.elsevier.com/content/article/doi/{}?view={}".format(
            urllib.parse.quote(norm, safe="/"), urllib.parse.quote(view)
        )
        code, payload = self._request_json(url, bucket="article", pending_est=pending_est)
        if code == 200 and isinstance(payload, dict) and "full-text-retrieval-response" in payload:
            payload["_cache_meta"] = {"retrieved_at": _now_utc_iso(), "view": view}
            _save_json(target_path, payload)
            return payload
        if view == "FULL" and code in (400, 401, 403):
            return self.get_article(norm, view="META_ABS", pending_est=pending_est)
        if code == 404:
            marker = {
                "_cache_marker": "not_found",
                "doi": norm,
                "status_code": 404,
                "_cache_meta": {"retrieved_at": _now_utc_iso(), "view": view},
            }
            _save_json(target_path, marker)
            return marker
        return payload

    def scopus_page(self, query_str, start=0, count=25, pending_est=0):
        """Fetch or replay one Scopus Search page (7-day cache TTL)."""
        key_blob = json.dumps({"q": query_str, "start": start, "count": count}, sort_keys=True)
        h = hashlib.sha256(key_blob.encode("utf-8")).hexdigest()
        page_path = self.scopus_dir / (h + ".json")
        if page_path.is_file() and (self.offline or (not self.refresh and _is_fresh(_load_json(page_path).get("_retrieved_at"), TTL_DAYS))):
            self.cache_hits += 1
            return _load_json(page_path), True

        if self.offline:
            return None, False

        params = urllib.parse.urlencode({"query": query_str, "count": count, "start": start})
        url = "https://api.elsevier.com/content/search/scopus?" + params
        code, payload = self._request_json(url, bucket="scopus", pending_est=pending_est)
        if code == 200 and isinstance(payload, dict) and "search-results" in payload:
            wrapped = dict(payload)
            wrapped["_retrieved_at"] = _now_utc_iso()
            wrapped["_query"] = query_str
            _save_json(page_path, wrapped)
            return wrapped, False
        return {"_http_error": code, "error": (payload or {}).get("error") or ("HTTP " + str(code))}, False

    def summary(self):
        return {
            "enabled": True,
            "calls_used": self.calls_used,
            "scopus_calls": self.scopus_calls,
            "article_calls": self.article_calls,
            "cache_hits": self.cache_hits,
            "max_calls": self.max_calls,
            "reserve_floor": self.reserve,
            "quota_state": self.quota_state.get("endpoints") or {},
        }


def _chunks(items, size):
    return [items[i : i + size] for i in range(0, len(items), size)]


def _scopus_quote(terms):
    parts = []
    for t in terms:
        clean_t = " ".join(str(t).replace('"', "").split())
        if clean_t:
            parts.append('"{}"'.format(clean_t))
    return " OR ".join(parts)


def scopus_boolean_queries(plan):
    """Build Scopus TITLE-ABS-KEY queries from custom scopus_queries or plan terms."""
    custom = plan.get("scopus_queries")
    if isinstance(custom, list) and custom:
        for q in custom:
            q_str = str(q).strip()
            if q_str:
                yield q_str if q_str.upper().startswith("TITLE-ABS-KEY") else "TITLE-ABS-KEY({})".format(q_str)
        return
    for direct in _chunks(plan.get("direct_terms", []), 8):
        clause = _scopus_quote(direct)
        if clause:
            yield "TITLE-ABS-KEY({})".format(clause)
    for mats in _chunks(plan.get("material_terms", []), 8):
        for exps in _chunks(plan.get("expansion_terms", []), 8):
            m_clause = _scopus_quote(mats)
            e_clause = _scopus_quote(exps)
            if m_clause and e_clause:
                yield "TITLE-ABS-KEY(({}) AND ({}))".format(m_clause, e_clause)


def scopus_search_plan(client, journals, years, plan, consumer_fn, max_results=DEFAULT_SCOPUS_MAX_RESULTS):
    """Run Scopus cross-journal search across all journals in plan and return status rows."""
    statuses = []
    adjacent = sorted({y + d for y in years for d in (-1, 0, 1)})
    y_min = min(adjacent) - 1
    y_max = max(adjacent) + 1
    year_clause = "PUBYEAR > {} AND PUBYEAR < {}".format(y_min, y_max)
    queries = list(scopus_boolean_queries(plan))
    batches = _chunks(journals, 15)

    for b_idx, batch in enumerate(batches):
        by_issn = {}
        issn_parts = []
        for j in batch:
            raw_issns = j["issn"] if isinstance(j["issn"], list) else [j["issn"]]
            for s in raw_issns:
                by_issn[normalize_issn_key(s)] = j
                issn_parts.append("ISSN({})".format(str(s).upper()))
        issn_clause = " OR ".join(issn_parts)
        scope = "|".join(j["id"] for j in batch)

        for q_idx, qbody in enumerate(queries):
            full_q = "({}) AND {} AND {}".format(issn_clause, year_clause, qbody)
            stat = {
                "source": "Scopus search",
                "journal_id": scope,
                "years": adjacent,
                "status": "missing",
                "count": 0,
                "expected": None,
                "error": "",
                "retrieved_at": _now_utc_iso(),
                "query": full_q,
                "pages": [],
            }
            start = 0
            seen_keys = set()
            try:
                while True:
                    rem_queries = (len(batches) - b_idx - 1) * len(queries) + (len(queries) - q_idx - 1)
                    data, from_cache = client.scopus_page(full_q, start=start, count=25, pending_est=max(1, rem_queries))
                    if data is None:
                        stat["error"] = "No matching offline Scopus cache snapshot"
                        break
                    if "_http_error" in data:
                        stat["status"] = "partial" if seen_keys else "error"
                        stat["error"] = data.get("error") or ("HTTP " + str(data["_http_error"]))
                        break
                    sr = data.get("search-results") or {}
                    total = _parse_int(sr.get("opensearch:totalResults")) or 0
                    stat["expected"] = total
                    stat["retrieved_at"] = data.get("_retrieved_at") or stat["retrieved_at"]
                    entries = sr.get("entry") or []
                    if not entries:
                        stat["status"] = "complete"
                        break
                    for entry in entries:
                        if entry.get("error"):
                            continue
                        j_match = (
                            by_issn.get(normalize_issn_key(entry.get("prism:issn")))
                            or by_issn.get(normalize_issn_key(entry.get("prism:eIssn")))
                        )
                        if not j_match:
                            continue
                        key = normalize_doi(entry.get("prism:doi")) or str(entry.get("dc:identifier") or "")
                        if key:
                            seen_keys.add(key)
                        consumer_fn(j_match, entry, qbody)
                    stat["count"] = len(seen_keys)
                    start += len(entries)
                    if start >= total:
                        stat["status"] = "complete"
                        break
                    if max_results and start >= max_results:
                        stat["status"] = "capped"
                        stat["error"] = "Scopus per-query cap ({}) reached; narrow query terms if needed.".format(max_results)
                        break
            except QuotaPause:
                statuses.append(stat)
                raise
            statuses.append(stat)
            print(
                "Scopus search {} {}: {} ({}/{})".format(scope, adjacent, stat["status"], stat["count"], stat["expected"]),
                file=sys.stderr,
                flush=True,
            )
    return statuses


def backfill_candidates_meta_abs(client, candidates):
    """Fetch ScienceDirect META_ABS only for 10.1016/ candidates lacking abstract or formal volume."""
    targets = [
        row for row in candidates
        if normalize_doi(row.get("doi") or row.get("record_id")).startswith("10.1016/")
        and (not (row.get("abstract") or "").strip() or not (row.get("print_date") or "").strip())
    ]
    stats = {"eligible": len(targets), "updated": 0, "abstracts_added": 0, "dates_added": 0}
    for idx, row in enumerate(targets):
        doi = normalize_doi(row.get("doi") or row.get("record_id"))
        payload = client.get_article(doi, view="META_ABS", pending_est=len(targets) - idx)
        if not payload:
            continue
        parsed = parse_article_payload(payload, doi=doi)
        if parsed.get("_cache_marker"):
            continue
        changed = False
        if parsed.get("abstract") and not (row.get("abstract") or "").strip():
            row["abstract"] = parsed["abstract"]
            row["abstract_source"] = "ScienceDirect"
            stats["abstracts_added"] += 1
            changed = True
        if parsed.get("volume") and not (row.get("volume") or "").strip():
            row["volume"] = parsed["volume"]
            changed = True
        if parsed.get("issue") and not (row.get("issue") or "").strip():
            row["issue"] = parsed["issue"]
            changed = True
        if parsed.get("pageRange") and not (row.get("pages_or_number") or "").strip():
            row["pages_or_number"] = parsed["pageRange"]
            changed = True
        # Assign formal print_date from Elsevier coverDate only when volume is already assigned (not Articles in Press).
        if parsed.get("volume") and len(parsed.get("coverDate") or "") >= 7 and not (row.get("print_date") or "").strip():
            row["print_date"] = parsed["coverDate"][:7]
            row["print_date_source"] = "elsevier-cover-date"
            stats["dates_added"] += 1
            changed = True
        if "ScienceDirect" not in row.setdefault("channels", []):
            row["channels"].append("ScienceDirect")
        if changed:
            stats["updated"] += 1
    return stats


def _load_dois_args(args):
    dois = []
    if getattr(args, "dois", None):
        dois.extend(d.strip() for d in args.dois.split(",") if d.strip())
    if getattr(args, "dois_file", None):
        for line in Path(args.dois_file).read_text(encoding="utf-8-sig").splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                dois.append(s)
    if getattr(args, "run_dir", None):
        cand_path = Path(args.run_dir) / "candidate_papers.jsonl"
        if cand_path.is_file():
            for line in cand_path.read_text(encoding="utf-8-sig").splitlines():
                if not line.strip():
                    continue
                rec = json.loads(line)
                d = normalize_doi(rec.get("doi") or rec.get("record_id"))
                if d.startswith("10.1016/"):
                    dois.append(d)
    seen = set()
    out = []
    for d in dois:
        nd = normalize_doi(d)
        if nd.startswith("10.1016/") and nd not in seen:
            seen.add(nd)
            out.append(nd)
    return out


def _cmd_check_env(args):
    out = {
        "elsevier_api_key": has_credential("ELSEVIER_API_KEY"),
        "elsevier_inst_token": has_credential("ELSEVIER_INST_TOKEN"),
        "openalex_api_key": has_credential("OPENALEX_API_KEY"),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def _cmd_quota_status(args):
    client = ElsevierClient(args.cache, offline=True)
    print(json.dumps(client.quota_state, ensure_ascii=False, indent=2))
    return 0


def _cmd_estimate(args):
    dois = _load_dois_args(args)
    client = ElsevierClient(args.cache, offline=True)
    need_meta = 0
    need_full = 0
    for d in dois:
        slug = sanitize_doi(d)
        fp = client.art_dir / (slug + "__FULL.json")
        mp = client.art_dir / (slug + "__META_ABS.json")
        has_full = _article_cache_reusable(fp, offline=False, refresh=False)
        has_meta = has_full or _article_cache_reusable(mp, offline=False, refresh=False)
        if not has_meta:
            need_meta += 1
        if not has_full:
            need_full += 1
    out = {
        "eligible_10_1016_dois": len(dois),
        "need_meta_abs_calls": need_meta,
        "need_full_calls": need_full,
        "quota_state": client.quota_state.get("endpoints") or {},
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _cmd_fetch(args, view):
    dois = _load_dois_args(args)
    client = ElsevierClient(
        args.cache,
        max_calls=args.max_calls,
        reserve=args.reserve,
        allow_below_reserve=args.allow_below_reserve,
        offline=args.offline,
        refresh=args.refresh,
    )
    ok = 0
    errors = 0
    for idx, d in enumerate(dois):
        payload = client.get_article(d, view=view, pending_est=len(dois) - idx)
        parsed = parse_article_payload(payload, doi=d) if payload else {}
        if payload and not parsed.get("_http_error"):
            ok += 1
        else:
            errors += 1
    out = {
        "view": view,
        "requested": len(dois),
        "ok_or_cached": ok,
        "errors": errors,
        "summary": client.summary(),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _cmd_digest(args):
    dois = _load_dois_args(args)
    client = ElsevierClient(args.cache, offline=True)
    terms = []
    if args.keywords:
        terms.extend(k.strip() for k in args.keywords.split(",") if k.strip())
    if args.plan and Path(args.plan).is_file():
        p = _load_json(args.plan)
        for g in ("direct_terms", "material_terms", "expansion_terms"):
            terms.extend(p.get(g) or [])
    base_kws = [
        "molecular dynamics", "reaxff", "airebo", "rebo", "tersoff", "lammps", "abaqus",
        "umat", "cohesive", "czm", "residual stress", "thermal stress", "tfmc", "kmc",
        "bond-boost", "nep", "machine learning", "pyrolytic carbon", "pyrocarbon",
        "timestep", "ensemble", "npt", "nvt", "fs", "ps", "ns", "validation", "experiment",
    ]
    all_kws = sorted({t.lower() for t in (terms + base_kws) if len(t.strip()) >= 2}, key=len, reverse=True)
    kw_re = re.compile("|".join(re.escape(k) for k in all_kws), re.I) if all_kws else None

    entries = []
    for d in dois:
        slug = sanitize_doi(d)
        raw = None
        view = None
        for v in ("FULL", "META_ABS"):
            p = client.art_dir / "{}__{}.json".format(slug, v)
            if p.is_file():
                raw = _load_json(p)
                view = v
                break
        if not raw:
            continue
        parsed = parse_article_payload(raw, doi=d)
        if parsed.get("_cache_marker"):
            continue
        orig = " ".join((parsed.get("originalText") or "").split())
        snips = []
        if len(orig) > 400 and kw_re:
            body = orig[: int(len(orig) * 0.78)]
            for s in re.split(r"(?<=[.!?])\s+", body):
                if 40 <= len(s) <= 320 and kw_re.search(s):
                    if not any(bad in s for bad in ("Copyright", "Elsevier", "https://doi.org", "et al.,")):
                        snips.append(s.strip())
                if len(snips) >= 8:
                    break
        entries.append({
            "doi": parsed.get("doi") or d,
            "view": view,
            "title": parsed.get("title") or "",
            "publicationName": parsed.get("publicationName") or "",
            "volume": parsed.get("volume") or "",
            "issue": parsed.get("issue") or "",
            "pageRange": parsed.get("pageRange") or "",
            "coverDate": parsed.get("coverDate") or "",
            "pubType": parsed.get("pubType") or "",
            "abstract": parsed.get("abstract") or "",
            "orig_len": parsed.get("orig_len") or 0,
            "body_snippets": snips,
        })

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.suffix.lower() == ".json":
        _save_json(out_path, entries)
    else:
        lines = []
        for e in entries:
            lines.append("=== {} [{} Vol.{} {} {}] ({}, orig_len={}) ===".format(
                e["doi"], e["publicationName"], e["volume"], e["pageRange"], e["coverDate"], e["view"], e["orig_len"]
            ))
            lines.append("TITLE: " + e["title"])
            lines.append("ABS: " + e["abstract"])
            if e["body_snippets"]:
                lines.append("BODY_SNIPPETS:")
                for s in e["body_snippets"]:
                    lines.append("  * " + s)
            lines.append("")
        out_path.write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({"digested": len(entries), "out": str(out_path)}, ensure_ascii=False))
    return 0


def _cmd_verify_no_leak(args):
    res = verify_no_secret_leak(args.paths)
    print(json.dumps(res, ensure_ascii=False))
    return 2 if res["leak_count"] > 0 else 0


def main():
    ap = argparse.ArgumentParser(description="Black-box Elsevier literature API helper")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("check-env", help="Report boolean credential availability without printing secrets")

    qs = sub.add_parser("quota-status", help="Inspect cached Elsevier weekly quota state offline")
    qs.add_argument("--cache", required=True, type=Path)

    est = sub.add_parser("estimate", help="Estimate uncached Elsevier article calls offline")
    est.add_argument("--cache", required=True, type=Path)
    est.add_argument("--run-dir", type=Path)
    est.add_argument("--dois")
    est.add_argument("--dois-file", type=Path)

    for cmd_name in ("fetch-meta", "fetch-full"):
        fp = sub.add_parser(cmd_name, help="Fetch Elsevier article metadata/abstract or full text")
        fp.add_argument("--cache", required=True, type=Path)
        fp.add_argument("--run-dir", type=Path)
        fp.add_argument("--dois")
        fp.add_argument("--dois-file", type=Path)
        fp.add_argument("--max-calls", type=int, default=DEFAULT_MAX_CALLS)
        fp.add_argument("--reserve", type=int, default=DEFAULT_RESERVE)
        fp.add_argument("--allow-below-reserve", action="store_true")
        fp.add_argument("--offline", action="store_true")
        fp.add_argument("--refresh", action="store_true")

    dg = sub.add_parser("digest", help="Extract clean offline evidence snippets from cached Elsevier JSON")
    dg.add_argument("--cache", required=True, type=Path)
    dg.add_argument("--run-dir", type=Path)
    dg.add_argument("--dois")
    dg.add_argument("--dois-file", type=Path)
    dg.add_argument("--plan", type=Path)
    dg.add_argument("--keywords")
    dg.add_argument("--out", required=True, type=Path)

    vl = sub.add_parser("verify-no-leak", help="Verify zero credential strings appear in target paths")
    vl.add_argument("--paths", nargs="+", required=True, type=Path)

    args = ap.parse_args()
    try:
        if args.cmd == "check-env":
            return _cmd_check_env(args)
        if args.cmd == "quota-status":
            return _cmd_quota_status(args)
        if args.cmd == "estimate":
            return _cmd_estimate(args)
        if args.cmd == "fetch-meta":
            return _cmd_fetch(args, "META_ABS")
        if args.cmd == "fetch-full":
            return _cmd_fetch(args, "FULL")
        if args.cmd == "digest":
            return _cmd_digest(args)
        if args.cmd == "verify-no-leak":
            return _cmd_verify_no_leak(args)
    except QuotaPause as pause:
        print("QUOTA_PAUSED: " + json.dumps(pause.payload, ensure_ascii=False), flush=True)
        return 3
    except (ValueError, KeyError, OSError) as exc:
        print("ERROR: " + sanitize_text(str(exc)), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
