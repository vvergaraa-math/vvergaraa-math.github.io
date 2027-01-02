#!/usr/bin/env python3
"""Build a static GitHub Pages site from public Zenodo and arXiv metadata.

The repository's index.html remains the editable template. The build publishes
an archive of public preprints and selectively mirrors eligible Zenodo PDFs.
No credentials are required; the source HTML and workflow remain unchanged.
"""
import argparse
import datetime as dt
import html
import hashlib
import time
import tempfile
import shutil
from concurrent.futures import ThreadPoolExecutor
import json
import re
import unicodedata
import urllib.parse
import urllib.request
import urllib.error
import xml.etree.ElementTree as ET
from pathlib import Path

ORCID = "0000-0002-4931-2625"
SITE = "https://vvergaraa-math.github.io/"
LIMIT = 12  # homepage only
ZENODO_PAGE = 25
ARXIV_PAGE = 100
PDF_LIMIT = 5_000_000  # Google Scholar's per-file size guideline
SITE_LIMIT = 800_000_000  # leave headroom below GitHub Pages' 1 GB limit
# Deliberately conservative: only these unambiguous, explicit permissions.
LICENSES = {
    "cc-by-4.0": ("CC BY 4.0", "https://creativecommons.org/licenses/by/4.0/"),
    "cc0-1.0": ("CC0 1.0", "https://creativecommons.org/publicdomain/zero/1.0/"),
}
AGENT = f"VicenteVergaraAcademicSite/2.0 (+{SITE})"
ATOM = {"a": "http://www.w3.org/2005/Atom", "x": "http://arxiv.org/schemas/atom"}
ARXIV_ID = re.compile(r"(?:\d{4}\.\d{4,5}|[a-z][a-z.-]*/\d{7})(?:v\d+)?", re.I)
DOI = re.compile(r"10\.\d{4,9}/\S+", re.I)
NAMES = {"vicente vergara", "vergara vicente", "vicente vergara aguilar",
         "vergara aguilar vicente", "vicente vergara a", "vergara a vicente"}
# Known titles used only by the local offline preview, never by the live archive.
SEED = [
    {"source": "manual", "title": "Global Stability and Geometric Obstructions in Weighted Fourier Extension Inequalities",
     "authors": ["Vicente Vergara"], "date": "2026-12-31", "ids": [], "links": {}},
    {"source": "manual", "title": "Critical Fourier Moments of Ahlfors Regular Measures and Sharp Lorentz Bounds for Riesz Potentials",
     "authors": ["Vicente Vergara"], "date": "2026-12-31", "ids": [], "links": {}},
]


def get(url, accept, timeout=35, max_bytes=8_000_000):
    request = urllib.request.Request(url, headers={"User-Agent": AGENT, "Accept": accept})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("response exceeds size limit")
    return data


def query_url(base, **params):
    return base + "?" + urllib.parse.urlencode(params)


def clean(s):
    return " ".join(str(s or "").split())


def normal(s):
    s = unicodedata.normalize("NFKD", clean(s)).casefold()
    return " ".join(re.findall(r"[^\W_]+", "".join(c for c in s if not unicodedata.combining(c)), re.UNICODE))


def doi_key(s):
    value = clean(s).lower()
    value = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value)
    return "doi:" + value if DOI.fullmatch(value) else ""


def arxiv_key(s):
    value = clean(s)
    value = re.sub(r"^(?:https?://(?:export\.)?arxiv\.org/(?:abs|pdf)/|https?://doi\.org/10\.48550/arXiv\.|10\.48550/arXiv\.|arXiv:\s*)", "", value, flags=re.I)
    value = re.sub(r"\.pdf$", "", value, flags=re.I)
    if not ARXIV_ID.fullmatch(value):
        return ""
    return "arxiv:" + re.sub(r"v\d+$", "", value, flags=re.I).lower()


def date_value(s):
    try:
        return dt.date.fromisoformat(str(s)[:10]).isoformat()
    except (ValueError, TypeError):
        return ""


