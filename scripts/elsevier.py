"""Black-box multi-publisher literature API gateway (Elsevier, Springer Nature, Wiley TDM).

Security guarantees:
- Secrets (ELSEVIER_API_KEY, optional ELSEVIER_INST_TOKEN, optional OPENALEX_API_KEY,
  TDM_API_TOKEN, SPRINGER_META_API_KEY, SPRINGER_OA_API_KEY)
  are loaded strictly inside Python scripts from os.environ or ~/.env and are NEVER
  accepted via CLI arguments, printed, logged, or written to cache/manifest files.
- HTTP requests are restricted to explicit publisher API host allowlists
  with redirect scrubbing so credentials cannot leave authorized endpoints.
- Per-run call caps, daily limits, and weekly X-RateLimit-Remaining reserve floors
  pause cleanly with exit code 3 so the user can confirm before continuing.
"""

import argparse
import concurrent.futures
import datetime
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SKILL_VERSION = "3.3.0"
CN_TZ = datetime.timezone(datetime.timedelta(hours=8))
DEFAULT_MAX_CALLS = 600
DEFAULT_RESERVE = 2000
DEFAULT_SCOPUS_MAX_RESULTS = 200
DEFAULT_PACING_SECONDS = 0.26
TTL_DAYS = 7
UPDATE_CHECK_TTL_DAYS = 1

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
    "TDM_API_TOKEN",
    "SPRINGER_META_API_KEY",
    "SPRINGER_OA_API_KEY",
    "SPRINGER_API_KEY",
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


def _user_prefs_path():
    override = os.environ.get("CLS_USER_CONFIG")
    return Path(override) if override else (Path.home() / ".composites-literature-search.json")


