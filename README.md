# ard-registry

A small Agentic Resource Discovery registry. It crawls websites for their `ai-catalog.json`, indexes what each one offers an AI agent, ranks the entries against a plain-English question, and federates into other registries so one search covers many catalogs at once.

ARD launched on 17 June 2026 from Google and 10 other companies. It has 2 halves. The first is a static file every site publishes at `/.well-known/ai-catalog.json` that lists its MCP servers, A2A agents and APIs. The second is a registry that reads those files and answers "who can do X" for an agent. Most of the attention so far has gone to the first half. The open registry is the part almost nobody has built. This is that part, small enough to run on a laptop.

## What it does

1. Crawls a list of domains and checks all 4 ways ARD lets a site advertise its catalog.
2. Indexes every entry it finds.
3. Ranks those entries against a natural-language question, the way a search engine ranks pages.
4. Federates. When a catalog points at another registry, it queries that registry too and blends the results in.

## Install

Nothing to install beyond Python 3.10 or newer. It uses the standard library only.

```bash
git clone https://github.com/Suganthan-Mohanadasan/ard-registry.git
cd ard-registry
```

## Usage

```bash
# Crawl a few domains (or point at a file with --seeds seeds.txt)
python3 ard_registry.py crawl suganthan.com huggingface-hf-discover.hf.space

# Ask it something in plain English
python3 ard_registry.py search "find an MCP server that can search an SEO blog"

# Restrict to one kind of resource
python3 ard_registry.py search "transcribe audio" --type application/mcp-server-card+json

# Run it as a service that speaks the ARD protocol
python3 ard_registry.py serve --port 8080
```

Because it speaks the standard, the official Hugging Face client can query it directly:

```bash
hf-discover search --registry-url http://127.0.0.1:8080/ "search a blog about SEO"
```

## The 4 discovery anchors

| # | Where it looks | What it reads |
|---|---|---|
| 1 | `/.well-known/ai-catalog.json` | the catalog itself |
| 2 | `robots.txt` | an `Agentmap:` line pointing at the catalog |
| 3 | the homepage `<head>` | `<link rel="ai-catalog" href="...">` |
| 4 | the HTTP response headers | a `Link:` header with `rel="ai-catalog"` |

## How ranking works

Plain and explainable, with no embeddings and no API keys. Every word in your question is worth most when it appears in an entry's `representativeQueries`, then its name, then its tags and capabilities, then its description. The score is the share of your question the entry covers, from 0 to 100. A clean match on a representative query scores 100.

## Federation

When a crawled catalog advertises another registry, the crawler records it. At search time it sends the same question to that registry and merges the results in. One query can search your own catalog and Hugging Face's thousands of live Spaces together.

- `--local-only` turns federation off and searches only what you crawled.
- `--max-per-source N` keeps at most N results per source, so one large registry does not swamp the rest.
- Results are deduplicated by their ARD identifier, keeping the higher score.

Federation runs only in the client, the `search` command. The `serve` endpoint never reaches out to other URLs on its own, which keeps a public deployment from being abused to fetch arbitrary hosts.

If a registry advertises an address that does not resolve, the client retries the same path on the host that actually served the catalog. Hugging Face currently advertises a dead `evalstate-hf-discover.hf.space` host, so this fallback is what makes federation into their live registry work.

## Limits and next steps

1. It indexes static catalogs and federates into registries it finds. It does not yet read DNS Service Binding records, the 5th anchor the spec defines.
2. Federated results are fetched fresh on every search rather than cached.
3. A hosted version with a web form is the obvious next move, so people can check their own site without touching Python.

## Licence

MIT. See the LICENSE file.