def zenodo_creators(metadata):
    authors, orcids = [], set()
    for creator in metadata.get("creators", []):
        person = creator.get("person_or_org", {})
        name = clean(person.get("name") or creator.get("name") or
                     " ".join(filter(None, [person.get("given_name"), person.get("family_name")])))
        if name:
            # Zenodo commonly stores family name first, separated by a comma.
            if ", " in name:
                family, given = name.split(", ", 1)
                name = f"{given} {family}"
            authors.append(name)
        identifier = clean(creator.get("orcid"))
        if identifier:
            orcids.add(identifier.rsplit("/", 1)[-1])
        for item in person.get("identifiers", []):
            if item.get("scheme", "").lower() == "orcid":
                orcids.add(str(item.get("identifier", "")).rsplit("/", 1)[-1])
    return authors, orcids


def concept_id(item):
    """Use the version-independent Zenodo concept ID, not a version's record ID."""
    number = clean(item.get("conceptrecid") or item.get("parent", {}).get("id"))
    if number.isdigit():
        return number
    value = doi_key(item.get("conceptdoi") or item.get("metadata", {}).get("conceptdoi"))
    match = re.fullmatch(r"doi:10\.5281/zenodo\.(\d+)", value)
    return match.group(1) if match else ""


def open_files(item):
    metadata = item.get("metadata", {})
    legacy = clean(metadata.get("access_right")).lower()
    access = item.get("access") or {}
    status = clean(access.get("status")).lower()
    record = clean(access.get("record")).lower()
    files = clean(access.get("files")).lower()
    if legacy and legacy != "open":
        return False
    if status and status != "open":
        return False
    if record and record != "public":
        return False
    if files and files != "public":
        return False
    return legacy == "open" or status == "open" or (record == "public" and files == "public")


def license_id(metadata):
    """Do not infer redistribution permission from public access."""
    values = []
    legacy = metadata.get("license")
    if legacy:
        values.append(legacy.get("id") if isinstance(legacy, dict) else legacy)
    rights = metadata.get("rights") or []
    for right in rights:
        values.append(right.get("id") if isinstance(right, dict) else right)
    ids = {clean(value).lower() for value in values}
    return next(iter(ids)) if len(ids) == 1 and ids <= LICENSES.keys() else ""


def pdf_descriptor(item):
    """Select only a uniquely identifiable, openly licensed manuscript PDF."""
    number = str(item.get("id", ""))
    concept = concept_id(item)
    license = license_id(item.get("metadata", {}))
    if not number.isdigit() or not concept or not license or not open_files(item):
        return None
    files = item.get("files") or []
    if isinstance(files, dict):
        entries = files.get("entries", {})
        files = [dict(value, key=key) for key, value in entries.items()] if isinstance(entries, dict) else []
    if not isinstance(files, list):
        return None
    pdfs = [f for f in files if isinstance(f, dict) and clean(f.get("key") or f.get("filename")).lower().endswith(".pdf")]
    if len(pdfs) != 1:
        return None
    file = pdfs[0]
    name = str(file.get("key") or file.get("filename") or "")
    if not name or "/" in name or "\\" in name or (file.get("access") or {}).get("hidden") is True:
        return None
    try:
        size = int(file.get("size") or file.get("filesize"))
    except (TypeError, ValueError):
        return None
    checksum = clean(file.get("checksum")).lower()
    if re.fullmatch(r"[0-9a-f]{32}", checksum):
        checksum = "md5:" + checksum
    if not 0 < size <= PDF_LIMIT or not re.fullmatch(r"(?:md5:[0-9a-f]{32}|sha256:[0-9a-f]{64})", checksum):
        return None
    return {
        "record": number, "concept": concept, "name": name,
        "size": size, "checksum": checksum, "license": license,
        "doi": doi_key(item.get("doi") or item.get("metadata", {}).get("doi") or item.get("pids", {}).get("doi", {}).get("identifier")),
    }


