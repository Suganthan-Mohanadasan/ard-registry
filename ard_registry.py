#!/usr/bin/env python3
"""
ard-registry: a minimal Agentic Resource Discovery (ARD) registry.

This is the half of ARD that no one has shipped on the open web yet: a service
that crawls domains, reads their ai-catalog.json, indexes the entries, and
answers natural-language "who can do X" queries. It speaks the same
SearchRequest/SearchResponse envelope as Hugging Face's hf-discover, so the
official client can talk to it directly:

    python3 ard_registry.py serve --port 8080
    hf-discover search --registry-url http://localhost:8080 "search an SEO blog"

Stdlib only. No pip installs. Python 3.10+.

Commands:
    crawl <domain> [domain...]      Discover + index catalogs for domains
    crawl --seeds seeds.txt         Discover + index from a newline list
    search "<text>" [--type T]      Rank indexed entries against a query
    list                            Show everything in the index
    serve [--port 8080]             Expose POST /search + GET /.well-known/ai-catalog.json

Discovery checks all four ARD anchors per domain:
    1. /.well-known/ai-catalog.json   (primary)
    2. robots.txt   Agentmap: <url>
    3. <link rel="ai-catalog" href="...">  in the homepage <head>
    4. HTTP  Link: <...>; rel="ai-catalog"  response header
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
import urllib.error
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UA = "ard-registry/0.1 (+https://suganthan.com; minimal ARD crawler)"
TIMEOUT = 15
INDEX_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.json")

# Words that carry no discovery signal, stripped before matching.
STOPWORDS = {
    "a", "an", "and", "the", "find", "me", "that", "can", "for", "of", "to",
    "with", "is", "are", "i", "want", "need", "some", "my", "this", "it", "on",
    "search", "searches",  # too generic on its own; tags/caps still carry it
}


# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #
def _get(url: str):
    """Return (status, headers, body_text). Never raises; returns ('ERR', {}, msg)."""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            body = r.read(2_000_000).decode("utf-8", "replace")
            return r.status, dict(r.headers.items()), body
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers.items() if e.headers else {}), ""
    except Exception as e:  # noqa: BLE001 - one bad domain must not kill the crawl
        return "ERR", {}, str(e)


def _normalise_host(raw: str) -> str:
    raw = raw.strip()
    raw = re.sub(r"^https?://", "", raw, flags=re.I)
    return raw.split("/")[0].strip()


# --------------------------------------------------------------------------- #
# Discovery: find candidate catalog URLs across the four anchors
# --------------------------------------------------------------------------- #
def discover_catalog_urls(host: str) -> tuple[list[str], dict]:
    base = f"https://{host}"
    found: list[str] = []
    anchors = {"well-known": None, "robots": None, "html-link": None, "link-header": None}

    # 1. well-known
    wk = f"{base}/.well-known/ai-catalog.json"
    status, _, _ = _get(wk)
    if status == 200:
        anchors["well-known"] = wk
        found.append(wk)
    else:
        anchors["well-known"] = f"HTTP {status}"

    # 2. robots.txt  ->  Agentmap: <url>
    rstatus, _, rbody = _get(f"{base}/robots.txt")
    if rstatus == 200:
        for m in re.finditer(r"(?im)^\s*Agentmap:\s*(\S+)", rbody):
            url = m.group(1).strip()
            anchors["robots"] = url
            if url not in found:
                found.append(url)

    # 3 + 4. homepage HTML <link rel=ai-catalog> and HTTP Link header (one fetch)
    hstatus, hheaders, hbody = _get(base + "/")
    if hstatus == 200:
        m = re.search(
            r"""<link\b[^>]*\brel=["']?ai-catalog["']?[^>]*\bhref=["']?([^"'\s>]+)""",
            hbody, flags=re.I,
        ) or re.search(
            r"""<link\b[^>]*\bhref=["']?([^"'\s>]+)[^>]*\brel=["']?ai-catalog["']?""",
            hbody, flags=re.I,
        )
        if m:
            url = _resolve(base, m.group(1))
            anchors["html-link"] = url
            if url not in found:
                found.append(url)
    link_hdr = hheaders.get("Link") or hheaders.get("link")
    if link_hdr:
        lm = re.search(r"<([^>]+)>\s*;[^,]*rel=\"?ai-catalog\"?", link_hdr, flags=re.I)
        if lm:
            url = _resolve(base, lm.group(1))
            anchors["link-header"] = url
            if url not in found:
                found.append(url)

    return found, anchors


def _resolve(base: str, href: str) -> str:
    if href.startswith("http"):
        return href
    if href.startswith("/"):
        return base + href
    return f"{base}/{href}"


# --------------------------------------------------------------------------- #
# Catalog fetch + validation
# --------------------------------------------------------------------------- #
URN_RE = re.compile(r"^urn:ai:[^:]+:[^:]+:.+")


def fetch_catalog(url: str) -> tuple[dict | None, list[str]]:
    warnings: list[str] = []
    status, _, body = _get(url)
    if status != 200:
        return None, [f"fetch failed (HTTP {status})"]
    try:
        cat = json.loads(body)
    except Exception as e:  # noqa: BLE001
        return None, [f"not valid JSON: {e}"]
    if cat.get("specVersion") != "1.0":
        warnings.append(f"specVersion is {cat.get('specVersion')!r} (expected '1.0')")
    if not isinstance(cat.get("entries"), list):
        return None, warnings + ["no 'entries' array"]
    for e in cat["entries"]:
        ident = e.get("identifier", "")
        if not URN_RE.match(ident):
            warnings.append(f"entry identifier not a valid urn:ai URN: {ident!r}")
    return cat, warnings


# --------------------------------------------------------------------------- #
# Index storage
# --------------------------------------------------------------------------- #
def load_index() -> dict:
    if os.path.exists(INDEX_PATH):
        with open(INDEX_PATH, encoding="utf-8") as f:
            idx = json.load(f)
            idx.setdefault("registries", [])
            return idx
    return {"crawledAt": None, "entries": [], "registries": []}


def save_index(idx: dict) -> None:
    idx["crawledAt"] = datetime.now(timezone.utc).isoformat()
    with open(INDEX_PATH, "w", encoding="utf-8") as f:
        json.dump(idx, f, indent=2, ensure_ascii=False)


# --------------------------------------------------------------------------- #
# Search scoring
# --------------------------------------------------------------------------- #
def tokenize(value) -> set[str]:
    if value is None:
        return set()
    if isinstance(value, (list, tuple)):
        value = " ".join(str(v) for v in value)
    toks = re.findall(r"[a-z0-9]+", str(value).lower())
    return {t for t in toks if t not in STOPWORDS and len(t) > 1}


def score_entry(entry: dict, q: set[str]) -> int:
    """ARD relevance, integer 0-100. A query token is worth more when it lands in
    a representativeQuery than in the description, mirroring how registries embed
    representativeQueries for natural-language matching."""
    if not q:
        return 0
    fields = [
        (tokenize(entry.get("representativeQueries")), 5.0),
        (tokenize(entry.get("displayName")), 3.0),
        (tokenize(entry.get("tags")), 2.0),
        (tokenize(entry.get("capabilities")), 2.0),
        (tokenize(entry.get("description")), 1.0),
    ]
    max_w = 5.0
    s = 0.0
    for tok in q:
        best = max((w for ftoks, w in fields if tok in ftoks), default=0.0)
        s += best
    return int(round(100 * s / (len(q) * max_w)))


def search(idx: dict, text: str, type_filter: list[str] | None, page_size: int = 10) -> list[dict]:
    q = tokenize(text)
    out = []
    for e in idx["entries"]:
        if type_filter and e.get("type") not in type_filter:
            continue
        sc = score_entry(e, q)
        if sc > 0:
            # ARD v0.5 SearchResponse requires an integer score and a `source`
            # (the origin catalog/registry) on every result.
            out.append({**e, "score": sc, "source": e.get("_source", "")})
    out.sort(key=lambda x: x["score"], reverse=True)
    return out[:page_size]


# --------------------------------------------------------------------------- #
# Federation: fan out to nested registries discovered in catalogs
# --------------------------------------------------------------------------- #
def federate_search(registries: list[dict], text: str,
                    type_filter: list[str] | None, page_size: int) -> list[dict]:
    """POST an ARD SearchRequest to each known registry's /search and merge the
    ranked results. This is what turns a catalog's `application/ai-registry+json`
    pointer (e.g. Hugging Face's) into live, searchable entries. Client-side by
    design: arbitrary URL fetching belongs in a user-controlled client, not the
    served endpoint, so `serve` never does this."""
    payload = {"query": {"text": text}, "pageSize": page_size}
    if type_filter:
        payload["query"]["filter"] = {"type": type_filter}
    body = json.dumps(payload).encode("utf-8")

    results: list[dict] = []
    for reg in registries:
        resp, hit_url, err = None, None, None
        for url in _candidate_search_urls(reg):
            try:
                req = urllib.request.Request(
                    url, data=body, method="POST",
                    headers={"User-Agent": UA, "Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                    resp = json.loads(r.read(4_000_000).decode("utf-8", "replace"))
                hit_url = url
                break
            except Exception as e:  # noqa: BLE001 - try next candidate, never crash
                err = e
        if resp is None:
            print(f"  ! federation failed: {reg.get('displayName', reg['url'])} -> {err}",
                  file=sys.stderr)
            continue
        for item in resp.get("results", []):
            item.setdefault("source", hit_url)
            item["_federated"] = reg.get("displayName", _normalise_host(reg["url"]))
            results.append(item)
    return results


def _candidate_search_urls(reg: dict) -> list[str]:
    """Search URLs to try for a registry, in order. First the advertised base,
    then the same path rebased onto the host that actually served the catalog,
    which recovers from publishers that advertise a stale/staging public base."""
    base = reg["url"].rstrip("/")
    advertised = base if base.endswith("/search") else base + "/search"
    cands = [advertised]
    m = re.match(r"(https?://[^/]+)", reg.get("source", "") or "")
    if m:
        path = re.sub(r"^https?://[^/]+", "", advertised)
        rebased = m.group(1) + path
        if rebased not in cands:
            cands.append(rebased)
    return cands


def _dedupe(results: list[dict]) -> list[dict]:
    """Collapse the same resource returned by multiple registries, keeping the
    highest score. Keyed on the ARD identifier (URNs are domain-anchored and
    globally unique), falling back to type+url."""
    best: dict = {}
    for r in results:
        key = r.get("identifier") or (r.get("type", ""), r.get("url", ""))
        if key not in best or int(r.get("score", 0)) > int(best[key].get("score", 0)):
            best[key] = r
    return list(best.values())


def _cap_per_source(results: list[dict], n: int) -> list[dict]:
    """Keep at most n highest-scoring results per source. Scores from different
    registries are not directly comparable, so balancing avoids one large index
    drowning out everything else (the same stance hf-discover takes)."""
    kept: dict[str, int] = {}
    out = []
    for r in sorted(results, key=lambda x: int(x.get("score", 0)), reverse=True):
        src = r.get("_federated") or r.get("_host") or _normalise_host(r.get("source", ""))
        if kept.get(src, 0) >= n:
            continue
        kept[src] = kept.get(src, 0) + 1
        out.append(r)
    return out


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def cmd_crawl(args) -> None:
    hosts = list(args.domains)
    if args.seeds:
        with open(args.seeds, encoding="utf-8") as f:
            hosts += [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
    hosts = [_normalise_host(h) for h in hosts]
    if not hosts:
        sys.exit("no domains given (pass domains or --seeds file)")

    idx = load_index()
    by_ident = {e["identifier"]: e for e in idx["entries"]}
    by_reg = {r["url"]: r for r in idx.get("registries", [])}

    for host in hosts:
        urls, anchors = discover_catalog_urls(host)
        hits = [k for k, v in anchors.items() if v and not str(v).startswith("HTTP")]
        if not urls:
            print(f"✗ {host:38s} no catalog  (well-known: {anchors['well-known']})")
            continue
        n_new = 0
        seen_urls = set()
        for url in urls:
            if url in seen_urls:
                continue
            seen_urls.add(url)
            cat, warnings = fetch_catalog(url)
            if cat is None:
                print(f"✗ {host:38s} {url} -> {warnings}")
                continue
            for entry in cat["entries"]:
                entry = {**entry, "_source": url, "_host": host,
                         "_publisher": cat.get("host", {}).get("displayName", host)}
                if entry["identifier"] not in by_ident:
                    n_new += 1
                by_ident[entry["identifier"]] = entry
                # A nested registry pointer becomes a federation target.
                if entry.get("type") == "application/ai-registry+json":
                    by_reg[entry["url"]] = {
                        "url": entry["url"],
                        "displayName": entry.get("displayName", host),
                        "source": url,
                    }
            if warnings:
                for w in warnings:
                    print(f"  ! {host}: {w}")
        print(f"✓ {host:38s} anchors=[{','.join(hits)}]  +{n_new} entries")

    idx["entries"] = list(by_ident.values())
    idx["registries"] = list(by_reg.values())
    save_index(idx)
    nreg = len(idx["registries"])
    reg_note = f" and {nreg} federated registr{'y' if nreg == 1 else 'ies'}" if nreg else ""
    print(f"\nIndex now holds {len(idx['entries'])} entries{reg_note} -> {INDEX_PATH}")


def cmd_search(args) -> None:
    idx = load_index()
    registries = idx.get("registries", [])
    local = search(idx, args.text, args.type, page_size=100)
    fed = [] if args.local_only else federate_search(registries, args.text, args.type, args.limit)
    merged = _dedupe(local + fed)
    if args.max_per_source:
        merged = _cap_per_source(merged, args.max_per_source)
    merged.sort(key=lambda x: int(x.get("score", 0)), reverse=True)
    merged = merged[: args.limit]

    if args.json:
        print(json.dumps({"results": merged}, indent=2, ensure_ascii=False))
        return
    if not merged:
        print("no matches")
        return

    nreg = 0 if args.local_only else len(registries)
    fed_note = ""
    if nreg:
        fed_note = f", {nreg} federated registr" + ("y" if nreg == 1 else "ies")
    print(f'query: "{args.text}"   ({len(idx["entries"])} local entries{fed_note})\n')
    for r in merged:
        label = r.get("_publisher") or r.get("_federated") or _normalise_host(r.get("source", ""))
        tag = "  ⇄ federated" if r.get("_federated") else ""
        print(f"  [{int(r.get('score', 0)):3d}] {r.get('displayName', '?')}{tag}")
        print(f"        {r.get('type', '')}  <{label}>")
        print(f"        {r.get('url', '')}")
        desc = (r.get("description") or "").strip().replace("\n", " ")
        print(f"        {desc[:110]}{'…' if len(desc) > 110 else ''}\n")


def cmd_list(args) -> None:
    idx = load_index()
    print(f"{len(idx['entries'])} entries (crawled {idx.get('crawledAt')})\n")
    for e in idx["entries"]:
        print(f"  {e.get('type',''):40s} {e['identifier']}")


def cmd_serve(args) -> None:
    idx = load_index()
    self_catalog = {
        "specVersion": "1.0",
        "host": {"displayName": "Mini ARD Registry", "identifier": "did:web:localhost"},
        "entries": [{
            "identifier": "urn:ai:localhost:registry:mini",
            "displayName": "Mini ARD Registry",
            "type": "application/ai-registry+json",
            "url": f"http://localhost:{args.port}",
            "description": "Self-hosted ARD registry over locally crawled catalogs.",
        }],
    }

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # quiet
            pass

        def _send(self, obj, ctype="application/json"):
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path.startswith("/.well-known/ai-catalog.json"):
                self._send(self_catalog, "application/ai-catalog+json")
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self):
            if not self.path.rstrip("/").endswith("/search"):
                self.send_response(404)
                self.end_headers()
                return
            n = int(self.headers.get("Content-Length", 0))
            try:
                req = json.loads(self.rfile.read(n) or b"{}")
            except Exception:  # noqa: BLE001
                req = {}
            qy = req.get("query", {})
            text = qy.get("text", "")
            tfilter = (qy.get("filter") or {}).get("type")
            page = req.get("pageSize", 10)
            self._send({"results": search(idx, text, tfilter, page)})

    srv = ThreadingHTTPServer(("127.0.0.1", args.port), H)
    print(f"Mini ARD registry on http://127.0.0.1:{args.port}")
    print(f"  GET  /.well-known/ai-catalog.json   ({len(idx['entries'])} entries indexed)")
    print(f"  POST /search   (ARD SearchRequest envelope)")
    print(f"\nPoint the official client at it:")
    print(f'  hf-discover search --registry-url http://127.0.0.1:{args.port} "your query"\n')
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")


def main() -> None:
    p = argparse.ArgumentParser(description="Minimal ARD registry")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("crawl", help="discover + index catalogs for domains")
    c.add_argument("domains", nargs="*")
    c.add_argument("--seeds", help="newline-separated file of domains")
    c.set_defaults(func=cmd_crawl)

    s = sub.add_parser("search", help="rank indexed entries against a query")
    s.add_argument("text")
    s.add_argument("--type", action="append", help="filter by entry type (repeatable)")
    s.add_argument("--limit", type=int, default=10)
    s.add_argument("--local-only", action="store_true", help="skip federated registries")
    s.add_argument("--max-per-source", type=int, default=None,
                   help="cap results kept per source (balances large registries)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_search)

    l = sub.add_parser("list", help="show the index")
    l.set_defaults(func=cmd_list)

    sv = sub.add_parser("serve", help="expose POST /search + discovery doc")
    sv.add_argument("--port", type=int, default=8080)
    sv.set_defaults(func=cmd_serve)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
