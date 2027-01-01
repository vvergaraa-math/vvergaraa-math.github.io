#!/usr/bin/env python3
"""Build a static GitHub Pages site from public Zenodo and arXiv metadata.

The repository's index.html remains the editable template. The build updates only
the generated copy of its recent-preprints list. No credentials are required.
"""
import argparse
import datetime as dt
import html
import json
import re
import sys
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ORCID = "0000-0002-4931-2625"
KNOWN_ZENODO = {"25839357", "25839666"}
SITE = "https://vvergaraa-math.github.io/"
LIMIT = 12
AGENT = "VicenteVergaraAcademicSite/1.0 (+https://vvergaraa-math.github.io/)"
ATOM = {"a": "http://www.w3.org/2005/Atom", "x": "http://arxiv.org/schemas/atom"}
ARXIV_ID = re.compile(r"(?:\d{4}\.\d{4,5}|[a-z][a-z.-]*/\d{7})(?:v\d+)?", re.I)
DOI = re.compile(r"10\.\d{4,9}/\S+", re.I)
NAMES = {"vicente vergara", "vergara vicente", "vicente vergara aguilar",
         "vergara aguilar vicente", "vicente vergara a", "vergara a vicente"}
# Known titles from the author's website, retained until metadata is fetched.
# The two record URLs are already linked separately in the source HTML;
# no unverified title-to-record mapping is invented here.
SEED = [
    {"source": "manual", "title": "Global Stability and Geometric Obstructions in Weighted Fourier Extension Inequalities",
     "authors": ["Vicente Vergara"], "date": "2026-12-31", "ids": [], "links": {}},
    {"source": "manual", "title": "Critical Fourier Moments of Ahlfors Regular Measures and Sharp Lorentz Bounds for Riesz Potentials",
     "authors": ["Vicente Vergara"], "date": "2026-12-31", "ids": [], "links": {}},
]


def get(url, accept, timeout=35):
    request = urllib.request.Request(url, headers={"User-Agent": AGENT, "Accept": accept})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read(8_000_001)
    if len(data) > 8_000_000:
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
        if ORCID not in orcids and number not in KNOWN_ZENODO:
            continue
        resource = metadata.get("resource_type", {})
        subtype = clean(resource.get("subtype")).lower()
        rid = clean(resource.get("id")).lower()
        # The two explicitly supplied record IDs are trusted individually.
        if number not in KNOWN_ZENODO and subtype != "preprint" and rid != "publication-preprint":
            continue
        access = clean(metadata.get("access_right")).lower()
        if access and access != "open":
            continue
        status = item.get("access", {}).get("status", "")
        if status in {"restricted", "embargoed", "closed", "metadata-only"}:
            continue
        title = clean(metadata.get("title"))
        if not title or not authors:
            continue
        ids = {"zenodo:" + number}
        doi = doi_key(item.get("doi") or metadata.get("doi"))
        concept = doi_key(item.get("conceptdoi") or metadata.get("conceptdoi"))
        ids.update(filter(None, (doi, concept)))
        for related in metadata.get("related_identifiers", []):
            relation = clean(related.get("relation")).lower().replace("_", "").replace("-", "")
            if relation in {"isidenticalto", "isversionof", "hasversion", "isnewversionof", "ispreviousversionof"}:
                identifier = related.get("identifier", "")
                ids.update(filter(None, (doi_key(identifier), arxiv_key(identifier))))
        records.append({
            "source": "zenodo", "title": title, "authors": authors,
            "date": date_value(metadata.get("publication_date") or item.get("created")),
            "ids": sorted(ids), "links": {"Zenodo": f"https://zenodo.org/records/{number}"},
        })
    return records


def fetch_zenodo():
    query = f'creators.orcid:"{ORCID}" OR recid:25839357 OR recid:25839666'
    url = query_url("https://zenodo.org/api/records", q=query, size=25,
                    sort="mostrecent", all_versions="false")
    return parse_zenodo(json.loads(get(url, "application/json")))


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
    url = query_url("https://export.arxiv.org/api/query", search_query=query,
                    start=0, max_results=50, sortBy="submittedDate", sortOrder="descending")
    return parse_arxiv(get(url, "application/atom+xml"))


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
    if offline:
        return {}
    try:
        data = json.loads(get(SITE + "preprints.json", "application/json", timeout=12))
        return {source: [r for r in data.get(source, [])[:100] if checked_record(r, source)]
                for source in ("zenodo", "arxiv")}
    except Exception as error:
        print(f"No previous public snapshot: {error}")
        return {}


def synchronize(previous, offline):
    result = {}
    for source, fetch in (("zenodo", fetch_zenodo), ("arxiv", fetch_arxiv)):
        previous_records = previous.get(source, [])
        try:
            if offline:
                raise RuntimeError("offline test")
            fresh = fetch()
            # Empty results can be caused by transient indexing/API problems.
            if not fresh:
                raise ValueError("no matching results; keeping previous snapshot")
            result[source] = fresh
            print(f"{source}: fetched {len(fresh)} records")
        except Exception as error:
            result[source] = previous_records
            print(f"::warning::{source}: {error}; retained {len(previous_records)} prior records")
    return result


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
        merged.append({"title": chosen["title"], "authors": chosen["authors"],
                       "date": chosen["date"], "links": links})
    return sorted(merged, key=lambda r: (r["date"], normal(r["title"])), reverse=True)


def render_list(papers):
    parts = []
    for p in papers[:LIMIT]:
        title = html.escape(p["title"])
        authors = html.escape(", ".join(p["authors"]))
        year = html.escape(p["date"][:4])
        links = "".join(f' · <a href="{html.escape(url, quote=True)}">{html.escape(label)} ↗</a>'
                        for label, url in sorted(p["links"].items()))
        parts.append(f'            <li>\n              <div class="paper-title">{title}</div>\n'
                     f'              <div class="meta">{authors}'+ (f' · {year}' if year else '') + links +
                     '</div>\n            </li>')
    return "\n".join(parts)


def build(source, output, offline=False):
    template = source.read_text(encoding="utf-8")
    previous = previous_snapshot(offline)
    snapshot = synchronize(previous, offline)
    # Preserve the two existing titles during the first run or a partial failure.
    # Once both known Zenodo records are present, their live metadata supersedes the seeds.
    known = {identifier[7:] for r in snapshot["zenodo"] for identifier in r["ids"]
             if identifier.startswith("zenodo:")}
    seeds = [] if KNOWN_ZENODO <= known else SEED
    papers = merge(snapshot["zenodo"] + snapshot["arxiv"] + seeds)
    pattern = re.compile(r'(<ul\s+class=["\']papers["\']\s*>).*?(</ul>)', re.S)
    updated, count = pattern.subn(lambda m: m.group(1) + "\n" + render_list(papers) + "\n          " + m.group(2), template)
    if count != 1:
        raise ValueError("Expected exactly one <ul class=\"papers\"> in index.html")
    output.mkdir(parents=True, exist_ok=True)
    (output / "index.html").write_text(updated, encoding="utf-8")
    (output / "preprints.json").write_text(json.dumps(snapshot, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Generated site with {min(len(papers), LIMIT)} recent unique titles.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("index.html"))
    parser.add_argument("--output", type=Path, default=Path("_site"))
    parser.add_argument("--offline", action="store_true", help="Test the static fallback without network access.")
    args = parser.parse_args()
    build(args.source, args.output, args.offline)