def parse_zenodo(payload):
    records = []
    hits = payload.get("hits", {}).get("hits")
    if not isinstance(hits, list):
        raise ValueError("unexpected Zenodo response")
    for item in hits:
        metadata = item.get("metadata", {})
        number = str(item.get("id", ""))
        if not number.isdigit():
            continue
        authors, orcids = zenodo_creators(metadata)
        if ORCID not in orcids:
            continue
        resource = metadata.get("resource_type", {})
        subtype = clean(resource.get("subtype")).lower()
        rid = clean(resource.get("id")).lower()
        if subtype != "preprint" and rid != "publication-preprint":
            continue
        if not open_files(item):
            continue
        title = clean(metadata.get("title"))
        if not title or not authors:
            continue
        ids = {"zenodo:" + number}
        doi = doi_key(item.get("doi") or metadata.get("doi") or item.get("pids", {}).get("doi", {}).get("identifier"))
        concept = doi_key(item.get("conceptdoi") or metadata.get("conceptdoi"))
        ids.update(filter(None, (doi, concept)))
        for related in metadata.get("related_identifiers", []):
            relation = related.get("relation") or related.get("relation_type") or ""
            if isinstance(relation, dict):
                relation = relation.get("id", "")
            relation = clean(relation).lower().replace("_", "").replace("-", "")
            if relation in {"isidenticalto", "isversionof", "hasversion", "isnewversionof", "ispreviousversionof"}:
                identifier = related.get("identifier", "")
                ids.update(filter(None, (doi_key(identifier), arxiv_key(identifier))))
        if concept_id(item):
            ids.add("zenodo-concept:" + concept_id(item))
        record = {
            "source": "zenodo", "title": title, "authors": authors,
            "date": date_value(metadata.get("publication_date") or item.get("created")),
            "ids": sorted(ids), "links": {"Zenodo": f"https://zenodo.org/records/{number}"},
            "record_doi": doi, "record_number": number,
        }
        descriptor = pdf_descriptor(item)
        if descriptor:
            record["pdf"] = descriptor
        else:
            print(f"Zenodo record {number}: link only (no uniquely identified eligible PDF with verified licence, size and checksum)")
        records.append(record)
    return records


def fetch_zenodo():
    query = f'creators.orcid:"{ORCID}"'
    hits, seen, page = [], set(), 1
    while True:
        url = query_url("https://zenodo.org/api/records", q=query, size=ZENODO_PAGE,
                        page=page, sort="mostrecent", all_versions="false")
        payload = json.loads(get(url, "application/json"))
        container = payload.get("hits", {})
        batch = container.get("hits")
        total = container.get("total")
        if isinstance(total, dict):
            total = total.get("value")
        if not isinstance(batch, list) or not isinstance(total, int) or total < 0:
            raise ValueError("unexpected Zenodo pagination response")
        if page == 1 and total == 0:
            raise ValueError("Zenodo returned an empty author search; keeping the deployed site for safety")
        if not batch and len(hits) < total:
            raise ValueError("incomplete Zenodo pagination")
        for item in batch:
            number = str(item.get("id", ""))
            if not number.isdigit() or number in seen:
                raise ValueError("duplicate/invalid record in Zenodo pagination; retry later")
            seen.add(number)
            hits.append(item)
        if len(hits) >= total:
            break
        page += 1
    # Guard against an obsolete seed record when Zenodo returns multiple versions.
    latest = {}
    for item in hits:
        key = concept_id(item) or str(item["id"])
        if key not in latest or int(item["id"]) > int(latest[key]["id"]):
            latest[key] = item
    # Legacy search usually supplies file metadata. Newer responses may omit it.
    # Resolve only already-authorized preprint records, not unrelated results.
    for key, item in list(latest.items()):
        meta = item.get("metadata", {})
        resource = meta.get("resource_type", {})
        _, orcids = zenodo_creators(meta)
        if (ORCID not in orcids or not open_files(item) or not license_id(meta)
                or (resource.get("subtype") != "preprint" and resource.get("id") != "publication-preprint")):
            continue
        files = item.get("files")
        if isinstance(files, list) and files:
            continue
        if isinstance(files, dict) and (files.get("entries") or files.get("enabled") is False):
            continue
        number = str(item["id"])
        detail = json.loads(get(f"https://zenodo.org/api/records/{number}", "application/json"))
        if str(detail.get("id")) != number:
            raise ValueError("unexpected Zenodo record detail")
        files = detail.get("files")
        if isinstance(files, dict) and files.get("enabled") and not files.get("entries") and open_files(detail):
            listing = json.loads(get(f"https://zenodo.org/api/records/{number}/files", "application/json"))
            entries = listing.get("entries")
            if not isinstance(entries, list):
                raise ValueError("unexpected Zenodo file listing")
            detail["files"] = entries
        latest[key] = detail
    return parse_zenodo({"hits": {"hits": list(latest.values())}})


