"""Collect journal metadata and produce review candidates from a confirmed search plan."""
import argparse
import csv
import datetime
import hashlib
import html
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
import elsevier  # noqa: E402
import publishers  # noqa: E402


LEGACY_CR_FIELDS = "DOI,ISSN,title,author,published,published-print,published-online,container-title,volume,issue,page,article-number,abstract,URL,type"
CR_FIELDS = LEGACY_CR_FIELDS + ",update-to,updated-by,relation"
LEGACY_OA_FIELDS = "id,doi,display_name,publication_year,publication_date,authorships,abstract_inverted_index,keywords,biblio,best_oa_location,primary_location,type"
OA_FIELDS = LEGACY_OA_FIELDS + ",is_retracted"
REGISTRY = Path(__file__).resolve().parents[1] / "references" / "journals.json"
GROUPS = ("direct_terms", "material_terms", "expansion_terms")


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def load(path):
    with path.open(encoding="utf-8-sig") as stream:
        return json.load(stream)


def rows(path):
    with path.open(encoding="utf-8-sig") as stream:
        for line in stream:
            if line.strip():
                yield json.loads(line)


def atomic(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=str(path.parent), delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(payload)
        except BaseException:
            stream.close()
            tmp.unlink()
            raise
    try:
        os.replace(str(tmp), str(path))
    finally:
        if tmp.exists():
            tmp.unlink()


def save(path, data):
    atomic(path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def jsonl(path, records):
    with path.open("w", encoding="utf-8") as stream:
        for row in records:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")


def csvfile(path, fields, records):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fields, extrasaction="ignore")
        writer.writeheader()
        for row in records:
            writer.writerow({k: json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v
                             for k, v in row.items()})


def listof(value):
    return value if isinstance(value, list) else [value] if value else []


def issns(j):
    return [str(v).upper() for v in listof(j["issn"])]


def read_scope(plan, registry):
    if plan.get("confirmed") is not True:
        raise ValueError("Scope is unconfirmed. Obtain the user's approval before collecting.")
    if not isinstance(plan.get("topic"), str) or not plan["topic"].strip():
        raise ValueError("A topic is required.")
    for key in ("inclusion_rule", "exclusion_rule"):
        if not isinstance(plan.get(key), str) or not plan[key].strip():
            raise ValueError(key + " must be specified before collection.")
    years = plan.get("years")
    if not isinstance(years, list) or not years or any(type(y) is not int or not 1000 <= y <= 9999 for y in years):
        raise ValueError("years must be an explicit list of calendar years")
    for group in GROUPS:
        terms = plan.get(group, [])
        if not isinstance(terms, list) or any(not isinstance(t, str) or not t.strip() or '"' in t for t in terms):
            raise ValueError("Use a list of unquoted, nonempty terms in " + group)
    if not plan.get("direct_terms") and not (plan.get("expansion_terms") and plan.get("material_terms")):
        raise ValueError("Supply direct terms or material and expansion terms.")
    items = registry.get("journals") if isinstance(registry, dict) else registry
    lookup = {}
    for j in items + plan.get("extra_journals", []):
        jid = j["id"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", jid) or jid in lookup or not j.get("title"):
            raise ValueError("Invalid or duplicate journal: " + str(jid))
        if not issns(j) or any(not re.fullmatch(r"\d{4}-\d{3}[\dX]", s) for s in issns(j)):
            raise ValueError("Invalid ISSN for " + jid)
        lookup[jid] = j
    ids = plan.get("journals")
    if not isinstance(ids, list) or not ids or len(set(ids)) != len(ids) or any(j not in lookup for j in ids):
        raise ValueError("journals must list distinct registered journal IDs.")
    return [lookup[j] for j in ids], sorted(set(years))


def clean(value):
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", str(value or ""))).split())


def date(item, key):
    parts = next(iter((item.get(key) or {}).get("date-parts") or []), [])
    return "-".join(str(v).zfill(2) for v in parts if v is not None)


def crossref_record(item):
    authors = [" ".join(filter(None, [a.get("given"), a.get("family")])) or a.get("name", "")
               for a in item.get("author", [])]
    upd = elsevier.extract_crossref_update_info(item)
    return dict(doi=item.get("DOI", ""), title=clean(next(iter(item.get("title") or []), "")),
                authors=authors, volume=item.get("volume"), issue=item.get("issue"),
                pages_or_number=item.get("article-number") or item.get("page"), print_date=date(item, "published-print"),
                online_date=date(item, "published-online"), published_date=date(item, "published"),
                abstract=clean(item.get("abstract")), abstract_source="Crossref", paper_url=item.get("URL"),
                document_type=item.get("type"), is_retracted=upd["is_retracted"],
                update_status=upd["update_status"], post_pub_updates=upd["post_pub_updates"])


def openalex_record(item):
    inv = item.get("abstract_inverted_index") or {}
    abstract = " ".join(w for _, w in sorted((i, w) for w, positions in inv.items() for i in positions))
    b = item.get("biblio") or {}
    loc = item.get("best_oa_location") or {}
    primary = item.get("primary_location") or {}
    is_oa = bool(loc.get("is_oa") or loc.get("pdf_url") or loc.get("landing_page_url"))
    title = clean(item.get("display_name"))
    doc_type = item.get("type")
    sig_status, sig_retracted = elsevier.detect_title_update_signal(title, doc_type=doc_type or "")
    is_ret = bool(item.get("is_retracted") or sig_retracted)
    upd_st = "retracted" if is_ret else sig_status
    return dict(doi=item.get("doi"), openalex_id=item.get("id"), title=title,
                authors=[a.get("author", {}).get("display_name", "") for a in item.get("authorships", [])],
                volume=b.get("volume"), issue=b.get("issue"),
                pages_or_number="–".join(dict.fromkeys(str(p) for p in (b.get("first_page"), b.get("last_page")) if p)),
                openalex_year=item.get("publication_year"), openalex_date=item.get("publication_date"),
                abstract=clean(abstract), abstract_source="OpenAlex", open_access_url=loc.get("pdf_url") or loc.get("landing_page_url"),
                paper_url=primary.get("landing_page_url"), keywords=[k["display_name"] for k in item.get("keywords", []) if k.get("display_name")],
                document_type=doc_type, is_oa=is_oa, is_retracted=is_ret, update_status=upd_st, post_pub_updates=[])


def springer_record(item):
    title = clean(item.get("title"))
    doc_type = item.get("document_type") or ""
    sig_status, sig_retracted = elsevier.detect_title_update_signal(title, doc_type=doc_type)
    return dict(
        doi=item.get("doi") or "",
        title=title,
        authors=item.get("authors") or [],
        keywords=item.get("keywords") or [],
        volume=item.get("volume") or "",
        issue=item.get("issue") or "",
        pages_or_number=item.get("pages_or_number") or "",
        print_date=item.get("print_date") or "",
        print_date_source=item.get("print_date_source") or "",
        online_date=item.get("online_date") or "",
        published_date=item.get("published_date") or "",
        abstract=clean(item.get("abstract")),
        abstract_source=item.get("abstract_source") or "",
        paper_url="",
        document_type=doc_type,
        is_oa=item.get("is_oa"),
        is_retracted=sig_retracted,
        update_status="retracted" if sig_retracted else sig_status,
        post_pub_updates=[],
    )


def scopus_record(item):
    parsed = elsevier.parse_scopus_entry(item)
    if not parsed:
        return {}
    abstract = clean(parsed.get("abstract"))
    title = clean(parsed.get("title"))
    doc_type = parsed.get("document_type") or ""
    sig_status, sig_retracted = elsevier.detect_title_update_signal(title, doc_type=doc_type)
    return dict(
        doi=parsed.get("doi") or "",
        title=title,
        authors=parsed.get("authors") or [],
        keywords=parsed.get("keywords") or [],
        volume=parsed.get("volume") or "",
        issue=parsed.get("issue") or "",
        pages_or_number=parsed.get("pages_or_number") or "",
        print_date=parsed.get("print_date") or "",
        print_date_source=parsed.get("print_date_source") or "",
        online_date="",
        published_date=parsed.get("published_date") or "",
        abstract=abstract,
        abstract_source=parsed.get("abstract_source") or "",
        paper_url="",
        document_type=doc_type,
        scopus_id=parsed.get("scopus_id") or "",
        is_retracted=sig_retracted,
        update_status="retracted" if sig_retracted else sig_status,
        post_pub_updates=[],
    )


def normdoi(value):
    return re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", (value or "").strip(), flags=re.I).lower()


def add(pool, journal, item, channel, indexed=""):
    if channel.startswith("Crossref"):
        row = crossref_record(item)
    elif channel.startswith("Scopus"):
        row = scopus_record(item)
    elif channel.startswith("Springer"):
        row = springer_record(item)
    else:
        row = openalex_record(item)
    doi = normdoi(row["doi"])
    key = doi or row.get("openalex_id") or row.get("scopus_id")
    if not key:
        return
    dest = pool.setdefault(key, dict(record_id=key, doi=doi, journal_id=journal["id"], journal=journal["title"],
                                     channels=[], indexed_queries=[], scopus_queries=[], springer_queries=[], keywords=[], matches=[],
                                     is_retracted=False, update_status="", post_pub_updates=[]))
    if dest["journal_id"] != journal["id"]:
        raise ValueError("Conflicting journal identity for " + key)
    if doi:
        dest["paper_url"] = "https://doi.org/" + doi
    if channel not in dest["channels"]:
        dest["channels"].append(channel)
    if indexed:
        if channel.startswith("Scopus"):
            target_q = dest["scopus_queries"]
        elif channel.startswith("Springer"):
            target_q = dest["springer_queries"]
        else:
            target_q = dest["indexed_queries"]
        if indexed not in target_q:
            target_q.append(indexed)
    if row.get("abstract") and not dest.get("abstract"):
        dest["abstract_source"] = row["abstract_source"]
    if row.get("print_date") and not dest.get("print_date") and row.get("print_date_source"):
        dest["print_date_source"] = row["print_date_source"]
    if row.get("is_oa") is not None and dest.get("is_oa") is None:
        dest["is_oa"] = row["is_oa"]
    if len(row.get("authors") or []) > len(dest.get("authors") or []):
        dest["authors"] = row["authors"]
    for kw in row.get("keywords") or []:
        if kw not in dest["keywords"]:
            dest["keywords"].append(kw)
    elsevier.merge_post_pub_record(dest, row)
    for k, v in row.items():
        if k not in ("doi", "abstract_source", "print_date_source", "scopus_id", "authors", "keywords", "is_oa",
                     "is_retracted", "update_status", "post_pub_updates") and v and not dest.get(k):
            dest[k] = v


def term_regex(term):
    words = re.findall(r"\w+", unicodedata.normalize("NFKC", term), re.UNICODE)
    if not words:
        raise ValueError("A term needs at least one letter or number: " + term)
    left = r"(?<![a-z0-9])" if words[0][0].isascii() else ""
    right = r"(?![a-z0-9])" if words[-1][-1].isascii() else ""
    return re.compile(left + r"[\W_]+".join(re.escape(w) for w in words) + right, re.I)


def screen(row, patterns, years):
    fields = [(f, unicodedata.normalize("NFKC", row.get(f) or "")) for f in ("title", "abstract")]
    fields.extend(("openalex_keyword", v) for v in row.get("keywords", []))
    hits = {g: [] for g in GROUPS}
    for group in GROUPS:
        for term, pattern in patterns[group]:
            for field, value in fields:
                match = pattern.search(value)
                if match:
                    hits[group].append(dict(term=term, field=field, snippet=value[max(0, match.start()-80):match.end()+80]))
                    break
    row["matches"] = [hit for group in GROUPS for hit in hits[group]]
    row["matches"].extend(dict(field="openalex_index_query", term=q, snippet="") for q in row["indexed_queries"])
    row["matches"].extend(dict(field="scopus_index_query", term=q, snippet="") for q in row.get("scopus_queries", []))
    row["matches"].extend(dict(field="springer_index_query", term=q, snippet="") for q in row.get("springer_queries", []))
    print_year = str(row.get("print_date", ""))[:4]
    in_years = {str(y) for y in years}
    if print_year:
        if row.get("print_date_source") == "elsevier-cover-date":
            basis = "elsevier-cover-date"
        else:
            basis = "published-print" if print_year in in_years else "other-print-year"
    elif row.get("published_date") or row.get("online_date"):
        basis = "publication-date-provisional"
    else:
        basis = "openalex-year-provisional"
    row["year_basis"] = basis
    y = print_year or str(row.get("published_date") or row.get("online_date") or row.get("openalex_year") or "")[:4]
    row["year_status"] = "in-range" if y in in_years else "out-of-range" if print_year else "check-year"
    return bool(hits["direct_terms"] or row["indexed_queries"] or row.get("scopus_queries") or row.get("springer_queries") or (hits["material_terms"] and hits["expansion_terms"]))


def category(source, jid, years, query):
    return dict(source=source, journal_id=jid, years=years, status="missing", count=0, expected=None,
                error="", retrieved_at="", query=query, pages=[])


def fetch(url, oa):
    headers = {"User-Agent": "composites-literature-search/1.0", "Accept": "application/json"}
    oa_key = os.environ.get("OPENALEX_API_KEY") or elsevier.get_openalex_key()
    if oa and oa_key:
        headers["Authorization"] = "Bearer " + oa_key
    for attempt in range(3):
        try:
            with urlopen(Request(url, headers=headers), timeout=35) as reply:
                return reply.read()
        except (HTTPError, URLError, TimeoutError) as exc:
            if attempt == 2 or (isinstance(exc, HTTPError) and exc.code not in (429, 500, 502, 503, 504)):
                raise
            delay = exc.headers.get("Retry-After", "") if isinstance(exc, HTTPError) else ""
            time.sleep(min(float(delay), 20) if delay.isdigit() else 2 ** attempt)


def unpack(body, oa):
    if oa:
        return body["results"], body["meta"]["count"], body["meta"].get("next_cursor")
    msg = body["message"]
    return msg["items"], msg["total-results"], msg.get("next-cursor")


def _stage1_ttl_days(stat):
    """Return cache TTL in days by publication year (None = permanent once complete)."""
    if (
        stat.get("source") in ("Crossref pub-date", "Crossref print-pub-date", "OpenAlex bibliography")
        and isinstance(stat.get("years"), list)
        and len(stat["years"]) == 1
    ):
        current_year = datetime.datetime.now(elsevier.CN_TZ).year
        y = int(stat["years"][0])
        if y <= current_year - 2:
            return None
        if y == current_year - 1:
            return 30
        return 7
    return 7


def query_pages(cache, endpoint, params, stat, offline, max_pages, consumer, refresh):
    oa = stat["source"].startswith("OpenAlex")
    base = endpoint + "?" + urlencode(params)
    h = hashlib.sha256(base.encode()).hexdigest()
    directory = cache / h
    manifest = directory / "manifest.json"
    ttl_days = _stage1_ttl_days(stat)

    def _manifest_usable(mpath):
        if not mpath.is_file():
            return None, False
        prev = load(mpath)
        if offline:
            return prev, True
        if refresh:
            return prev, False
        age_val = None
        if prev and prev.get("retrieved_at"):
            try:
                stamp = datetime.datetime.fromisoformat(str(prev["retrieved_at"]).replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=datetime.timezone.utc)
                age_val = datetime.datetime.now(datetime.timezone.utc) - stamp
            except ValueError:
                age_val = None
        valid = bool(
            prev
            and prev.get("status") == "complete"
            and (ttl_days is None or (age_val is not None and age_val < datetime.timedelta(days=ttl_days)))
        )
        return prev, valid

    previous, is_valid_cache = _manifest_usable(manifest)
    if (previous is None or not is_valid_cache) and not refresh and stat.get("source") in (
        "Crossref pub-date",
        "Crossref print-pub-date",
        "OpenAlex bibliography",
    ):
        legacy_params = dict(params)
        legacy_params["select"] = LEGACY_OA_FIELDS if oa else LEGACY_CR_FIELDS
        legacy_base = endpoint + "?" + urlencode(legacy_params)
        legacy_dir = cache / hashlib.sha256(legacy_base.encode()).hexdigest()
        leg_prev, leg_valid = _manifest_usable(legacy_dir / "manifest.json")
        if leg_prev and leg_valid:
            directory = legacy_dir
            manifest = legacy_dir / "manifest.json"
            previous = leg_prev
            is_valid_cache = True
            base = legacy_base

    stat["query"] = base
    if previous and (offline or (not refresh and is_valid_cache)):
        stat.update(previous)
        for page in previous["pages"]:
            raw = (directory / (page + ".json")).read_bytes()
            if hashlib.sha256(raw).hexdigest() != page:
                raise ValueError("Damaged raw cache page: " + page)
            for item in unpack(json.loads(raw), oa)[0]:
                consumer(item)
        return
    if offline:
        stat["error"] = "No matching query snapshot"
        return
    cursor = "*"
    seen = set()
    stat["retrieved_at"] = now()
    page_param = dict(params)
    # OpenAlex numbered pages can be used without a key for shallow result sets.
    oa_key = os.environ.get("OPENALEX_API_KEY") or elsevier.get_openalex_key()
    numbered = oa and not oa_key
    try:
        while True:
            if numbered:
                page_param["page"] = len(stat["pages"]) + 1
            else:
                page_param["cursor"] = cursor
            raw = fetch(endpoint + "?" + urlencode(page_param), oa)
            items, expected, cursor = unpack(json.loads(raw), oa)
            stat["expected"] = expected
            sha = hashlib.sha256(raw).hexdigest()
            atomic(directory / (sha + ".json"), raw)
            stat["pages"].append(sha)
            before = len(seen)
            for item in items:
                key = item.get("id" if oa else "DOI")
                if key and key not in seen:
                    consumer(item)
                    seen.add(key)
            stat["count"] = len(seen)
            if len(seen) == expected:
                stat["status"] = "complete"
                break
            if not items or before == len(seen) or (not numbered and not cursor):
                stat.update(status="partial", error="Pagination ended before the unique count matched the reported total.")
                break
            if max_pages and len(stat["pages"]) >= max_pages:
                stat.update(status="capped", error="User-specified page limit reached.")
                break
            time.sleep(0.15)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        stat.update(status="partial" if stat["pages"] else "error", error=elsevier.sanitize_text(str(exc)))
    # Never replace a more complete cached snapshot with a failed refresh.
    if not previous or stat["status"] == "complete" or (previous["status"] != "complete" and stat["count"] >= previous["count"]):
        save(manifest, stat)


def chunks(items, size):
    return [items[i:i+size] for i in range(0, len(items), size)]


def quoted(terms):
    return " OR ".join('"' + s + '"' for s in terms)


def indexed_queries(plan):
    for direct in chunks(plan.get("direct_terms", []), 8):
        yield quoted(direct)
    for materials in chunks(plan.get("material_terms", []), 5):
        for expansion in chunks(plan.get("expansion_terms", []), 5):
            yield "(" + quoted(materials) + ") AND (" + quoted(expansion) + ")"


def oa_journal(item, lookup):
    source = (item.get("primary_location") or {}).get("source") or {}
    for issn in listof(source.get("issn")) + listof(source.get("issn_l")):
        if issn.upper() in lookup:
            return lookup[issn.upper()]
    return None


def collect(args, pool, journals, years, plan, elsevier_client=None, springer_client=None):
    statuses = []
    oa_endpoint = "https://api.openalex.org/works"

    def run(source, scope, period, endpoint, params, consumer):
        stat = category(source, scope, period, "")
        query_pages(args.cache, endpoint, params, stat, args.offline, args.max_pages, consumer, args.refresh)
        statuses.append(stat)
        print("{} {} {}: {} ({}/{})".format(source, scope, period, stat["status"], stat["count"],
                                           stat["expected"]), file=sys.stderr, flush=True)

    for j in journals:
        for y in years:
            # A journal endpoint accepts either ISSN of the registered journal.
            issn = issns(j)[0]
            for mode in ("pub-date", "print-pub-date"):
                filters = "type:journal-article,from-{m}:{y}-01-01,until-{m}:{y}-12-31".format(m=mode, y=y)
                src = "Crossref " + mode
                run(src, j["id"], [y], "https://api.crossref.org/journals/" + issn + "/works",
                    dict(filter=filters, select=CR_FIELDS, rows=500), lambda item: add(pool, j, item, src))
            filters = "primary_location.source.issn:" + "|".join(issns(j)) + ",publication_year:" + str(y)
            run("OpenAlex bibliography", j["id"], [y], oa_endpoint, dict(filter=filters, select=OA_FIELDS, per_page=100),
                lambda item: add(pool, j, item, "OpenAlex bibliography"))

    # An online date one year outside scope can correspond to a formal issue year in scope.
    adjacent = sorted({y+d for y in years for d in (-1, 0, 1)})
    for batch in chunks(journals, 12):
        by_issn = {s: j for j in batch for s in issns(j)}
        scope = "|".join(j["id"] for j in batch)
        for term_query in indexed_queries(plan):
            def consume(item):
                j = oa_journal(item, by_issn)
                if j is None:
                    raise ValueError("Indexed hit lacks a matching venue ISSN: " + str(item.get("id")))
                add(pool, j, item, "OpenAlex indexed search", term_query)
            filters = "primary_location.source.issn:" + "|".join(by_issn) + ",publication_year:" + "|".join(map(str, adjacent))
            run("OpenAlex indexed search", scope, adjacent, oa_endpoint,
                dict(filter=filters, search=term_query, select=OA_FIELDS, per_page=100), consume)

    if springer_client is not None:
        springer_statuses = publishers.springer_meta_search_plan(
            springer_client,
            journals,
            years,
            plan,
            pool,
            lambda j, entry, q: add(pool, j, entry, "Springer Meta search", q),
            max_results=args.springer_max_results,
        )
        statuses.extend(springer_statuses)

    if elsevier_client is not None:
        scopus_statuses = elsevier.scopus_search_plan(
            elsevier_client,
            journals,
            years,
            plan,
            lambda j, entry, q: add(pool, j, entry, "Scopus search", q),
            max_results=args.scopus_max_results,
        )
        statuses.extend(scopus_statuses)
    return statuses


def pilot_import(root, pool, journals, years, plan):
    statuses = []
    prior = load(root / "search_config.json")
    year = prior["target_year"]
    lookup = {s: j for j in journals for s in issns(j)}
    registered = {j["id"]: set(issns(j)) for j in prior["journals"]}
    oa_manifest = {r["name"]: r for r in load(root / "openalex_manifest.json")}

    def status(source, jid, period, info, path, acquired=""):
        stat = category(source, jid, period, str(path))
        if info and path.is_file():
            stat.update(status=info["status"], count=info.get("retrieved", 0), expected=info.get("expected"),
                        retrieved_at=acquired, error=info.get("error") or "")
            if info.get("pages"):
                stat["query"] = info["pages"][0].get("url") or str(path)
            if stat["status"] == "complete" and stat["count"] != stat["expected"]:
                stat.update(status="partial", error="Snapshot count differs from source total.")
        else:
            stat["error"] = "No matching verified pilot snapshot"
        statuses.append(stat)
        return stat

    for j in journals:
        jid = j["id"]
        same = bool(set(issns(j)) & registered.get(jid, set()))
        for y in years:
            folder = root / "snapshots" / str(y) / jid
            bib = folder / "bibliography.jsonl"
            manifest = folder / "source_manifest.json"
            m = load(manifest) if same and manifest.is_file() else {}
            for mode in ("pub-date", "print-pub-date"):
                info = next((q for q in m.get("queries", []) if q["date_filter"] == mode), None)
                status("Crossref " + mode, jid, [y], info, bib, m.get("retrieved_at_utc", ""))
            if m and bib.is_file():
                if m.get("snapshot_sha256") and hashlib.sha256(bib.read_bytes()).hexdigest() != m["snapshot_sha256"]:
                    raise ValueError("Pilot bibliography checksum failed: " + str(bib))
                for item in rows(bib):
                    add(pool, j, item, "Crossref bibliography")
            oa = root / "openalex" / jid / "records.jsonl"
            info = oa_manifest.get(jid) if y == year and same else None
            stat = status("OpenAlex bibliography", jid, [y], info, oa)
            if info and oa.is_file():
                n = 0
                for item in rows(oa):
                    add(pool, j, item, "OpenAlex bibliography")
                    n += 1
                if n != stat["count"]:
                    stat.update(status="partial", count=n, error="Snapshot length differs from its manifest.")
    # Reuse prior index hits only when every stored OR branch is in the confirmed direct vocabulary.
    # Read source metadata and actual queries; never read decisions, candidate lists, or reports.
    normalize = lambda t: " ".join(re.findall(r"\w+", t.casefold()))
    direct = {normalize(t) for t in plan.get("direct_terms", [])}
    adjacent = {y+d for y in years for d in (-1, 0, 1)}
    for name, info in oa_manifest.items():
        if name in registered or not info.get("pages"):
            continue
        params = parse_qs(urlparse(info["pages"][0].get("url", "")).query)
        q = next(iter(params.get("search", [])), "")
        terms = [normalize(t.strip(' "')) for t in q.split(" OR ")]
        if not q or not set(terms).issubset(direct) or not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            continue
        path = root / "openalex" / name / "records.jsonl"
        if not path.is_file():
            continue
        source_filter = next(iter(params.get("filter", [])), "")
        subset = re.search(r"(?:^|,)publication_year:([\d|]+)", source_filter)
        source_years = {int(i) for i in subset[1].split("|")} if subset else set()
        relevant_years = sorted(adjacent & source_years)
        if not relevant_years:
            continue
        status("OpenAlex pilot indexed search", "|".join(j["id"] for j in journals), relevant_years, info, path)
        for item in rows(path):
            j = oa_journal(item, lookup)
            if j and item.get("publication_year") in relevant_years:
                add(pool, j, item, "OpenAlex indexed search", q)
    # Historical OR queries can enrich candidates, but do not certify a new plan's full index search.
    for q in indexed_queries(plan):
        st = category("OpenAlex indexed search", "|".join(j["id"] for j in journals), sorted(adjacent), q)
        st["error"] = "Offline replay: the complete index query for this plan has not been run."
        statuses.append(st)
    return statuses


def inside(path, parent):
    return path == parent or parent in path.parents


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--plan", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--registry", default=REGISTRY, type=Path)
    ap.add_argument("--cache", type=Path, default=None, help="Shared cache directory for exact journal/year and index queries (default: user-configured cache directory)")
    ap.add_argument("--offline", action="store_true", help="Read cached metadata without network requests")
    ap.add_argument("--pilot-dir", type=Path, help="Read-only replay of a legacy pilot's raw snapshots; use with --offline")
    ap.add_argument("--refresh", action="store_true", help="Fetch fresh metadata even for previously complete queries")
    ap.add_argument("--max-pages", type=int, default=0, help="Optional page cap per request, recorded as incomplete")
    ap.add_argument("--elsevier", choices=("auto", "on", "off"), default="auto",
                    help="Enable Scopus Search and ScienceDirect META_ABS candidate enrichment")
    ap.add_argument("--elsevier-max-calls", type=int, default=elsevier.DEFAULT_MAX_CALLS,
                    help="Max live Elsevier API calls in this run before pausing")
    ap.add_argument("--elsevier-reserve", type=int, default=elsevier.DEFAULT_RESERVE,
                    help="Weekly X-RateLimit-Remaining reserve floor before pausing")
    ap.add_argument("--springer", choices=("auto", "on", "off"), default="auto",
                    help="Enable Springer Meta v2 search and candidate abstract enrichment for Springer/Nature venues")
    ap.add_argument("--springer-max-calls", type=int, default=publishers.DEFAULT_SPRINGER_MAX_CALLS,
                    help="Max live Springer API calls in this run before pausing")
    ap.add_argument("--springer-reserve", type=int, default=publishers.DEFAULT_SPRINGER_RESERVE,
                    help="Daily Springer remaining quota reserve floor before pausing")
    ap.add_argument("--springer-max-results", type=int, default=publishers.DEFAULT_SPRINGER_MAX_RESULTS,
                    help="Max entries fetched per Springer Meta boolean query")
    ap.add_argument("--allow-below-reserve", action="store_true",
                    help="Explicitly allow continuing below weekly/daily reserve floor after user confirmation")
    ap.add_argument("--scopus-max-results", type=int, default=elsevier.DEFAULT_SCOPUS_MAX_RESULTS,
                    help="Max entries fetched per Scopus boolean query")
    ap.add_argument("--scopus-view", choices=("auto", "complete", "standard"), default="auto",
                    help="Scopus Search view mode; auto tries COMPLETE for third-party abstracts and falls back to STANDARD")
    args = ap.parse_args()
    args.out = args.out.resolve()
    args.cache = elsevier.resolve_cache_dir(args.cache, fallback_parent=args.out.parent, require_configured=True)
    if (args.max_pages < 0 or args.elsevier_max_calls < 0 or args.elsevier_reserve < 0
            or args.springer_max_calls < 0 or args.springer_reserve < 0 or args.springer_max_results < 0
            or args.scopus_max_results < 0 or (args.pilot_dir and not args.offline) or (args.refresh and args.offline)):
        ap.error("Use nonnegative limits; pilot replay requires --offline; --refresh requires online mode.")
    skill = Path(__file__).resolve().parents[1]
    if any(inside(path, skill) for path in (args.out, args.cache)):
        ap.error("Place run output and caches outside the skill directory.")
    if args.pilot_dir and (inside(args.out, args.pilot_dir.resolve()) or inside(args.cache, args.pilot_dir.resolve())):
        ap.error("Place output and cache outside the read-only pilot snapshot.")
    use_elsevier = False
    if not args.pilot_dir and args.elsevier != "off":
        if args.elsevier == "on":
            if not args.offline and not elsevier.has_credential("ELSEVIER_API_KEY"):
                ap.error("--elsevier on requires ELSEVIER_API_KEY in environment or ~/.env.")
            use_elsevier = True
        else:
            use_elsevier = (args.offline and (args.cache / "elsevier").is_dir()) or (
                not args.offline and elsevier.has_credential("ELSEVIER_API_KEY")
            )
    el_client = (
        elsevier.ElsevierClient(
            args.cache,
            max_calls=args.elsevier_max_calls,
            reserve=args.elsevier_reserve,
            allow_below_reserve=args.allow_below_reserve,
            offline=args.offline,
            refresh=args.refresh,
            scopus_view=args.scopus_view,
        )
        if use_elsevier else None
    )
    use_springer = False
    if not args.pilot_dir and args.springer != "off":
        if args.springer == "on":
            if not args.offline and not elsevier.has_credential("SPRINGER_META_API_KEY"):
                ap.error("--springer on requires SPRINGER_META_API_KEY in environment or ~/.env.")
            use_springer = True
        else:
            use_springer = (args.offline and (args.cache / "springer").is_dir()) or (
                not args.offline and elsevier.has_credential("SPRINGER_META_API_KEY")
            )
    sp_client = (
        publishers.SpringerClient(
            args.cache,
            max_calls=args.springer_max_calls,
            reserve=args.springer_reserve,
            allow_below_reserve=args.allow_below_reserve,
            offline=args.offline,
            refresh=args.refresh,
        )
        if use_springer else None
    )
    plan = load(args.plan)
    journals, years = read_scope(plan, load(args.registry))
    patterns = {g: [(t, term_regex(t)) for t in plan.get(g, [])] for g in GROUPS}
    args.out.mkdir(exist_ok=True, parents=True)
    # Allow resumption from cache into a distinct run. Never overwrite an existing review.
    outputs = ("run_manifest.json", "candidate_papers.jsonl", "bibliography.jsonl", "query_summary.csv", "candidate_papers.csv")
    if any((args.out / f).exists() for f in outputs):
        ap.error("Choose a new run directory; this directory already contains search outputs.")
    frozen = args.out / "search_plan.json"
    if frozen.exists() and load(frozen) != plan:
        ap.error("The run already contains a different frozen search plan.")
    # Exclusive marker prevents two concurrent collectors from modifying the same run.
    lock = args.out / ".collecting"
    try:
        with lock.open("x") as stream:
            stream.write(str(os.getpid()))
    except FileExistsError:
        ap.error("Collection is already active or was interrupted. Choose a new run directory.")
    try:
        save(frozen, plan)
        pool = {}
        started = now()
        statuses = (pilot_import(args.pilot_dir, pool, journals, years, plan) if args.pilot_dir
                    else collect(args, pool, journals, years, plan, elsevier_client=el_client, springer_client=sp_client))
        candidates = []
        for row in pool.values():
            if screen(row, patterns, years):
                candidates.append(row)
        if candidates and (sp_client is not None or el_client is not None):
            if sp_client is not None:
                publishers.backfill_candidates_springer_meta(sp_client, candidates)
            if el_client is not None:
                elsevier.backfill_candidates_scopus_complete(el_client, candidates)
                elsevier.backfill_candidates_meta_abs(el_client, candidates)
            candidates = [row for row in pool.values() if screen(row, patterns, years)]
        for row in pool.values():
            for field in ("volume", "issue", "pages_or_number", "print_date", "published_date", "online_date",
                          "openalex_year", "abstract", "abstract_source", "paper_url", "open_access_url", "title", "update_status"):
                row.setdefault(field, "")
            row.setdefault("authors", [])
            row.setdefault("post_pub_updates", [])
            row.setdefault("is_retracted", False)
        candidates.sort(key=lambda r: (r["journal_id"], r["title"], r["record_id"]))
        jsonl(args.out / "bibliography.jsonl", pool.values())
        jsonl(args.out / "candidate_papers.jsonl", candidates)
        csvfile(args.out / "candidate_papers.csv", ["record_id", "journal", "title", "doi", "authors", "year_status", "year_basis",
                                                    "update_status", "is_retracted", "channels", "matches", "paper_url"], candidates)
        csvfile(args.out / "query_summary.csv", ["source", "journal_id", "years", "status", "count", "expected", "query", "retrieved_at", "error"], statuses)
        stats = []
        for j in journals:
            members = [r for r in pool.values() if r["journal_id"] == j["id"]]
            stats.append(dict(journal_id=j["id"], journal=j["title"], issn=issns(j), records=len(members),
                              candidates=sum(r["journal_id"] == j["id"] for r in candidates),
                              with_abstract=sum(bool(r["abstract"]) for r in members),
                              candidates_with_abstract=sum(bool(r["abstract"]) for r in candidates if r["journal_id"] == j["id"])))
        gaps = sum(st["status"] != "complete" for st in statuses)
        retracted_cands = sum(1 for r in candidates if r.get("is_retracted"))
        updated_cands = sum(1 for r in candidates if r.get("update_status") and not r.get("is_retracted"))
        warnings = ["{} source queries require follow-up.".format(gaps)] if gaps else []
        if retracted_cands or updated_cands:
            warnings.append(
                "候选中发现 {} 篇撤稿条目与 {} 篇勘误/关注条目，导出前建议复核其出版后状态。".format(
                    retracted_cands, updated_cands
                )
            )
        manifest_obj = dict(
            topic=plan["topic"], years=years, journals=plan["journals"],
            started_at=started, finished_at=now(),
            mode="pilot-replay" if args.pilot_dir else "offline-cache" if args.offline else "online",
            snapshot_root=str(args.pilot_dir.resolve() if args.pilot_dir else args.cache),
            records=len(pool), candidates=len(candidates),
            retracted_candidates=retracted_cands, updated_candidates=updated_cands,
            journal_stats=stats, query_statuses=statuses,
            warnings=warnings,
        )
        if el_client is not None:
            manifest_obj["elsevier_quota"] = el_client.summary()
        if sp_client is not None:
            manifest_obj["springer_quota"] = sp_client.summary()
        save(args.out / "run_manifest.json", manifest_obj)
        print("{} records; {} candidates; {} coverage gaps".format(len(pool), len(candidates), gaps))
    except elsevier.QuotaPause as pause:
        if not (args.out / "run_manifest.json").exists() and frozen.exists():
            frozen.unlink()
        print("QUOTA_PAUSED: " + json.dumps(pause.payload, ensure_ascii=False), flush=True)
        sys.exit(3)
    finally:
        if lock.exists():
            lock.unlink()


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError) as exc:
        sys.exit("Search failed: " + elsevier.sanitize_text(str(exc)))
