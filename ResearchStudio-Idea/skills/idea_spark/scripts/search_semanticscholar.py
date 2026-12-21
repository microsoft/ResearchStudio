"""Semantic Scholar search connector.

Why: Semantic Scholar (~200M works, CS-focused) provides cleaner CS/ML retrieval
than OpenAlex's broad academic indexing. Key differentiators vs OpenAlex:
- TLDR field (Allen AI auto-generated 1-sentence summary) for quick relevance triage
- External IDs include DBLP key, arxiv ID, DOI in one record (better dedup)
- More academic-CS focused, lower drift to adjacent fields (biology, medicine)
- Direct citationCount + publicationTypes
- Returns abstract as plain text (not inverted index — no reconstruction needed)

API key in env (SEMANTICSCHOLAR_API_KEY) — strongly recommended. Rate limits:
  - With introductory API key: 1 req/sec CUMULATIVE across all SS endpoints
  - Anonymous: ~100 req/5min (effectively ~0.3 req/sec, but throttled in bursts)
The cumulative-across-endpoints constraint means we sleep ≥1.1s between calls
even when authenticated.

I/O:
  python3 -m scripts.search_semanticscholar --queries '["..."]' --window-months 24 --out hits.json
"""
from __future__ import annotations
import argparse
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

API = 'https://api.semanticscholar.org/graph/v1/paper/search'

FIELDS = [
    'paperId',
    'externalIds',
    'title',
    'abstract',
    'venue',
    'year',
    'publicationDate',
    'publicationVenue',
    'publicationTypes',
    'citationCount',
    'openAccessPdf',
    'tldr',
    'authors.name',
]


def normalize_title(t: str) -> str:
    return re.sub(r'\W+', ' ', (t or '').lower()).strip()[:80]


def _format_paper_id(paper: dict) -> str:
    """Choose the most stable external ID for cross-source dedup. Priority: DBLP > arxiv > DOI > S2 paperId."""
    ext = paper.get('externalIds') or {}
    if ext.get('DBLP'):
        return f'dblp:{ext["DBLP"]}'
    if ext.get('ArXiv'):
        return f'arxiv:{ext["ArXiv"]}'
    if ext.get('DOI'):
        return f'doi:{ext["DOI"]}'
    return f'semanticscholar:{paper.get("paperId", "")}'


_KEY_REJECTED = [False]      # a 403 with a key means the key is revoked/expired: fall back to keyless pacing for the rest of the process
_BACKOFF_S = (5, 15, 40, 90)  # keyless S2 is throttled hard; Retry-After is honoured when present


def _get_json(url, headers):
    """One paced GET. A rejected key (403) is dropped for the process and the request retried keyless;
    429 backs off exponentially (Retry-After first) instead of failing the query on the second try.
    Observed: an expired key returned 403 on every query and the keyless fallback was never taken,
    so the whole connector contributed nothing while the pool was audited as if it had run."""
    if _KEY_REJECTED[0]:
        headers = {k: v for k, v in headers.items() if k != 'x-api-key'}
    for attempt in range(len(_BACKOFF_S) + 1):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=45) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 403 and 'x-api-key' in headers:
                print('    semanticscholar: API key rejected (403); falling back to keyless throttled mode for this process', file=sys.stderr)
                _KEY_REJECTED[0] = True
                headers = {k: v for k, v in headers.items() if k != 'x-api-key'}
                time.sleep(3.0)
                continue
            if e.code == 429 and attempt < len(_BACKOFF_S):
                ra = e.headers.get('Retry-After') if e.headers else None
                wait = float(ra) if ra and str(ra).isdigit() else _BACKOFF_S[attempt]
                print(f'    semanticscholar 429, backing off {wait:.0f}s (attempt {attempt + 1}/{len(_BACKOFF_S)})', file=sys.stderr)
                time.sleep(wait)
                continue
            raise
    raise urllib.error.HTTPError(url, 429, 'semanticscholar: still rate-limited after backoff', None, None)