def parse_arxiv(data):
    root = ET.fromstring(data)
    if root.tag != "{http://www.w3.org/2005/Atom}feed":
        raise ValueError("unexpected arXiv response")
    papers = []
    for item in root.findall("a:entry", ATOM):
        title = clean(item.findtext("a:title", default="", namespaces=ATOM))
        arxiv_id = arxiv_key(item.findtext("a:id", default="", namespaces=ATOM))
        authors = [clean(a.findtext("a:name", default="", namespaces=ATOM))
                   for a in item.findall("a:author", ATOM)]
        categories = [c.get("term", "") for c in item.findall("a:category", ATOM)]
        if not arxiv_id or not title or not any(normal(a) in NAMES for a in authors):
            continue
        if not any(c.startswith("math.") or c == "math-ph" for c in categories):
            continue
        ids = {arxiv_id}
        ids.update(filter(None, (doi_key(item.findtext("x:doi", default="", namespaces=ATOM)),
                                  doi_key("10.48550/arXiv." + arxiv_id[6:]))))
        papers.append({
            "source": "arxiv", "title": title, "authors": authors,
            "date": date_value(item.findtext("a:published", default="", namespaces=ATOM)),
            "ids": sorted(ids), "links": {"arXiv": "https://arxiv.org/abs/" + arxiv_id[6:]},
        })
    return papers


def fetch_arxiv():
    query = '(au:"Vicente Vergara" OR au:"Vergara, Vicente" OR au:vergara_v) AND (cat:math.* OR cat:math-ph)'
    start, records, seen = 0, [], set()
    while True:
        url = query_url("https://export.arxiv.org/api/query", search_query=query,
                        start=start, max_results=ARXIV_PAGE, sortBy="submittedDate", sortOrder="descending")
        data = get(url, "application/atom+xml")
        root = ET.fromstring(data)
        total = int(root.findtext("{http://a9.com/-/spec/opensearch/1.1/}totalResults", default="-1"))
        entries = root.findall("a:entry", ATOM)
        if total < 0 or (not entries and start < total):
            raise ValueError("incomplete arXiv pagination")
        for entry in entries:
            key = arxiv_key(entry.findtext("a:id", default="", namespaces=ATOM))
            if not key or key in seen:
                raise ValueError("duplicate/invalid entry from arXiv; retry later")
            seen.add(key)
        records.extend(parse_arxiv(data))
        start += len(entries)
        if start >= total:
            return records
        time.sleep(3)


def checked_record(record, source):
    """Validate the prior public snapshot before reusing it."""
    if not isinstance(record, dict) or record.get("source") != source:
        return False
    if not isinstance(record.get("title"), str) or not clean(record["title"]):
        return False
    if not isinstance(record.get("authors"), list) or not all(isinstance(a, str) for a in record["authors"]):
        return False
    if not isinstance(record.get("ids"), list) or not all(isinstance(x, str) for x in record["ids"]):
        return False
    if not isinstance(record.get("date"), str):
        return False
    links = record.get("links")
    if not isinstance(links, dict) or len(links) != 1:
        return False
    if source == "zenodo":
        return bool(re.fullmatch(r"https://zenodo\.org/records/\d+", str(links.get("Zenodo", ""))))
    if source == "arxiv":
        return bool(re.fullmatch(r"https://arxiv\.org/abs/.+", str(links.get("arXiv", ""))) and
                    arxiv_key(links.get("arXiv", "")))
    return False