def load_user_prefs(prefs_path=None):
    """Load non-secret user cache & upgrade preferences from ~/.composites-literature-search.json."""
    target = Path(prefs_path) if prefs_path else _user_prefs_path()
    try:
        if target.is_file():
            data = json.loads(target.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                return data
    except (OSError, PermissionError, ValueError):
        pass
    return {}


def save_user_prefs(prefs, prefs_path=None):
    """Atomically persist user cache & upgrade preferences."""
    target = Path(prefs_path) if prefs_path else _user_prefs_path()
    _save_json(target, prefs)
    return target


def suggested_non_cloud_cache_dir():
    """Return an OS-conventional non-cloud local cache path suggestion for first-run prompts."""
    if sys.platform.startswith("win"):
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return str((base / "composites-literature-search" / "cache").resolve())
    if sys.platform == "darwin":
        return str((Path.home() / "Library" / "Caches" / "composites-literature-search").resolve())
    base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    return str((base / "composites-literature-search").resolve())


def _is_cloud_synced_path(path):
    parts_lower = [p.lower() for p in Path(path).parts]
    markers = ("onedrive", "iclouddrive", "mobile documents", "dropbox", "nutstore", "坚果云", "baidusyncdisk")
    return any(any(m in part for m in markers) for part in parts_lower)


def _read_config_key(key_name, env_path=None):
    """Read a non-secret configuration key (e.g., LITERATURE_CACHE_DIR) from os.environ or ~/.env."""
    val = (os.environ.get(key_name) or "").strip()
    if val:
        return val
    target = Path(env_path) if env_path else _default_env_path()
    try:
        if target.is_file():
            for raw_line in target.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k.strip() != key_name:
                    continue
                v = v.strip()
                if len(v) >= 2 and ((v[0] == v[-1] == '"') or (v[0] == v[-1] == "'")):
                    v = v[1:-1]
                if v:
                    return v
    except (OSError, PermissionError):
        pass
    return ""


def resolve_cache_dir(
    explicit_cache=None,
    fallback_parent=None,
    env_path=None,
    prefs_path=None,
    require_configured=False,
):
    """Resolve user-configured shared cache path; never silently guess a personal drive."""
    if explicit_cache is not None and str(explicit_cache).strip():
        return Path(explicit_cache).expanduser().resolve()
    configured = _read_config_key("LITERATURE_CACHE_DIR", env_path=env_path)
    if configured:
        return Path(configured).expanduser().resolve()
    prefs = load_user_prefs(prefs_path=prefs_path)
    if prefs.get("cache_configured") is True:
        mode = prefs.get("cache_mode") or "global"
        if mode == "global" and prefs.get("cache_dir"):
            return Path(prefs["cache_dir"]).expanduser().resolve()
        if mode == "per_project":
            base = Path(fallback_parent).resolve() if fallback_parent else Path.cwd().resolve()
            return (base / ".literature-cache").resolve()
    if require_configured:
        raise ValueError(
            "CACHE_UNCONFIGURED: 尚未配置文献缓存存放目录。首次使用请先询问用户希望将全局共享缓存保存在哪个非云同步本地目录（推荐参考 {}），或确认沿用按项目分开缓存；随后运行 elsevier.py cache-config 保存选择（单次运行也可显式传入 --cache <目录>）。".format(
                suggested_non_cloud_cache_dir()
            )
        )
    return None


def has_credential(name, env_path=None):
    """Return boolean availability of a credential without exposing its value."""
    secrets = _read_secret_dict(env_path)
    if name == "ELSEVIER_INST_TOKEN":
        return bool(secrets.get("ELSEVIER_INST_TOKEN") or secrets.get("ELSEVIER_INSTTOKEN"))
    if name == "SPRINGER_META_API_KEY":
        return bool(secrets.get("SPRINGER_META_API_KEY") or secrets.get("SPRINGER_API_KEY"))
    if name == "SPRINGER_OA_API_KEY":
        return bool(secrets.get("SPRINGER_OA_API_KEY") or secrets.get("SPRINGER_API_KEY"))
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
        enc = urllib.parse.quote(secret, safe="")
        if enc and enc != secret and enc in out:
            out = out.replace(enc, "[REDACTED]")
    out = re.sub(r"(?i)(X-ELS-(?:APIKey|Insttoken)\s*[:=]\s*)\S+", r"\1[REDACTED]", out)
    out = re.sub(r"(?i)(Wiley-TDM-Client-Token\s*[:=]\s*)\S+", r"\1[REDACTED]", out)
    out = re.sub(r"(?i)(Authorization\s*[:=]\s*Bearer\s+)\S+", r"\1[REDACTED]", out)
    out = re.sub(r"(?i)(api[_-]?key\s*[:=&]\s*)[^&\s\"']+", r"\1[REDACTED]", out)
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


def parse_scopus_entry(entry):
    """Extract normalized bibliographic fields, full abstract, and authors from a Scopus search entry."""
    if not isinstance(entry, dict) or entry.get("error"):
        return {}
    vol = str(entry.get("volume") or entry.get("prism:volume") or "").strip()
    cover = str(entry.get("prism:coverDate") or "").strip()
    raw_desc = entry.get("dc:description") or ""
    if isinstance(raw_desc, dict):
        raw_desc = raw_desc.get("$") or ""
    elif not isinstance(raw_desc, str):
        raw_desc = ""
    abstract = " ".join(str(raw_desc).split())

    authors = []
    raw_authors = entry.get("author")
    if isinstance(raw_authors, dict):
        raw_authors = [raw_authors]
    if isinstance(raw_authors, list):
        for a in raw_authors:
            if not isinstance(a, dict):
                continue
            given = str(a.get("given-name") or "").strip()
            surname = str(a.get("surname") or "").strip()
            full_name = " ".join(filter(None, [given, surname])) or str(a.get("authname") or "").strip()
            if full_name and full_name not in authors:
                authors.append(full_name)
    if not authors:
        creator = str(entry.get("dc:creator") or "").strip()
        if creator:
            authors = [creator]

    keywords = []
    raw_kw = entry.get("authkeywords")
    if isinstance(raw_kw, str):
        keywords = [" ".join(k.split()) for k in raw_kw.split("|") if k.strip()]
    elif isinstance(raw_kw, list):
        for k in raw_kw:
            s = k.get("$") if isinstance(k, dict) else str(k)
            s = " ".join(str(s or "").split())
            if s and s not in keywords:
                keywords.append(s)

    title = entry.get("dc:title") or ""
    if isinstance(title, dict):
        title = title.get("$") or ""
    pages = str(entry.get("prism:pageRange") or entry.get("article-number") or "").strip()
    print_date = cover[:7] if (vol and len(cover) >= 7) else ""
    return {
        "doi": normalize_doi(entry.get("prism:doi")),
        "title": " ".join(str(title).split()),
        "authors": authors,
        "keywords": keywords,
        "volume": vol,
        "issue": str(entry.get("prism:issueIdentifier") or "").strip(),
        "pages_or_number": pages,
        "coverDate": cover,
        "print_date": print_date,
        "print_date_source": "scopus-cover-date" if print_date else "",
        "published_date": cover if len(cover) >= 4 else "",
        "abstract": abstract,
        "abstract_source": "Scopus COMPLETE" if abstract else "",
        "document_type": str(entry.get("subtypeDescription") or "").strip(),
        "scopus_id": str(entry.get("dc:identifier") or "").strip(),
    }


UPDATE_STATUS_RANK = {
    "": 0,
    "corrected": 1,
    "expression_of_concern": 2,
    "retraction_notice": 3,
    "retracted": 4,
}


def _date_parts_to_str(date_obj):
    if not isinstance(date_obj, dict):
        return ""
    parts = next(iter(date_obj.get("date-parts") or []), [])
    return "-".join(str(v).zfill(2) for v in parts if v is not None)


def classify_update_type(raw_type, label=""):
    """Normalize raw Crossref/Crossmark update type strings into standard categories."""
    combined = "{} {}".format(str(raw_type or ""), str(label or "")).strip().lower().replace("_", " ").replace("-", " ")
    if not combined:
        return ""
    tokens = combined.split()
    if any(tok in ("retraction", "removal", "withdrawal") for tok in tokens) or "retract" in combined or "withdraw" in combined:
        return "retraction"
    if "expression of concern" in combined or "concern" in tokens:
        return "expression_of_concern"
    if any(tok in ("correction", "erratum", "corrigendum", "addendum", "clarification") for tok in tokens):
        return "correction"
    return "correction"


def detect_title_update_signal(title, doc_type=""):
    """Inspect a record title and document type for retraction, concern, or correction markers."""
    text = " ".join(str(title or "").split())
    if text:
        if re.search(r"(?i)(?:^|\b)(?:RETRACTED\s*[:\-\]]|RETRACTED\s+ARTICLE\b|\[RETRACTED\]|\(RETRACTED\)|ARTICLE\s+WITHDRAWN\b|WITHDRAWN\s*:)", text):
            return "retracted", True
        if re.search(r"(?i)^(?:Retraction\s+notice\b|Retraction\s+of\b|Retraction\s+to\b|Retraction\s*:|Withdrawal\s+notice\b)", text):
            return "retraction_notice", False
        if re.search(r"(?i)(?:^|\b)Expression\s+of\s+Concern\b", text):
            return "expression_of_concern", False
        if re.search(r"(?i)^(?:Erratum|Corrigendum|Publisher['’]?s?\s+Correction|Author\s+Correction)\s*[:\b]", text):
            return "corrected", False
    dt_low = str(doc_type or "").strip().lower()
    if dt_low in ("erratum", "correction", "corrigendum"):
        return "corrected", False
    return "", False


def extract_crossref_update_info(item):
    """Extract normalized update notices, retraction boolean, and severity status from Crossref metadata."""
    if not isinstance(item, dict):
        return {"is_retracted": False, "update_status": "", "post_pub_updates": []}
    raw_title = item.get("title")
    if isinstance(raw_title, list):
        title = " ".join(str(next(iter(raw_title), "") or "").split())
    else:
        title = " ".join(str(raw_title or "").split())
    doc_type = str(item.get("type") or "").strip()

    notices = []
    seen = set()

    def _add_notice(notice_doi, raw_type, label="", source="", date_str="", direction="updated_by", notice_title=""):
        ndoi = normalize_doi(notice_doi)
        ctype = classify_update_type(raw_type, label) or "correction"
        key = (ndoi, ctype, direction, str(source or "").lower())
        if not ndoi or key in seen:
            return
        seen.add(key)
        rec = {
            "notice_doi": ndoi,
            "type": ctype,
            "label": str(label or raw_type or ctype).strip(),
            "source": str(source or "").strip(),
            "date": str(date_str or "").strip(),
            "direction": direction,
        }
        if notice_title:
            rec["notice_title"] = " ".join(str(notice_title).split())
        notices.append(rec)

    for direction, field in (("updated_by", "updated-by"), ("updates_target", "update-to")):
        raw_list = item.get(field)
        if isinstance(raw_list, dict):
            raw_list = [raw_list]
        if isinstance(raw_list, list):
            for entry in raw_list:
                if not isinstance(entry, dict):
                    continue
                _add_notice(
                    entry.get("DOI") or entry.get("doi") or "",
                    entry.get("type") or "",
                    label=entry.get("label") or "",
                    source=entry.get("source") or "crossref",
                    date_str=_date_parts_to_str(entry.get("updated")),
                    direction=direction,
                )

    relation = item.get("relation")
    if isinstance(relation, dict):
        rel_map = (
            ("is-retracted-by", "retraction", "updated_by"),
            ("is-updated-by", "correction", "updated_by"),
            ("retracts", "retraction", "updates_target"),
            ("updates", "correction", "updates_target"),
        )
        for rkey, default_type, direction in rel_map:
            rel_entries = relation.get(rkey)
            if isinstance(rel_entries, dict):
                rel_entries = [rel_entries]
            if isinstance(rel_entries, list):
                for entry in rel_entries:
                    if not isinstance(entry, dict):
                        continue
                    id_type = str(entry.get("id-type") or "").strip().lower()
                    if id_type in ("", "doi"):
                        _add_notice(
                            entry.get("id") or "",
                            default_type,
                            label=rkey,
                            source="crossref-relation",
                            direction=direction,
                        )

    title_sig, title_retracted = detect_title_update_signal(title, doc_type=doc_type)
    has_updated_retraction = any(n["direction"] == "updated_by" and n["type"] == "retraction" for n in notices)
    has_updated_concern = any(n["direction"] == "updated_by" and n["type"] == "expression_of_concern" for n in notices)
    has_target_retraction = any(n["direction"] == "updates_target" and n["type"] == "retraction" for n in notices)
    has_correction = any(n["type"] == "correction" for n in notices)

    is_retracted = bool(title_retracted or has_updated_retraction)
    status = ""
    if is_retracted:
        status = "retracted"
    elif title_sig == "retraction_notice" or has_target_retraction:
        status = "retraction_notice"
    elif has_updated_concern or title_sig == "expression_of_concern":
        status = "expression_of_concern"
    elif has_correction or title_sig == "corrected":
        status = "corrected"

    return {"is_retracted": is_retracted, "update_status": status, "post_pub_updates": notices}


def merge_post_pub_record(dest, row):
    """Merge retraction/correction status and override stale cached titles if newer title carries a flag."""
    if not isinstance(dest, dict) or not isinstance(row, dict):
        return
    if row.get("is_retracted"):
        dest["is_retracted"] = True
    cur_status = str(dest.get("update_status") or "")
    new_status = str(row.get("update_status") or "")
    if UPDATE_STATUS_RANK.get(new_status, 0) > UPDATE_STATUS_RANK.get(cur_status, 0):
        dest["update_status"] = new_status
    elif "update_status" not in dest:
        dest["update_status"] = cur_status
    if "is_retracted" not in dest:
        dest["is_retracted"] = False

    existing = dest.setdefault("post_pub_updates", [])
    seen = {
        (
            normalize_doi(n.get("notice_doi") or ""),
            str(n.get("type") or ""),
            str(n.get("direction") or ""),
            str(n.get("source") or "").lower(),
        )
        for n in existing if isinstance(n, dict)
    }
    for n in row.get("post_pub_updates") or []:
        if not isinstance(n, dict):
            continue
        k = (
            normalize_doi(n.get("notice_doi") or ""),
            str(n.get("type") or ""),
            str(n.get("direction") or ""),
            str(n.get("source") or "").lower(),
        )
        if k not in seen:
            seen.add(k)
            existing.append(n)

    new_title = str(row.get("title") or "").strip()
    cur_title = str(dest.get("title") or "").strip()
    if new_title and detect_title_update_signal(new_title)[0] and not detect_title_update_signal(cur_title)[0]:
        dest["title"] = new_title


def _validate_public_update_url(url):
    parts = urllib.parse.urlsplit(str(url or ""))
    host = (parts.hostname or "").lower()
    if parts.scheme.lower() != "https":
        raise ValueError("Blocked non-HTTPS public update check URL: " + str(parts.scheme))
    if host not in ("api.crossref.org", "api.openalex.org"):
        raise ValueError("Blocked non-allowlisted update check host: " + host)
    if not parts.path.startswith("/works"):
        raise ValueError("Blocked non-works path on public update endpoint: " + parts.path)
    return True


class _PublicUpdateNoRedirectAuthHandler(urllib.request.HTTPRedirectHandler):
    """Strip Authorization if redirecting and abort redirects leaving Crossref/OpenAlex works endpoints."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        try:
            _validate_public_update_url(resolved)
        except ValueError:
            for hdr_map in (getattr(req, "headers", {}), getattr(req, "unredirected_hdrs", {})):
                for k in list(hdr_map.keys()):
                    if k.lower() == "authorization":
                        hdr_map.pop(k, None)
            raise urllib.error.HTTPError(
                resolved,
                code,
                "Blocked cross-host redirect on public update check",
                headers,
                fp,
            )
        old_host = (urllib.parse.urlsplit(req.full_url).hostname or "").lower()
        new_host = (urllib.parse.urlsplit(resolved).hostname or "").lower()
        if new_host != old_host:
            for hdr_map in (getattr(req, "headers", {}), getattr(req, "unredirected_hdrs", {})):
                for k in list(hdr_map.keys()):
                    if k.lower() == "authorization":
                        hdr_map.pop(k, None)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _fetch_public_json(url, headers=None, env_path=None):
    _validate_public_update_url(url)
    hdrs = {"Accept": "application/json", "User-Agent": "composites-literature-search/3.3"}
    if headers:
        hdrs.update(headers)
    opener = urllib.request.build_opener(_PublicUpdateNoRedirectAuthHandler()) if urllib.request.urlopen is _ORIG_URLOPEN else None
    for attempt in range(2):
        req = urllib.request.Request(url, headers=hdrs, method="GET")
        try:
            if opener is not None:
                with opener.open(req, timeout=20) as resp:
                    return getattr(resp, "status", 200), json.loads(resp.read().decode("utf-8", errors="replace"))
            with urllib.request.urlopen(req, timeout=20) as resp:
                return getattr(resp, "status", 200), json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 500, 502, 503, 504) and attempt == 0:
                time.sleep(1.0)
                continue
            return exc.code, {"_http_error": exc.code, "error": sanitize_text("HTTP {} {}".format(exc.code, getattr(exc, "reason", "")), env_path)}
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            if attempt == 0 and not isinstance(exc, ValueError):
                time.sleep(0.8)
                continue
            return 0, {"_http_error": 0, "error": sanitize_text(str(exc), env_path)}
    return 0, {"_http_error": 0, "error": "Request retries exhausted"}


def check_doi_post_pub_updates(doi, cache_dir=None, refresh=False, offline=False, env_path=None):
    """Verify post-publication retraction, concern, and erratum status via bidirectional Crossref + OpenAlex lookups."""
    norm = normalize_doi(doi)
    empty = {
        "doi": norm,
        "is_retracted": False,
        "has_concern": False,
        "has_correction": False,
        "is_update_notice": False,
        "update_status": "",
        "latest_title": "",
        "notices": [],
        "sources_checked": [],
        "errors": [],
        "checked_at": "",
    }
    if not norm.startswith("10."):
        return empty

    cache_path = (Path(cache_dir) / "updates" / (sanitize_doi(norm) + ".json")) if cache_dir else None
    if cache_path and cache_path.is_file() and (offline or not refresh):
        try:
            cached = _load_json(cache_path)
            if isinstance(cached, dict) and (offline or _is_fresh(cached.get("checked_at"), UPDATE_CHECK_TTL_DAYS)):
                return cached
        except (OSError, ValueError):
            pass

    if offline:
        return empty

    encoded_doi = urllib.parse.quote(norm, safe="")
    merged_notices = []
    seen_notices = set()
    sources_checked = []
    errors = []
    latest_titles = []
    oa_retracted = False

    def _push_notice(rec):
        key = (
            normalize_doi(rec.get("notice_doi") or ""),
            str(rec.get("type") or ""),
            str(rec.get("direction") or ""),
            str(rec.get("source") or "").lower(),
        )
        if rec.get("notice_doi") and key not in seen_notices:
            seen_notices.add(key)
            merged_notices.append(rec)

    # 1. Direct Crossref lookup (/works/{doi})
    cr_code, cr_data = _fetch_public_json("https://api.crossref.org/works/" + encoded_doi, env_path=env_path)
    if cr_code == 200 and isinstance(cr_data, dict) and isinstance(cr_data.get("message"), dict):
        sources_checked.append("crossref_direct")
        msg = cr_data["message"]
        t = msg.get("title")
        cr_title = " ".join(str(next(iter(t), "") if isinstance(t, list) else (t or "")).split())
        if cr_title:
            latest_titles.append(cr_title)
        cr_info = extract_crossref_update_info(msg)
        for n in cr_info["post_pub_updates"]:
            _push_notice(n)
    elif cr_code != 404:
        errors.append("crossref_direct: " + str((cr_data or {}).get("error") or cr_code))

    # 2. Reverse Crossref lookup (/works?filter=updates:{doi}) for forward-only notices
    rev_url = (
        "https://api.crossref.org/works?rows=20&filter=updates:"
        + encoded_doi
        + "&select=DOI,title,type,update-to,published,published-online,published-print"
    )
    rv_code, rv_data = _fetch_public_json(rev_url, env_path=env_path)
    if rv_code == 200 and isinstance(rv_data, dict) and isinstance(rv_data.get("message"), dict):
        sources_checked.append("crossref_reverse")
        for item in (rv_data["message"].get("items") or []):
            if not isinstance(item, dict):
                continue
            n_doi = normalize_doi(item.get("DOI") or "")
            raw_nt = item.get("title")
            n_title = " ".join(str(next(iter(raw_nt), "") if isinstance(raw_nt, list) else (raw_nt or "")).split())
            fallback_date = (
                _date_parts_to_str(item.get("published-online"))
                or _date_parts_to_str(item.get("published-print"))
                or _date_parts_to_str(item.get("published"))
            )
            upd_list = item.get("update-to") or []
            if isinstance(upd_list, dict):
                upd_list = [upd_list]
            matched_entries = [u for u in upd_list if isinstance(u, dict) and normalize_doi(u.get("DOI")) == norm]
            for u in matched_entries:
                ctype = classify_update_type(u.get("type") or "", u.get("label") or "") or "correction"
                _push_notice({
                    "notice_doi": n_doi,
                    "notice_title": n_title,
                    "type": ctype,
                    "label": str(u.get("label") or u.get("type") or ctype).strip(),
                    "source": str(u.get("source") or "crossref-reverse").strip(),
                    "date": _date_parts_to_str(u.get("updated")) or fallback_date,
                    "direction": "updated_by_reverse",
                })
    elif rv_code != 404:
        errors.append("crossref_reverse: " + str((rv_data or {}).get("error") or rv_code))

    # 3. Free OpenAlex singleton lookup
    oa_url = "https://api.openalex.org/works/https://doi.org/" + encoded_doi + "?select=id,doi,display_name,is_retracted,type"
    oa_hdrs = {}
    oa_key = os.environ.get("OPENALEX_API_KEY") or get_openalex_key(env_path)
    if oa_key:
        oa_hdrs["Authorization"] = "Bearer " + oa_key
    oa_code, oa_data = _fetch_public_json(oa_url, headers=oa_hdrs, env_path=env_path)
    if oa_code == 200 and isinstance(oa_data, dict):
        sources_checked.append("openalex_singleton")
        if oa_data.get("display_name"):
            latest_titles.append(" ".join(str(oa_data["display_name"]).split()))
        if oa_data.get("is_retracted") is True:
            oa_retracted = True
    elif oa_code != 404:
        errors.append("openalex_singleton: " + str((oa_data or {}).get("error") or oa_code))

    chosen_title = ""
    for cand_t in latest_titles:
        if detect_title_update_signal(cand_t)[0]:
            chosen_title = cand_t
            break
    if not chosen_title and latest_titles:
        chosen_title = latest_titles[0]

    sig_status, sig_retracted = detect_title_update_signal(chosen_title)
    has_ret_notice = any(n["direction"] in ("updated_by", "updated_by_reverse") and n["type"] == "retraction" for n in merged_notices)
    has_concern = any(n["direction"] in ("updated_by", "updated_by_reverse") and n["type"] == "expression_of_concern" for n in merged_notices) or (sig_status == "expression_of_concern")
    has_correction = any(n["direction"] in ("updated_by", "updated_by_reverse") and n["type"] == "correction" for n in merged_notices) or (sig_status == "corrected")
    is_update_notice = bool(sig_status == "retraction_notice" or any(n["direction"] == "updates_target" and n["type"] == "retraction" for n in merged_notices))
    is_retracted = bool(oa_retracted or sig_retracted or has_ret_notice)

    status = ""
    if is_retracted:
        status = "retracted"
    elif is_update_notice:
        status = "retraction_notice"
    elif has_concern:
        status = "expression_of_concern"
    elif has_correction:
        status = "corrected"

    result = {
        "doi": norm,
        "is_retracted": is_retracted,
        "has_concern": has_concern,
        "has_correction": has_correction,
        "is_update_notice": is_update_notice,
        "update_status": status,
        "latest_title": chosen_title,
        "notices": merged_notices,
        "sources_checked": sources_checked,
        "errors": errors,
        "checked_at": _now_utc_iso(),
    }
    if cache_path and sources_checked:
        try:
            _save_json(cache_path, result)
        except OSError:
            pass
    return result


def check_dois_post_pub_updates(dois, cache_dir=None, refresh=False, offline=False, max_workers=4, env_path=None):
    """Concurrently verify post-publication retraction/concern/erratum status across a DOI list."""
    clean_dois = []
    seen = set()
    for d in dois:
        nd = normalize_doi(d)
        if nd.startswith("10.") and nd not in seen:
            seen.add(nd)
            clean_dois.append(nd)
    if not clean_dois:
        return {}
    workers = min(int(max_workers), len(clean_dois))
    out = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        future_map = {
            pool.submit(check_doi_post_pub_updates, d, cache_dir=cache_dir, refresh=refresh, offline=offline, env_path=env_path): d
            for d in clean_dois
        }
        for fut, d in future_map.items():
            try:
                out[d] = fut.result()
            except Exception as exc:
                out[d] = {
                    "doi": d,
                    "is_retracted": False,
                    "has_concern": False,
                    "has_correction": False,
                    "is_update_notice": False,
                    "update_status": "",
                    "latest_title": "",
                    "notices": [],
                    "sources_checked": [],
                    "errors": [sanitize_text(str(exc), env_path)],
                    "checked_at": "",
                }
    return {d: out[d] for d in clean_dois if d in out}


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
        scopus_view="auto",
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
        mode = str(scopus_view or "auto").strip().upper()
        if mode not in ("AUTO", "COMPLETE", "STANDARD"):
            raise ValueError("Invalid scopus_view: " + str(scopus_view))
        self.scopus_view = mode
        self.effective_scopus_view = "STANDARD" if mode == "STANDARD" else "COMPLETE"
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

    def scopus_page(self, query_str, start=0, count=25, view=None, pending_est=0):
        """Fetch or replay one Scopus Search page (7-day cache TTL); auto-downgrades COMPLETE->STANDARD if unentitled."""
        req_view = str(view).strip().upper() if view else self.effective_scopus_view
        if req_view not in ("COMPLETE", "STANDARD"):
            req_view = "STANDARD"
        eff_count = min(int(count), 25) if req_view == "COMPLETE" else int(count)

        def _cache_path_for(vname):
            blob = {"q": query_str, "start": start, "count": eff_count}
            if vname == "COMPLETE":
                blob["view"] = "COMPLETE"
            h = hashlib.sha256(json.dumps(blob, sort_keys=True).encode("utf-8")).hexdigest()
            return self.scopus_dir / (h + ".json")

        page_path = _cache_path_for(req_view)
        if page_path.is_file() and (self.offline or (not self.refresh and _is_fresh(_load_json(page_path).get("_retrieved_at"), TTL_DAYS))):
            self.cache_hits += 1
            return _load_json(page_path), True

        if self.offline:
            if view is None and req_view == "COMPLETE":
                std_path = _cache_path_for("STANDARD")
                if std_path.is_file():
                    self.cache_hits += 1
                    return _load_json(std_path), True
            return None, False

        query_params = {"query": query_str, "count": eff_count, "start": start}
        if req_view == "COMPLETE":
            query_params["view"] = "COMPLETE"
        params = urllib.parse.urlencode(query_params)
        url = "https://api.elsevier.com/content/search/scopus?" + params
        code, payload = self._request_json(url, bucket="scopus", pending_est=pending_est)
        if code == 200 and isinstance(payload, dict) and "search-results" in payload:
            wrapped = dict(payload)
            wrapped["_retrieved_at"] = _now_utc_iso()
            wrapped["_query"] = query_str
            wrapped["_view"] = req_view
            _save_json(page_path, wrapped)
            return wrapped, False
        if req_view == "COMPLETE" and code in (400, 401, 403) and view is None and self.scopus_view == "AUTO":
            self.effective_scopus_view = "STANDARD"
            return self.scopus_page(query_str, start=start, count=count, view="STANDARD", pending_est=pending_est)
        return {"_http_error": code, "error": (payload or {}).get("error") or ("HTTP " + str(code))}, False

    def summary(self):
        return {
            "enabled": True,
            "scopus_view": self.effective_scopus_view,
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


def backfill_candidates_scopus_complete(client, candidates, batch_size=18):
    """Fetch Scopus COMPLETE view in DOI batches for candidates still missing abstracts or full metadata."""
    by_doi = {}
    targets = []
    for row in candidates:
        doi = normalize_doi(row.get("doi") or row.get("record_id"))
        if not doi or not doi.startswith("10."):
            continue
        needs_abs = not (row.get("abstract") or "").strip()
        needs_date = not (row.get("print_date") or "").strip()
        needs_authors = len(row.get("authors") or []) <= 1
        if needs_abs or needs_date or needs_authors:
            by_doi[doi] = row
            targets.append(doi)

    stats = {
        "eligible": len(targets),
        "batches": 0,
        "updated": 0,
        "abstracts_added": 0,
        "authors_updated": 0,
        "dates_added": 0,
        "scopus_view": client.effective_scopus_view,
    }
    if not targets or client.effective_scopus_view == "STANDARD":
        return stats

    batches = _chunks(targets, max(1, min(int(batch_size), 25)))
    for idx, chunk in enumerate(batches):
        if client.effective_scopus_view == "STANDARD":
            break
        q = " OR ".join('DOI("{}")'.format(d) for d in chunk)
        data, _ = client.scopus_page(q, start=0, count=25, pending_est=len(batches) - idx)
        stats["batches"] += 1
        stats["scopus_view"] = client.effective_scopus_view
        if client.effective_scopus_view == "STANDARD" or not data or "_http_error" in data:
            if client.effective_scopus_view == "STANDARD":
                break
            continue
        entries = ((data.get("search-results") or {}).get("entry")) or []
        for entry in entries:
            parsed = parse_scopus_entry(entry)
            edoi = parsed.get("doi")
            if not edoi or edoi not in by_doi:
                continue
            row = by_doi[edoi]
            changed = False
            if parsed.get("abstract") and not (row.get("abstract") or "").strip():
                row["abstract"] = parsed["abstract"]
                row["abstract_source"] = "Scopus COMPLETE"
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
                row["print_date_source"] = "scopus-cover-date"
                stats["dates_added"] += 1
                changed = True
            if parsed.get("abstract") and "Scopus COMPLETE" not in row.setdefault("channels", []):
                row["channels"].append("Scopus COMPLETE")
            if changed:
                stats["updated"] += 1
    return stats


def _import_publishers():
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import publishers  # noqa: E402
    return publishers


def _load_candidate_map(run_dir):
    out = {}
    if not run_dir:
        return out
    cand_path = Path(run_dir) / "candidate_papers.jsonl"
    if not cand_path.is_file():
        return out
    for line in cand_path.read_text(encoding="utf-8-sig").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        d = normalize_doi(rec.get("doi") or rec.get("record_id"))
        if d.startswith("10."):
            out[d] = rec
    return out


def _load_dois_args(args, prefixes=None):
    dois = []
    explicit_only = bool(getattr(args, "dois", None) or getattr(args, "dois_file", None))
    if getattr(args, "dois", None):
        dois.extend(d.strip() for d in args.dois.split(",") if d.strip())
    if getattr(args, "dois_file", None):
        for line in Path(args.dois_file).read_text(encoding="utf-8-sig").splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                dois.append(s)
    if not explicit_only and getattr(args, "run_dir", None):
        cand_path = Path(args.run_dir) / "candidate_papers.jsonl"
        if cand_path.is_file():
            for line in cand_path.read_text(encoding="utf-8-sig").splitlines():
                if not line.strip():
                    continue
                rec = json.loads(line)
                d = normalize_doi(rec.get("doi") or rec.get("record_id"))
                if d:
                    dois.append(d)
    seen = set()
    out = []
    for d in dois:
        nd = normalize_doi(d)
        if not nd.startswith("10."):
            continue
        if prefixes is not None and not nd.startswith(prefixes):
            continue
        if nd not in seen:
            seen.add(nd)
            out.append(nd)
    return out


def _inspect_install_and_caches(resolved_cache, project_dir=None, check_legacy_caches=True, check_duplicate_skills=True):
    """Detect legacy per-project caches, cloud-synced cache paths, and older/duplicate skill installs."""
    legacy_caches = []
    duplicate_skills = []
    notices = []

    resolved_str = str(resolved_cache.resolve()) if resolved_cache else ""
    if resolved_cache and check_legacy_caches and _is_cloud_synced_path(resolved_cache):
        notices.append(
            "当前缓存路径位于云同步目录（{}），大量小文件可能触发网盘频繁同步与卡顿，建议迁至非云同步本地目录。".format(
                resolved_str
            )
        )

    if check_legacy_caches:
        roots = [Path.cwd().resolve(), Path.cwd().resolve().parent]
        if project_dir:
            pd = Path(project_dir).expanduser().resolve()
            roots.extend([pd, pd.parent])
        cand_dirs = []
        seen_cands = set()

        def _add_cand(p):
            try:
                rp = p.resolve()
            except OSError:
                return
            key = str(rp).lower()
            if resolved_str and key == resolved_str.lower():
                return
            if key not in seen_cands:
                seen_cands.add(key)
                cand_dirs.append(rp)

        for r in roots:
            _add_cand(r / ".literature-cache")
            _add_cand(r / ".elsevier-cache")
            try:
                if r.is_dir():
                    for sub in r.glob("*/.literature-cache"):
                        _add_cand(sub)
                    for sub in r.glob("*/.elsevier-cache"):
                        _add_cand(sub)
            except OSError:
                pass
        _add_cand(Path.home() / ".literature-cache")

        for cd in cand_dirs:
            try:
                if not cd.is_dir():
                    continue
                bytes_exact = 0
                cnt = 0
                for root_p, _, fns in os.walk(str(cd)):
                    rp_obj = Path(root_p)
                    for fn in fns:
                        cnt += 1
                        try:
                            bytes_exact += (rp_obj / fn).stat().st_size
                        except OSError:
                            pass
                        if cnt >= 5000:
                            break
                    if cnt >= 5000:
                        break
                if cnt > 0:
                    legacy_caches.append({
                        "path": str(cd),
                        "files": cnt,
                        "files_truncated": cnt >= 5000,
                        "approx_mb": round(bytes_exact / (1024.0 * 1024.0), 2),
                    })
            except OSError:
                continue
        if legacy_caches:
            desc = "；".join("{}（{} 个文件，约 {} MB）".format(c["path"], c["files"], c["approx_mb"]) for c in legacy_caches[:5])
            notices.append(
                "检测到旧版分散缓存目录：{}。可执行 elsevier.py migrate-cache 合并至共享缓存以免重复消耗配额；若您确认需要保留按项目分开缓存，可执行 elsevier.py cache-config --dismiss-legacy-check 以后不再检查。".format(
                    desc
                )
            )

    if check_duplicate_skills:
        this_skill = Path(__file__).resolve().parents[1]
        base_dirs = [Path.cwd().resolve()]
        if project_dir:
            base_dirs.append(Path(project_dir).expanduser().resolve())
        skill_cands = []
        for b in base_dirs:
            skill_cands.append(("workspace", b / ".agents" / "skills" / "composites-literature-search"))
            skill_cands.append(("workspace", b / ".gemini" / "skills" / "composites-literature-search"))
            skill_cands.append(("workspace", b / ".claude" / "skills" / "composites-literature-search"))
        home = Path.home()
        skill_cands.extend([
            ("global", home / ".gemini" / "config" / "skills" / "composites-literature-search"),
            ("global", home / ".gemini" / "antigravity" / "skills" / "composites-literature-search"),
            ("global", home / ".claude" / "skills" / "composites-literature-search"),
            ("global", home / ".codex" / "skills" / "composites-literature-search"),
        ])
        seen_sk = {str(this_skill).lower()}
        for scope, sk in skill_cands:
            try:
                rsk = sk.resolve()
            except OSError:
                continue
            k = str(rsk).lower()
            if k in seen_sk or not (rsk / "SKILL.md").is_file():
                continue
            seen_sk.add(k)
            el_py = rsk / "scripts" / "elsevier.py"
            pub_py = rsk / "scripts" / "publishers.py"
            other_ver = "unknown_or_legacy"
            if el_py.is_file():
                try:
                    m = re.search(r'SKILL_VERSION\s*=\s*["\']([^"\']+)["\']', el_py.read_text(encoding="utf-8", errors="ignore"))
                    if m:
                        other_ver = m.group(1)
                except OSError:
                    pass
            duplicate_skills.append({
                "scope": scope,
                "path": str(rsk),
                "version": other_ver,
                "has_publishers_module": pub_py.is_file(),
            })
            notices.append(
                "检测到另一份{}技能副本：{}（版本 {}）。项目级旧副本优先级可能遮蔽当前新版（{}），建议清理或同步更新。".format(
                    "工作区级" if scope == "workspace" else "全局", str(rsk), other_ver, SKILL_VERSION
                )
            )

    return legacy_caches, duplicate_skills, notices


def _cmd_check_env(args):
    prefs = load_user_prefs()
    env_cache = _read_config_key("LITERATURE_CACHE_DIR")
    resolved = resolve_cache_dir(
        explicit_cache=getattr(args, "cache", None),
        fallback_parent=getattr(args, "project_dir", None),
        require_configured=False,
    )
    is_configured = bool(env_cache or prefs.get("cache_configured") or getattr(args, "cache", None))
    cache_mode = "env_override" if env_cache else (prefs.get("cache_mode") or "unconfigured")
    dismissed = bool(prefs.get("legacy_check_dismissed"))
    already_checked = bool(is_configured and prefs.get("checked_skill_version") == SKILL_VERSION)
    force_scan = bool(getattr(args, "scan_legacy", False))
    should_scan = force_scan or (not already_checked and (not is_configured or not dismissed))

    legacy_caches = []
    duplicate_skills = []
    notices = []
    if should_scan:
        check_caches = force_scan or (not dismissed and cache_mode != "per_project")
        legacy_caches, duplicate_skills, notices = _inspect_install_and_caches(
            resolved,
            project_dir=getattr(args, "project_dir", None),
            check_legacy_caches=check_caches,
            check_duplicate_skills=True,
        )
        if is_configured and not notices and prefs.get("checked_skill_version") != SKILL_VERSION:
            updated = dict(prefs)
            updated["skill_version"] = SKILL_VERSION
            updated["checked_skill_version"] = SKILL_VERSION
            try:
                save_user_prefs(updated)
            except (OSError, PermissionError):
                pass

    if not is_configured:
        notices.insert(
            0,
            "尚未设置文献缓存目录：首次使用前请询问用户选择非云同步全局共享目录（推荐参考 {}）或按项目分开缓存，再用 elsevier.py cache-config 保存。".format(
                suggested_non_cloud_cache_dir()
            ),
        )

    out = {
        "skill_version": SKILL_VERSION,
        "elsevier_api_key": has_credential("ELSEVIER_API_KEY"),
        "elsevier_inst_token": has_credential("ELSEVIER_INST_TOKEN"),
        "openalex_api_key": has_credential("OPENALEX_API_KEY"),
        "tdm_api_token": has_credential("TDM_API_TOKEN"),
        "springer_meta_api_key": has_credential("SPRINGER_META_API_KEY"),
        "springer_oa_api_key": has_credential("SPRINGER_OA_API_KEY"),
        "cache_configured": is_configured,
        "cache_mode": cache_mode,
        "default_cache_dir": str(resolved) if resolved else None,
        "suggested_cache_dir": suggested_non_cloud_cache_dir(),
        "legacy_check_dismissed": dismissed,
        "scan_skipped_reason": "already_checked_for_current_version" if not should_scan else "",
        "legacy_caches": legacy_caches,
        "duplicate_skills": duplicate_skills,
        "upgrade_notices": notices,
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def _cmd_cache_config(args):
    prefs = load_user_prefs()
    if args.mode:
        if args.mode == "global":
            if not args.path:
                raise ValueError("--mode global 需要同时传入 --path <全局缓存路径>")
            target = Path(args.path).expanduser().resolve()
            target.mkdir(parents=True, exist_ok=True)
            prefs["cache_mode"] = "global"
            prefs["cache_dir"] = str(target)
        else:
            prefs["cache_mode"] = "per_project"
        prefs["cache_configured"] = True
    if args.dismiss_legacy_check:
        prefs["legacy_check_dismissed"] = True
    if args.reset_legacy_check:
        prefs["legacy_check_dismissed"] = False
        prefs.pop("checked_skill_version", None)
    prefs["skill_version"] = SKILL_VERSION
    if not args.reset_legacy_check:
        prefs["checked_skill_version"] = SKILL_VERSION
    prefs["updated_at"] = _now_utc_iso()
    saved_path = save_user_prefs(prefs)
    out = {
        "config_file": str(saved_path),
        "cache_configured": bool(prefs.get("cache_configured")),
        "cache_mode": prefs.get("cache_mode") or "unconfigured",
        "cache_dir": prefs.get("cache_dir") or None,
        "legacy_check_dismissed": bool(prefs.get("legacy_check_dismissed")),
        "cloud_sync_warning": bool(prefs.get("cache_mode") == "global" and prefs.get("cache_dir") and _is_cloud_synced_path(prefs["cache_dir"])),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _should_replace_cache_file(rel_path, src_file, dst_file):
    if not dst_file.exists():
        return True
    name = src_file.name.lower()
    if name == "quota_state.json":
        try:
            s_obj = _load_json(src_file)
            d_obj = _load_json(dst_file)
            s_eps = (s_obj.get("endpoints") or {}) if isinstance(s_obj, dict) else {}
            d_eps = (d_obj.get("endpoints") or {}) if isinstance(d_obj, dict) else {}
            s_ts = max([str(v.get("updated_at") or "") for v in s_eps.values()] + [""])
            d_ts = max([str(v.get("updated_at") or "") for v in d_eps.values()] + [""])
            return s_ts > d_ts
        except (OSError, ValueError):
            return False
    if name == "manifest.json":
        try:
            s_obj = _load_json(src_file)
            d_obj = _load_json(dst_file)
            return s_obj.get("status") == "complete" and d_obj.get("status") != "complete"
        except (OSError, ValueError):
            return False
    return False


def _rmtree_force(target_dir):
    """Remove directory tree across OSes, clearing Windows/OneDrive read-only flags and retrying brief sync locks."""

    def _clear_win_readonly(p):
        if sys.platform.startswith("win"):
            try:
                import ctypes
                k32 = ctypes.windll.kernel32
                attr = k32.GetFileAttributesW(str(p))
                if attr != -1 and (attr & 7):
                    k32.SetFileAttributesW(str(p), attr & ~7)
            except Exception:
                pass
        try:
            os.chmod(p, stat.S_IWRITE)
        except OSError:
            pass

    def _retry_remove(func, p, exc):
        if func not in (os.unlink, os.rmdir, os.remove):
            raise exc
        for delay in (0.0, 0.15, 0.4, 1.0):
            if delay > 0:
                time.sleep(delay)
            _clear_win_readonly(p)
            try:
                func(p)
                return
            except OSError as retry_exc:
                if not Path(p).exists():
                    return
                exc = retry_exc
        raise exc

    if sys.version_info >= (3, 12):
        shutil.rmtree(str(target_dir), onexc=_retry_remove)
    else:
        shutil.rmtree(str(target_dir), onerror=lambda f, p, ei: _retry_remove(f, p, ei[1]))


def _cmd_migrate_cache(args):
    target = resolve_cache_dir(explicit_cache=args.target, require_configured=True)
    target.mkdir(parents=True, exist_ok=True)
    target_key = str(target.resolve()).lower()

    copied = 0
    skipped = 0
    bytes_copied = 0
    merged_sources = []

    for raw_src in args.sources:
        src = Path(raw_src).expanduser().resolve()
        if not src.is_dir():
            raise ValueError("Source cache directory does not exist: " + str(src))
        if str(src).lower() == target_key:
            merged_sources.append({"source": str(src), "status": "skipped_same_as_target"})
            continue

        src_rels = []
        src_copied = 0
        src_skipped = 0
        for root_p, _, filenames in os.walk(str(src)):
            rp = Path(root_p)
            for fn in filenames:
                sf = rp / fn
                rel = sf.relative_to(src)
                src_rels.append(rel)
                df = target / rel
                df.parent.mkdir(parents=True, exist_ok=True)
                if _should_replace_cache_file(rel, sf, df):
                    shutil.copy2(str(sf), str(df))
                    sz = sf.stat().st_size
                    bytes_copied += sz
                    copied += 1
                    src_copied += 1
                else:
                    skipped += 1
                    src_skipped += 1

        deleted = False
        if args.delete_source:
            missing = [str(rel) for rel in src_rels if not (target / rel).is_file()]
            if missing:
                raise OSError("Verification failed before deleting source {}; missing files: {}".format(src, missing[:3]))
            _rmtree_force(src)
            deleted = True

        merged_sources.append({
            "source": str(src),
            "copied_files": src_copied,
            "skipped_existing": src_skipped,
            "deleted_source": deleted,
        })

    prefs = load_user_prefs()
    if prefs:
        prefs["skill_version"] = SKILL_VERSION
        prefs["checked_skill_version"] = SKILL_VERSION
        try:
            save_user_prefs(prefs)
        except (OSError, PermissionError):
            pass

    out = {
        "target_cache_dir": str(target),
        "copied_files": copied,
        "skipped_existing": skipped,
        "bytes_copied": bytes_copied,
        "sources": merged_sources,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _cmd_quota_status(args):
    pub = _import_publishers()
    cache_dir = resolve_cache_dir(getattr(args, "cache", None), require_configured=False)
    if cache_dir is None:
        out = {
            "cache_configured": False,
            "cache_dir": None,
            "message": "尚未配置全局或按项目缓存目录；请先运行 elsevier.py cache-config。",
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    el_client = ElsevierClient(cache_dir, offline=True)
    sp_client = pub.SpringerClient(cache_dir, offline=True)
    sp_client._bucket_state("springer_meta")
    sp_client._bucket_state("springer_oa")
    wi_client = pub.WileyTDMClient(cache_dir, offline=True)
    out = {
        "cache_configured": True,
        "cache_dir": str(cache_dir),
        "elsevier": el_client.quota_state,
        "springer": sp_client.quota_state.get("endpoints") or {},
        "wiley": wi_client.summary(),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _cmd_estimate(args):
    pub = _import_publishers()
    fallback_p = args.run_dir.resolve().parent if getattr(args, "run_dir", None) else None
    cache_dir = resolve_cache_dir(getattr(args, "cache", None), fallback_parent=fallback_p, require_configured=True)
    dois = _load_dois_args(args, prefixes=None)
    el_client = ElsevierClient(cache_dir, offline=True)
    sp_client = pub.SpringerClient(cache_dir, offline=True)
    wi_client = pub.WileyTDMClient(cache_dir, offline=True)

    need_meta = 0
    need_full = 0
    el_count = 0
    sp_count = 0
    need_sp_jats = 0
    wi_count = 0
    need_wi_pdf = 0
    other_count = 0

    for d in dois:
        slug = sanitize_doi(d)
        if d.startswith("10.1016/"):
            el_count += 1
            fp = el_client.art_dir / (slug + "__FULL.json")
            mp = el_client.art_dir / (slug + "__META_ABS.json")
            has_full = _article_cache_reusable(fp, offline=False, refresh=False)
            has_meta = has_full or _article_cache_reusable(mp, offline=False, refresh=False)
            if not has_meta:
                need_meta += 1
            if not has_full:
                need_full += 1
        elif pub.is_springer_doi(d):
            sp_count += 1
            jp = sp_client.oa_jats_dir / (slug + "__JATS.json")
            if not jp.is_file():
                need_sp_jats += 1
        elif pub.is_wiley_doi(d):
            wi_count += 1
            pp = wi_client.pdf_dir / (slug + ".pdf")
            if not pp.is_file():
                need_wi_pdf += 1
        else:
            other_count += 1

    out = {
        "cache_dir": str(cache_dir),
        "total_dois": len(dois),
        "elsevier_10_1016": {
            "eligible": el_count,
            "need_meta_abs_calls": need_meta,
            "need_full_calls": need_full,
        },
        "springer_oa": {
            "eligible": sp_count,
            "need_jats_calls": need_sp_jats,
        },
        "wiley_tdm": {
            "eligible": wi_count,
            "need_pdf_downloads": need_wi_pdf,
        },
        "other_or_external_oa": other_count,
        "quota_state": {
            "elsevier": el_client.quota_state.get("endpoints") or {},
            "springer": sp_client.quota_state.get("endpoints") or {},
            "wiley": wi_client.summary(),
        },
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _cmd_fetch(args, view):
    pub = _import_publishers()
    fallback_p = args.run_dir.resolve().parent if getattr(args, "run_dir", None) else None
    cache_dir = resolve_cache_dir(getattr(args, "cache", None), fallback_parent=fallback_p, require_configured=True)
    pub_mode = getattr(args, "publishers", "auto") if view == "FULL" else "auto"
    cand_map = _load_candidate_map(getattr(args, "run_dir", None))

    if view == "META_ABS":
        dois = _load_dois_args(args, prefixes=("10.1016/",) + pub.SPRINGER_DOI_PREFIXES)
        el_client = ElsevierClient(
            cache_dir,
            max_calls=args.max_calls,
            reserve=args.reserve,
            allow_below_reserve=args.allow_below_reserve,
            offline=args.offline,
            refresh=args.refresh,
        )
        sp_client = pub.SpringerClient(cache_dir, offline=args.offline, refresh=args.refresh)
        ok = 0
        errors = 0
        sp_rows = []
        for idx, d in enumerate(dois):
            if d.startswith("10.1016/"):
                payload = el_client.get_article(d, view="META_ABS", pending_est=len(dois) - idx)
                parsed = parse_article_payload(payload, doi=d) if payload else {}
                if payload and not parsed.get("_http_error"):
                    ok += 1
                else:
                    errors += 1
            elif pub.is_springer_doi(d):
                sp_rows.append({"doi": d, "abstract": "", "authors": [], "print_date": ""})
        sp_stats = {}
        if sp_rows:
            sp_stats = pub.backfill_candidates_springer_meta(sp_client, sp_rows)
            ok += sum(1 for r in sp_rows if (r.get("abstract") or "").strip())
            errors += sum(1 for r in sp_rows if not (r.get("abstract") or "").strip())
        out = {
            "cache_dir": str(cache_dir),
            "view": view,
            "requested": len(dois),
            "ok_or_cached": ok,
            "errors": errors,
            "elsevier_summary": el_client.summary(),
            "springer_backfill": sp_stats,
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    dois = _load_dois_args(args, prefixes=None)
    el_client = ElsevierClient(
        cache_dir,
        max_calls=args.max_calls,
        reserve=args.reserve,
        allow_below_reserve=args.allow_below_reserve,
        offline=args.offline,
        refresh=args.refresh,
    )
    sp_client = pub.SpringerClient(
        cache_dir,
        max_calls=getattr(args, "springer_max_calls", pub.DEFAULT_SPRINGER_MAX_CALLS),
        reserve=getattr(args, "springer_reserve", pub.DEFAULT_SPRINGER_RESERVE),
        allow_below_reserve=args.allow_below_reserve,
        offline=args.offline,
        refresh=args.refresh,
    )
    wi_client = pub.WileyTDMClient(
        cache_dir,
        offline=args.offline,
        refresh=args.refresh,
    )

    el_dois = [d for d in dois if d.startswith("10.1016/") and pub_mode in ("auto", "elsevier")]
    sp_dois = [d for d in dois if pub.is_springer_doi(d) and pub_mode in ("auto", "springer")]
    wi_dois = [d for d in dois if pub.is_wiley_doi(d) and pub_mode in ("auto", "wiley")]
    other_dois = [d for d in dois if d not in el_dois and d not in sp_dois and d not in wi_dois]

    el_ok = el_err = 0
    for idx, d in enumerate(el_dois):
        payload = el_client.get_article(d, view="FULL", pending_est=len(el_dois) - idx)
        parsed = parse_article_payload(payload, doi=d) if payload else {}
        if payload and not parsed.get("_http_error"):
            el_ok += 1
        else:
            el_err += 1

    manual_or_external = []
    sp_ok = sp_non_oa = sp_err = 0
    for idx, d in enumerate(sp_dois):
        cand = cand_map.get(d) or {}
        known_oa = cand.get("is_oa")
        res = sp_client.get_oa_jats(d, known_is_oa=known_oa, pending_est=len(sp_dois) - idx)
        if res is None:
            sp_err += 1
            manual_or_external.append({
                "doi": d,
                "publisher": "Springer/Nature",
                "reason": "no_key_or_offline_miss",
                "manual_url": cand.get("open_access_url") or ("https://doi.org/" + d),
            })
        elif res.get("_cache_marker") in ("not_oa", "not_oa_skipped"):
            sp_non_oa += 1
            manual_or_external.append({
                "doi": d,
                "publisher": "Springer/Nature",
                "reason": res.get("_cache_marker"),
                "manual_url": cand.get("open_access_url") or ("https://doi.org/" + d),
            })
        elif res.get("_http_error"):
            sp_err += 1
            manual_or_external.append({
                "doi": d,
                "publisher": "Springer/Nature",
                "reason": res.get("error") or ("http_" + str(res.get("_http_error"))),
                "manual_url": cand.get("open_access_url") or ("https://doi.org/" + d),
            })
        else:
            sp_ok += 1

    wi_ok = wi_err = 0
    for d in wi_dois:
        cand = cand_map.get(d) or {}
        known_oa = cand.get("is_oa")
        res = wi_client.download_pdf(d, known_is_oa=known_oa)
        st = res.get("status")
        if st in ("downloaded", "cached"):
            wi_ok += 1
        else:
            wi_err += 1
            entry = {
                "doi": d,
                "publisher": "Wiley",
                "reason": st,
                "manual_url": res.get("manual_url") or ("https://onlinelibrary.wiley.com/doi/epdf/" + d),
            }
            if res.get("error"):
                entry["error"] = res["error"]
            manual_or_external.append(entry)

    for d in other_dois:
        cand = cand_map.get(d) or {}
        manual_or_external.append({
            "doi": d,
            "publisher": "Other",
            "reason": "external_or_unselected_publisher",
            "manual_url": cand.get("open_access_url") or cand.get("paper_url") or ("https://doi.org/" + d),
        })

    out = {
        "cache_dir": str(cache_dir),
        "view": view,
        "publishers_mode": pub_mode,
        "requested": len(dois),
        "ok_or_cached": el_ok + sp_ok + wi_ok,
        "elsevier": {
            "requested": len(el_dois),
            "ok_or_cached": el_ok,
            "errors": el_err,
            "summary": el_client.summary(),
        },
        "springer": {
            "requested": len(sp_dois),
            "oa_jats_ok_or_cached": sp_ok,
            "non_oa_or_skipped": sp_non_oa,
            "errors": sp_err,
            "summary": sp_client.summary(),
        },
        "wiley": {
            "requested": len(wi_dois),
            "pdf_ok_or_cached": wi_ok,
            "errors_or_forbidden": wi_err,
            "summary": wi_client.summary(),
        },
        "manual_or_external_oa": manual_or_external,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _extract_snippets_from_text(text, kw_re, max_snips=8):
    snips = []
    if len(text) > 100 and kw_re:
        for s in re.split(r"(?<=[.!?])\s+", text):
            if 40 <= len(s) <= 320 and kw_re.search(s):
                if not any(bad in s for bad in ("Copyright", "Elsevier", "https://doi.org", "et al.,")):
                    snips.append(s.strip())
            if len(snips) >= max_snips:
                break
    return snips


def _cmd_digest(args):
    pub = _import_publishers()
    fallback_p = args.run_dir.resolve().parent if getattr(args, "run_dir", None) else None
    cache_dir = resolve_cache_dir(getattr(args, "cache", None), fallback_parent=fallback_p, require_configured=True)
    dois = _load_dois_args(args, prefixes=None)
    cand_map = _load_candidate_map(getattr(args, "run_dir", None))
    el_client = ElsevierClient(cache_dir, offline=True)
    sp_client = pub.SpringerClient(cache_dir, offline=True)
    wi_client = pub.WileyTDMClient(cache_dir, offline=True)

    upd_map = {}
    if not getattr(args, "skip_update_check", False):
        upd_map = check_dois_post_pub_updates(
            dois,
            cache_dir=cache_dir,
            refresh=bool(getattr(args, "refresh_updates", False)),
            offline=bool(getattr(args, "offline", False)),
        )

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
        "quantum", "variational", "qaoa", "vqe", "hhl", "tensor network", "qubo",
    ]
    all_kws = sorted({t.lower() for t in (terms + base_kws) if len(t.strip()) >= 2}, key=len, reverse=True)
    kw_re = re.compile("|".join(re.escape(k) for k in all_kws), re.I) if all_kws else None

    entries = []
    for d in dois:
        slug = sanitize_doi(d)
        cand = cand_map.get(d) or {}
        entry_obj = None

        if d.startswith("10.1016/"):
            raw = None
            view = None
            for v in ("FULL", "META_ABS"):
                p = el_client.art_dir / "{}__{}.json".format(slug, v)
                if p.is_file():
                    raw = _load_json(p)
                    view = v
                    break
            if raw:
                parsed = parse_article_payload(raw, doi=d)
                if not parsed.get("_cache_marker"):
                    orig = " ".join((parsed.get("originalText") or "").split())
                    snips = _extract_snippets_from_text(orig[: int(len(orig) * 0.78)], kw_re) if len(orig) > 400 else []
                    entry_obj = {
                        "doi": parsed.get("doi") or d,
                        "source_format": "ELSEVIER_" + view,
                        "view": view,
                        "title": parsed.get("title") or cand.get("title") or "",
                        "publicationName": parsed.get("publicationName") or cand.get("journal") or "",
                        "volume": parsed.get("volume") or cand.get("volume") or "",
                        "issue": parsed.get("issue") or cand.get("issue") or "",
                        "pageRange": parsed.get("pageRange") or cand.get("pages_or_number") or "",
                        "coverDate": parsed.get("coverDate") or "",
                        "pubType": parsed.get("pubType") or "",
                        "abstract": parsed.get("abstract") or cand.get("abstract") or "",
                        "orig_len": parsed.get("orig_len") or 0,
                        "body_snippets": snips,
                    }

        if entry_obj is None and pub.is_springer_doi(d):
            jp = sp_client.oa_jats_dir / (slug + "__JATS.json")
            if jp.is_file():
                jdata = _load_json(jp)
                if not jdata.get("_cache_marker"):
                    body_txt = " ".join((jdata.get("body_text") or "").split())
                    snips = _extract_snippets_from_text(body_txt, kw_re)
                    entry_obj = {
                        "doi": jdata.get("doi") or d,
                        "source_format": "SPRINGER_JATS",
                        "view": "JATS",
                        "title": jdata.get("title") or cand.get("title") or "",
                        "publicationName": jdata.get("publicationName") or cand.get("journal") or "",
                        "volume": jdata.get("volume") or cand.get("volume") or "",
                        "issue": jdata.get("issue") or cand.get("issue") or "",
                        "pageRange": jdata.get("pageRange") or cand.get("pages_or_number") or "",
                        "coverDate": jdata.get("pubDate") or "",
                        "pubType": "OA_JATS",
                        "abstract": jdata.get("abstract") or cand.get("abstract") or "",
                        "orig_len": jdata.get("orig_len") or len(body_txt),
                        "formulas_count": len(jdata.get("formulas") or []),
                        "ref_count": jdata.get("ref_count") or len(jdata.get("references") or []),
                        "body_snippets": snips,
                    }

        if entry_obj is None and pub.is_wiley_doi(d):
            pp = wi_client.pdf_dir / (slug + ".pdf")
            if pp.is_file():
                mp = wi_client.meta_dir / (slug + ".json")
                wmeta = _load_json(mp) if mp.is_file() else {}
                ascii_len, snips = pub.extract_pdf_text_snippets(pp, kw_re=kw_re)
                entry_obj = {
                    "doi": d,
                    "source_format": "WILEY_PDF",
                    "view": "PDF",
                    "title": cand.get("title") or wmeta.get("title") or "",
                    "publicationName": cand.get("journal") or "",
                    "volume": cand.get("volume") or "",
                    "issue": cand.get("issue") or "",
                    "pageRange": cand.get("pages_or_number") or "",
                    "coverDate": cand.get("print_date") or cand.get("published_date") or "",
                    "pubType": "PDF",
                    "abstract": cand.get("abstract") or "",
                    "pdf_path": str(pp),
                    "pdf_bytes": pp.stat().st_size,
                    "orig_len": ascii_len,
                    "body_snippets": snips,
                }

        if entry_obj is not None:
            upd = upd_map.get(d) or {}
            entry_obj["is_retracted"] = bool(cand.get("is_retracted") or upd.get("is_retracted"))
            entry_obj["update_status"] = upd.get("update_status") or cand.get("update_status") or ""
            if UPDATE_STATUS_RANK.get(cand.get("update_status") or "", 0) > UPDATE_STATUS_RANK.get(entry_obj["update_status"], 0):
                entry_obj["update_status"] = cand.get("update_status") or ""
            entry_obj["post_pub_updates"] = upd.get("notices") or cand.get("post_pub_updates") or []
            if upd.get("latest_title") and detect_title_update_signal(upd["latest_title"])[0] and not detect_title_update_signal(entry_obj["title"])[0]:
                entry_obj["title"] = upd["latest_title"]
            entries.append(entry_obj)

    retracted_count = sum(1 for e in entries if e.get("is_retracted"))
    concern_count = sum(1 for e in entries if e.get("update_status") == "expression_of_concern")
    corrected_count = sum(1 for e in entries if e.get("update_status") == "corrected")
    flagged_dois = [e["doi"] for e in entries if e.get("is_retracted") or e.get("update_status")]

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.suffix.lower() == ".json":
        _save_json(out_path, entries)
    else:
        lines = []
        for e in entries:
            lines.append("=== {} [{} Vol.{} {} {}] ({}, orig_len={}) ===".format(
                e["doi"], e["publicationName"], e["volume"], e["pageRange"], e["coverDate"],
                e.get("source_format") or e.get("view"), e["orig_len"]
            ))
            lines.append("TITLE: " + e["title"])
            if e.get("update_status") or e.get("is_retracted"):
                lines.append("POST_PUB_ALERT: status={} is_retracted={} notices={}".format(
                    e.get("update_status") or "flagged",
                    e.get("is_retracted"),
                    json.dumps(e.get("post_pub_updates") or [], ensure_ascii=False),
                ))
            lines.append("ABS: " + e["abstract"])
            if e.get("pdf_path"):
                lines.append("PDF_PATH: {} ({} bytes)".format(e["pdf_path"], e.get("pdf_bytes", 0)))
            if e.get("body_snippets"):
                lines.append("BODY_SNIPPETS:")
                for s in e["body_snippets"]:
                    lines.append("  * " + s)
            lines.append("")
        out_path.write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({
        "cache_dir": str(cache_dir),
        "digested": len(entries),
        "out": str(out_path),
        "retracted_count": retracted_count,
        "concern_count": concern_count,
        "corrected_count": corrected_count,
        "flagged_dois": flagged_dois,
    }, ensure_ascii=False))
    return 0


def _cmd_backfill_scopus(args):
    import csv
    import io

    pub = _import_publishers()
    run_dir = Path(args.run_dir).resolve()
    cache_dir = resolve_cache_dir(getattr(args, "cache", None), fallback_parent=run_dir.parent, require_configured=True)
    cand_path = run_dir / "candidate_papers.jsonl"
    if not cand_path.is_file():
        raise ValueError("Missing candidate_papers.jsonl in run_dir: " + str(run_dir))
    rows = [json.loads(line) for line in cand_path.read_text(encoding="utf-8-sig").splitlines() if line.strip()]

    use_springer = getattr(args, "springer", "auto") != "off"
    sp_client = (
        pub.SpringerClient(
            cache_dir,
            max_calls=getattr(args, "springer_max_calls", pub.DEFAULT_SPRINGER_MAX_CALLS),
            reserve=getattr(args, "springer_reserve", pub.DEFAULT_SPRINGER_RESERVE),
            allow_below_reserve=args.allow_below_reserve,
            offline=args.offline,
            refresh=args.refresh,
        )
        if use_springer else None
    )
    sp_stats = pub.backfill_candidates_springer_meta(sp_client, rows) if sp_client else {}

    el_client = ElsevierClient(
        cache_dir,
        max_calls=args.max_calls,
        reserve=args.reserve,
        allow_below_reserve=args.allow_below_reserve,
        offline=args.offline,
        refresh=args.refresh,
        scopus_view=args.scopus_view,
    )
    scopus_stats = backfill_candidates_scopus_complete(el_client, rows)
    sd_stats = backfill_candidates_meta_abs(el_client, rows)

    _atomic_write(cand_path, ("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + ("\n" if rows else "")).encode("utf-8"))

    csv_path = run_dir / "candidate_papers.csv"
    if csv_path.is_file():
        fields = ["record_id", "journal", "title", "doi", "authors", "year_status", "year_basis", "update_status", "is_retracted", "channels", "matches", "paper_url"]
        sio = io.StringIO()
        writer = csv.DictWriter(sio, fields, extrasaction="ignore")
        writer.writeheader()
        for r in rows:
            writer.writerow({k: json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v for k, v in r.items()})
        _atomic_write(csv_path, ("\ufeff" + sio.getvalue()).encode("utf-8"))

    manifest_path = run_dir / "run_manifest.json"
    if manifest_path.is_file():
        manifest = _load_json(manifest_path)
        by_jid = {}
        for r in rows:
            by_jid.setdefault(r.get("journal_id"), []).append(r)
        for js in manifest.get("journal_stats") or []:
            jid = js.get("journal_id")
            if jid in by_jid:
                js["candidates_with_abstract"] = sum(bool((r.get("abstract") or "").strip()) for r in by_jid[jid])
        manifest["elsevier_quota_backfill"] = {
            "completed_at": _now_utc_iso(),
            "cache_dir": str(cache_dir),
            "springer_stats": sp_stats,
            "scopus_stats": scopus_stats,
            "sciencedirect_stats": sd_stats,
            "elsevier_quota": el_client.summary(),
            "springer_quota": sp_client.summary() if sp_client else None,
        }
        _save_json(manifest_path, manifest)

    out = {
        "cache_dir": str(cache_dir),
        "run_dir": str(run_dir),
        "springer_stats": sp_stats,
        "scopus_stats": scopus_stats,
        "sciencedirect_stats": sd_stats,
        "elsevier_summary": el_client.summary(),
        "springer_summary": sp_client.summary() if sp_client else None,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _cmd_check_updates(args):
    import csv
    import io

    fallback_p = args.run_dir.resolve().parent if getattr(args, "run_dir", None) else None
    cache_dir = resolve_cache_dir(getattr(args, "cache", None), fallback_parent=fallback_p, require_configured=False)
    dois = _load_dois_args(args, prefixes=None)
    upd_map = check_dois_post_pub_updates(
        dois,
        cache_dir=cache_dir,
        refresh=bool(getattr(args, "refresh", False)),
        offline=bool(getattr(args, "offline", False)),
    )
    results = [upd_map[d] for d in dois if d in upd_map]
    applied = 0

    if getattr(args, "apply_to_run_dir", False) and getattr(args, "run_dir", None):
        run_dir = Path(args.run_dir).resolve()
        cand_path = run_dir / "candidate_papers.jsonl"
        if not cand_path.is_file():
            raise ValueError("Missing candidate_papers.jsonl in run_dir: " + str(run_dir))
        rows = [json.loads(line) for line in cand_path.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
        for row in rows:
            d = normalize_doi(row.get("doi") or row.get("record_id"))
            u = upd_map.get(d)
            if not u:
                continue
            merge_post_pub_record(row, {
                "title": u.get("latest_title") or "",
                "is_retracted": u.get("is_retracted", False),
                "update_status": u.get("update_status") or "",
                "post_pub_updates": u.get("notices") or [],
            })
            applied += 1
        _atomic_write(cand_path, ("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + ("\n" if rows else "")).encode("utf-8"))
        csv_path = run_dir / "candidate_papers.csv"
        if csv_path.is_file():
            fields = ["record_id", "journal", "title", "doi", "authors", "year_status", "year_basis", "update_status", "is_retracted", "channels", "matches", "paper_url"]
            sio = io.StringIO()
            writer = csv.DictWriter(sio, fields, extrasaction="ignore")
            writer.writeheader()
            for r in rows:
                writer.writerow({k: json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v for k, v in r.items()})
            _atomic_write(csv_path, ("\ufeff" + sio.getvalue()).encode("utf-8"))

    retracted_count = sum(1 for r in results if r.get("is_retracted"))
    concern_count = sum(1 for r in results if r.get("has_concern"))
    correction_count = sum(1 for r in results if r.get("has_correction"))
    flagged_dois = [r["doi"] for r in results if r.get("is_retracted") or r.get("update_status")]

    payload = {
        "cache_dir": str(cache_dir) if cache_dir else None,
        "checked": len(results),
        "retracted_count": retracted_count,
        "concern_count": concern_count,
        "correction_count": correction_count,
        "flagged_dois": flagged_dois,
        "applied_to_run_dir": applied,
        "results": results,
    }
    if getattr(args, "out", None):
        _save_json(Path(args.out), payload)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _cmd_verify_no_leak(args):
    res = verify_no_secret_leak(args.paths)
    print(json.dumps(res, ensure_ascii=False))
    return 2 if res["leak_count"] > 0 else 0


def main():
    pub = _import_publishers()
    ap = argparse.ArgumentParser(description="Black-box multi-publisher literature API helper")
    sub = ap.add_subparsers(dest="cmd", required=True)

    ce = sub.add_parser("check-env", help="Report boolean credential availability, cache configuration, and one-time upgrade notices")
    ce.add_argument("--cache", type=Path, default=None)
    ce.add_argument("--project-dir", type=Path, default=None)
    ce.add_argument("--scan-legacy", action="store_true", help="Force scanning for legacy caches and duplicate skill installs")

    cc = sub.add_parser("cache-config", help="Configure user-chosen cache directory/mode and upgrade-check preferences")
    cc.add_argument("--mode", choices=("global", "per-project"), default=None)
    cc.add_argument("--path", type=Path, default=None)
    cc.add_argument("--dismiss-legacy-check", action="store_true")
    cc.add_argument("--reset-legacy-check", action="store_true")

    mc = sub.add_parser("migrate-cache", help="Safely merge legacy per-project caches into the target shared cache directory")
    mc.add_argument("--from", dest="sources", nargs="+", required=True, type=Path)
    mc.add_argument("--to", dest="target", type=Path, default=None)
    mc.add_argument("--delete-source", action="store_true")

    qs = sub.add_parser("quota-status", help="Inspect cached Elsevier, Springer, and Wiley quota state offline")
    qs.add_argument("--cache", type=Path, default=None)

    est = sub.add_parser("estimate", help="Estimate uncached article calls across Elsevier, Springer OA, and Wiley TDM")
    est.add_argument("--cache", type=Path, default=None)
    est.add_argument("--run-dir", type=Path)
    est.add_argument("--dois")
    est.add_argument("--dois-file", type=Path)

    for cmd_name in ("fetch-meta", "fetch-full"):
        fp = sub.add_parser(cmd_name, help="Fetch article metadata/abstract or full text across publishers")
        fp.add_argument("--cache", type=Path, default=None)
        fp.add_argument("--run-dir", type=Path)
        fp.add_argument("--dois")
        fp.add_argument("--dois-file", type=Path)
        fp.add_argument("--max-calls", type=int, default=DEFAULT_MAX_CALLS)
        fp.add_argument("--reserve", type=int, default=DEFAULT_RESERVE)
        fp.add_argument("--springer-max-calls", type=int, default=pub.DEFAULT_SPRINGER_MAX_CALLS)
        fp.add_argument("--springer-reserve", type=int, default=pub.DEFAULT_SPRINGER_RESERVE)
        fp.add_argument("--allow-below-reserve", action="store_true")
        fp.add_argument("--offline", action="store_true")
        fp.add_argument("--refresh", action="store_true")
        if cmd_name == "fetch-full":
            fp.add_argument("--publishers", choices=("auto", "elsevier", "springer", "wiley"), default="auto")

    dg = sub.add_parser("digest", help="Extract offline evidence snippets from cached Elsevier JSON, Springer JATS, and Wiley PDF")
    dg.add_argument("--cache", type=Path, default=None)
    dg.add_argument("--run-dir", type=Path)
    dg.add_argument("--dois")
    dg.add_argument("--dois-file", type=Path)
    dg.add_argument("--plan", type=Path)
    dg.add_argument("--keywords")
    dg.add_argument("--offline", action="store_true")
    dg.add_argument("--skip-update-check", action="store_true")
    dg.add_argument("--refresh-updates", action="store_true")
    dg.add_argument("--out", required=True, type=Path)

    cu = sub.add_parser("check-updates", help="Bidirectional Crossref/OpenAlex verification of post-publication retractions, concerns, and errata")
    cu.add_argument("--cache", type=Path, default=None)
    cu.add_argument("--run-dir", type=Path)
    cu.add_argument("--dois")
    cu.add_argument("--dois-file", type=Path)
    cu.add_argument("--refresh", action="store_true")
    cu.add_argument("--offline", action="store_true")
    cu.add_argument("--apply-to-run-dir", action="store_true")
    cu.add_argument("--out", type=Path, default=None)

    for bs_name in ("backfill-scopus", "backfill-abstracts"):
        bs = sub.add_parser(bs_name, help="Backfill candidate abstracts via Springer Meta, Scopus COMPLETE, and ScienceDirect")
        bs.add_argument("--cache", type=Path, default=None)
        bs.add_argument("--run-dir", required=True, type=Path)
        bs.add_argument("--scopus-view", choices=("auto", "complete", "standard"), default="auto")
        bs.add_argument("--springer", choices=("auto", "on", "off"), default="auto")
        bs.add_argument("--max-calls", type=int, default=DEFAULT_MAX_CALLS)
        bs.add_argument("--reserve", type=int, default=DEFAULT_RESERVE)
        bs.add_argument("--springer-max-calls", type=int, default=pub.DEFAULT_SPRINGER_MAX_CALLS)
        bs.add_argument("--springer-reserve", type=int, default=pub.DEFAULT_SPRINGER_RESERVE)
        bs.add_argument("--allow-below-reserve", action="store_true")
        bs.add_argument("--offline", action="store_true")
        bs.add_argument("--refresh", action="store_true")

    vl = sub.add_parser("verify-no-leak", help="Verify zero credential strings appear in target paths")
    vl.add_argument("--paths", nargs="+", required=True, type=Path)

    args = ap.parse_args()
    try:
        if args.cmd == "check-env":
            return _cmd_check_env(args)
        if args.cmd == "cache-config":
            return _cmd_cache_config(args)
        if args.cmd == "migrate-cache":
            return _cmd_migrate_cache(args)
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
        if args.cmd == "check-updates":
            return _cmd_check_updates(args)
        if args.cmd in ("backfill-scopus", "backfill-abstracts"):
            return _cmd_backfill_scopus(args)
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