def search(query: str, since_year: int, until_year: int | None = None,
           published_only: bool = False, max_results: int = 50) -> list[dict]:
    """Query Semantic Scholar paper search API. Returns list of normalized hit dicts.

    Date window expressed as year range — SS supports `year=YYYY-YYYY`.
    """
    api_key = os.environ.get('SEMANTICSCHOLAR_API_KEY', '')
    year_filter = f'{since_year}-{until_year}' if until_year else f'{since_year}-'

    params = {
        'query': query,
        'limit': min(max_results, 100),
        'fields': ','.join(FIELDS),
        'year': year_filter,
    }
    if published_only:
        # Restrict to formal venues; SS publicationTypes covers JournalArticle, Conference, Book, etc
        params['publicationTypes'] = 'JournalArticle,Conference'

    url = f'{API}?{urllib.parse.urlencode(params)}'
    headers = {'User-Agent': 'idea-spark/1.0'}
    if api_key:
        headers['x-api-key'] = api_key

    data = _get_json(url, headers)

    out = []
    for paper in data.get('data', [])[:max_results]:
        title = paper.get('title') or ''
        abstract = paper.get('abstract') or ''
        venue = paper.get('venue') or ''
        if not venue:
            pv = paper.get('publicationVenue') or {}
            venue = pv.get('name', '')
        authors = [a.get('name', '') for a in (paper.get('authors') or [])][:6]
        oa = paper.get('openAccessPdf') or {}
        tldr_obj = paper.get('tldr') or {}
        tldr = tldr_obj.get('text', '') if isinstance(tldr_obj, dict) else ''
        ext = paper.get('externalIds') or {}

        out.append({
            'title': title,
            'title_norm': normalize_title(title),
            'abstract': abstract,
            'tldr': tldr,  # SS-exclusive: 1-sentence Allen-AI summary
            'year': paper.get('year'),
            'venue': venue,
            'publication_types': paper.get('publicationTypes') or [],
            'authors': authors,
            'citations': paper.get('citationCount'),
            'source': 'semanticscholar',
            'source_id': paper.get('paperId', ''),
            'paper_id': _format_paper_id(paper),
            'doi': ext.get('DOI', ''),
            'arxiv_id': ext.get('ArXiv', ''),
            'dblp_key': ext.get('DBLP', ''),
            'paper_url': oa.get('url', '') or f'https://www.semanticscholar.org/paper/{paper.get("paperId","")}',
            'published_iso': paper.get('publicationDate', ''),
        })
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--queries', required=True)
    ap.add_argument('--window-months', type=int, default=24, help='Window-max in months')
    ap.add_argument('--window-min-months', type=int, default=0, help='Window-min in months')
    ap.add_argument('--published-only', action='store_true',
                    help='Filter to JournalArticle + Conference (excludes preprints)')
    ap.add_argument('--as-of', default='', help='YYYY-MM-DD: backdate the window reference date (for forward-prediction evals); default = real now')
    ap.add_argument('--max-per-query', type=int, default=50)
    ap.add_argument('--max-results', type=int, default=0,
                    help='Final cap on output (0 = no cap)')
    ap.add_argument('--out', required=True)
    args = ap.parse_args()

    from scripts._time_guard import resolve_now
    queries = json.loads(args.queries)
    now = resolve_now(args.as_of)
    since_year = (now - timedelta(days=30 * args.window_months)).year
    # Upper bound (year granularity): set when excluding recent months OR when backdating
    # (--as-of), else None = up to now. Under backdating the bound is the reference year, so
    # post-as-of papers do not leak in (year granularity means up to Dec of the as-of year).
    until_year = (now - timedelta(days=30 * args.window_min_months)).year \
        if (args.window_min_months > 0 or args.as_of) else None

    per_query = []
    _failed = []
    for q in queries:
        try:
            hits = search(q, since_year, until_year=until_year,
                          published_only=args.published_only, max_results=args.max_per_query)
        except Exception as e:
            print(f'  semanticscholar {q!r} failed: {e}', file=sys.stderr)
            per_query.append([]); _failed.append(f'{q!r}: {e}')
            continue
        if args.as_of:
            # The API filter is year-granular, so under backdating it admits papers up to Dec of
            # the as-of year. Enforce the day-level cutoff client-side (undated records fall back
            # to the year bound already applied).
            cutoff = now.strftime('%Y-%m-%d')
            hits = [h for h in hits if not h.get('published_iso') or h['published_iso'][:10] <= cutoff]
        per_query.append(hits)
        # Rate limit: 1 req/sec cumulative (introductory key tier); anonymous tier ~0.3/sec.
        # Sleep 1.1s with key (safe margin); 3s without (anonymous tier is bursty).
        time.sleep(1.1 if (os.environ.get('SEMANTICSCHOLAR_API_KEY') and not _KEY_REJECTED[0]) else 3.0)

    # Round-robin so every role-differentiated query gets a floor — concatenate-
    # then-truncate made query ORDER the priority and starved later queries. See
    # scripts/_merge.py for the measured evidence.
    from scripts._merge import interleave_by_query
    merged = interleave_by_query(per_query, lambda h: h.get('title_norm'),
                                 args.max_results, queries=queries)
    if len(queries) > 1:
        print(f'  semanticscholar: {sum(len(p) for p in per_query)} hits across '
              f'{len(queries)} queries -> {len(merged)} kept (round-robin)', file=sys.stderr)
    Path(args.out).write_text(json.dumps(merged, ensure_ascii=False, indent=1))
    from scripts.coverage import write_status
    write_status(args.out, len(queries), _failed)
    print(f'wrote {args.out} with {len(merged)} unique papers', file=sys.stderr)


if __name__ == '__main__':
    main()