def previous_snapshot(offline):
    """Previous publication is a recovery source, not permission to mirror files."""
    if offline:
        return {}
    try:
        data = json.loads(get(SITE + "preprints.json", "application/json", timeout=12))
        if not isinstance(data, dict):
            raise ValueError("invalid previous snapshot")
        return {source: [r for r in data.get(source, []) if checked_record(r, source)]
                for source in ("zenodo", "arxiv")}
    except urllib.error.HTTPError as error:
        if error.code == 404:
            print("No previous public snapshot (first publication).")
            return {}
        raise RuntimeError("Previous publication temporarily unavailable; keeping the deployed site") from error


def synchronize(previous, offline):
    if offline:
        return {"zenodo": [], "arxiv": []}
    # Do not deploy an incomplete replacement when Zenodo is unavailable.
    # This also prevents reusing a cached PDF without checking current permissions.
    zenodo = fetch_zenodo()
    if not zenodo and previous.get("zenodo"):
        print("::warning::Zenodo now returns no open preprints; no cached copies will be republished.")
    print(f"zenodo: fetched {len(zenodo)} records")
    try:
        arxiv = fetch_arxiv()
        if not arxiv and previous.get("arxiv"):
            raise ValueError("empty arXiv results")
        print(f"arxiv: fetched {len(arxiv)} records")
    except Exception as error:
        arxiv = previous.get("arxiv", [])
        print(f"::warning::arxiv: {error}; retained {len(arxiv)} prior records")
    return {"zenodo": zenodo, "arxiv": arxiv}


def merge(papers):
    """Group by normalized title or shared DOI, concept DOI, or arXiv ID."""
    groups = []
    for record in papers:
        keys = {"title:" + normal(record["title"]), *record["ids"]}
        matches = [i for i, group in enumerate(groups) if group["keys"] & keys]
        if not matches:
            groups.append({"keys": keys, "records": [record]})
        else:
            first = groups[matches[0]]
            first["keys"].update(keys)
            first["records"].append(record)
            for i in reversed(matches[1:]):
                other = groups.pop(i)
                first["keys"].update(other["keys"])
                first["records"].extend(other["records"])
    merged = []
    for group in groups:
        items = group["records"]
        # Prefer confirmed metadata over seeds, and the most recent source record.
        actual = [x for x in items if x["source"] != "manual"] or items
        ordered = sorted(actual, key=lambda r: r["date"], reverse=True)
        chosen = ordered[0]
        links = {}
        for record in ordered:
            for label, url in record["links"].items():
                links.setdefault(label, url)
        zenodo = sorted((r for r in ordered if r["source"] == "zenodo"),
                        key=lambda r: (r["date"], int(r.get("record_number") or 0)), reverse=True)
        paper = {"title": chosen["title"], "authors": chosen["authors"],
                 "date": chosen["date"], "links": links}
        if zenodo:
            z = zenodo[0]
            paper["links"]["Zenodo"] = z["links"]["Zenodo"]
            paper["record_doi"] = z.get("record_doi", "")
            if z.get("pdf"):
                paper["pdf"] = z["pdf"]
                paper["pdf_title"] = z["title"]
                paper["pdf_authors"] = z["authors"]
                paper["pdf_date"] = z["date"]
        merged.append(paper)
    return sorted(merged, key=lambda r: (r["date"], normal(r["title"])), reverse=True)


def render_list(papers, limit=LIMIT, archive=False):
    parts = []
    for p in (papers if limit is None else papers[:limit]):
        mirrored = archive and p.get("mirrored")
        title = html.escape(p["pdf_title"] if mirrored else p["title"])
        authors = html.escape(", ".join(p["pdf_authors"] if mirrored else p["authors"]))
        year = html.escape((p["pdf_date"] if mirrored else p["date"])[:4])
        links = "".join(f' · <a href="{html.escape(url, quote=True)}">{html.escape(label)} ↗</a>'
                        for label, url in sorted(p["links"].items()))
        if archive:
            doi = p.get("record_doi", "")
            if re.fullmatch(r"doi:10\.5281/zenodo\.\d+", doi):
                links += f' · <a href="https://doi.org/{html.escape(doi[4:], quote=True)}">DOI ↗</a>'
            if p.get("mirrored"):
                pdf = p["pdf"]
                label, url = LICENSES[pdf["license"]]
                links += (f' · <a href="zenodo-{pdf["concept"]}.pdf">PDF</a>'
                          f' · <a href="{url}">{label}</a> (unmodified Zenodo copy, record {pdf["record"]})')
        parts.append(f'            <li>\n              <div class="paper-title">{title}</div>\n'
                     f'              <div class="meta">{authors}'+ (f' · {year}' if year else '') + links +
                     '</div>\n            </li>')
    return "\n".join(parts)


def pdf_valid(data, descriptor):
    if len(data) != descriptor["size"] or not data.startswith(b"%PDF-"):
        return False
    algorithm, expected = descriptor["checksum"].split(":", 1)
    digest = hashlib.new(algorithm, data, usedforsecurity=False).hexdigest()
    return digest == expected


def same_published_pdf(previous, pdf):
    """Previous manifest is used only to find an identical public cached file."""
    for record in previous.get("zenodo", []):
        old = record.get("pdf") or {}
        if not isinstance(old, dict):
            continue
        if (record.get("mirrored") is True and old.get("concept") == pdf["concept"]
                and old.get("checksum") == pdf["checksum"] and old.get("size") == pdf["size"]):
            return True
    return False


def prior_mirror(previous, concept):
    return any(r.get("mirrored") is True and isinstance(r.get("pdf"), dict) and r["pdf"].get("concept") == concept
               for r in previous.get("zenodo", []))


def mirror_pdf(paper, previous, archive_dir):
    pdf = paper["pdf"]
    filename = f'zenodo-{pdf["concept"]}.pdf'
    source = f'https://zenodo.org/records/{pdf["record"]}/files/{urllib.parse.quote(pdf["name"], safe="")}?download=1'
    urls = [SITE + "preprints/" + filename, source] if same_published_pdf(previous, pdf) else [source]
    for url in urls:
        try:
            data = get(url, "application/pdf", timeout=25, max_bytes=PDF_LIMIT)
            if not pdf_valid(data, pdf):
                raise ValueError("PDF size, signature or checksum mismatch")
            (archive_dir / filename).write_bytes(data)
            paper["mirrored"] = True
            origin = "previous site" if url.startswith(SITE) else "Zenodo"
            print(f'PDF {filename}: verified ({origin})')
            return
        except Exception as error:
            print(f'::warning::PDF {filename}: {error}')
    if prior_mirror(previous, pdf["concept"]):
        # Publishing a partial build would turn a known stable PDF URL into a 404.
        raise RuntimeError(f"Cannot maintain previously published {filename}; keeping the deployed site")
    print(f'::warning::New PDF {filename} not yet available; archive keeps the repository link and retries next run')


def render_archive(papers):
    listing = render_list(papers, limit=None, archive=True)
    if not listing:
        listing = "<li>No public preprints are currently available.</li>"
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <meta name="description" content="Public preprint archive of Vicente Vergara, Universidad de Concepción.">
  <title>Preprint Archive — Vicente Vergara</title>
  <style>
    :root{{--paper:#fcf5e9;--ink:#223c6a;--muted:#49596a;--line:#ded8cf;--accent:#805507;--gold:#e69b0a}}
    *{{box-sizing:border-box}}
    body{{margin:0;background:var(--paper);color:var(--ink);font:16px/1.65 system-ui,-apple-system,sans-serif}}
    header{{background:var(--ink);border-bottom:3px solid var(--gold)}}
    .wrap{{width:min(960px,calc(100% - 44px));margin:auto}}
    .nav{{padding:20px 0;display:flex;align-items:center;gap:12px;flex-wrap:wrap}}
    header a{{color:#fff;text-decoration:none;font-weight:600}}
    a{{color:var(--accent);text-underline-offset:.2em}}
    a:focus-visible{{outline:2px solid var(--accent);outline-offset:3px}}
    header a:focus-visible{{outline-color:#fff}}
    main{{padding:44px 0 70px}}
    h1{{font:400 clamp(2.4rem,6vw,3.7rem)/1.1 Georgia,serif;margin:0 0 16px}}
    p{{color:var(--muted);max-width:740px}}
    .papers{{list-style:none;margin:28px 0 0;padding:0}}
    .papers li{{border-top:1px solid var(--line);padding:18px 0}}
    .paper-title{{font:400 1.23rem/1.45 Georgia,serif}}
    .meta{{font-size:.88rem;color:var(--muted);margin-top:5px;overflow-wrap:anywhere}}
  </style>
</head>
<body>
  <header><div class="wrap nav"><a href="../">← Vicente Vergara · Academic homepage</a></div></header>
  <main class="wrap">
    <h1>Preprint Archive</h1>
    <p>Public preprints retrieved from Zenodo and arXiv. Repository records identify the source; local PDF copies retain their original content and licence.</p>
    <p>{len(papers)} unique preprints · <a href="../#preprints">Recent preprints</a></p>
    <ul class="papers">
{listing}
    </ul>
  </main>
</body>
</html>
"""


def build(source, output, offline=False):
    template = source.read_text(encoding="utf-8")
    previous = previous_snapshot(offline)
    snapshot = synchronize(previous, offline)
    papers = merge(snapshot["zenodo"] + snapshot["arxiv"] + (SEED if offline else []))
    pattern = re.compile(r'(<ul\s+class=["\']papers["\']\s*>).*?(</ul>)', re.S)
    updated, count = pattern.subn(lambda m: m.group(1) + "\n" + render_list(papers) + "\n          " + m.group(2), template)
    if count != 1:
        raise ValueError('Expected exactly one <ul class="papers"> in index.html')
    # Add the archive link only to the generated copy; the existing source stays editable.
    marker = '<div class="records" aria-label="Preprint archives">'
    if updated.count(marker) != 1:
        raise ValueError("Expected exactly one Preprint archives link container")
    before, tail = updated.split(marker, 1)
    records, after = tail.split("</div>", 1)
    records = re.sub(r'\n[ \t]*<a href="https://zenodo\.org/records/\d+">Zenodo record \d+ ↗</a>', "", records)
    updated = before + marker + '\n            <a href="./preprints/">View complete preprint archive →</a>' + records + "</div>" + after
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise ValueError(f"Output {output} must be a fresh directory; refusing to overwrite existing files")
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        stage = Path(tmp) / "site"
        archive = stage / "preprints"
        archive.mkdir(parents=True)
        candidates = [p for p in papers if p.get("pdf")]
        planned = sum(p["pdf"]["size"] for p in candidates)
        if planned > SITE_LIMIT:
            raise ValueError("Planned PDF archive exceeds safe GitHub Pages size; review before deployment")
        if candidates:
            with ThreadPoolExecutor(max_workers=3) as pool:
                list(pool.map(lambda p: mirror_pdf(p, previous, archive), candidates))
        mirrors = {p["pdf"]["record"] for p in candidates if p.get("mirrored")}
        for record in snapshot["zenodo"]:
            record["mirrored"] = bool(record.get("pdf") and record["pdf"]["record"] in mirrors)
        (stage / "index.html").write_text(updated, encoding="utf-8")
        (archive / "index.html").write_text(render_archive(papers), encoding="utf-8")
        (stage / "preprints.json").write_text(json.dumps(snapshot, indent=2, ensure_ascii=False), encoding="utf-8")
        # Verify every generated local PDF link points at a real, valid file.
        for p in candidates:
            if p.get("mirrored"):
                pdf = p["pdf"]
                path = archive / f'zenodo-{pdf["concept"]}.pdf'
                if not path.is_file() or not pdf_valid(path.read_bytes(), pdf):
                    raise ValueError(f"Broken/corrupt local PDF: {path.name}")
        if sum(f.stat().st_size for f in stage.rglob("*") if f.is_file()) > SITE_LIMIT:
            raise ValueError("Generated site exceeds safe size")
        if output.exists():
            output.rmdir()
        shutil.move(str(stage), str(output))
    print(f"Generated site with {min(len(papers), LIMIT)} recent unique titles.")
    print(f"Archive: {len(papers)} unique preprints; {len(mirrors)} verified local PDFs.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("index.html"))
    parser.add_argument("--output", type=Path, default=Path("_site"))
    parser.add_argument("--offline", action="store_true", help="Test the static fallback without network access.")
    args = parser.parse_args()
    build(args.source, args.output, args.offline)
