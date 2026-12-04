"""Retrieval coverage: which connector jobs actually returned records, per time window.

A throttled connector exits cleanly with `[]`. Before this record existed, a job like that was only
mentioned in a stderr WARNING, `.lit_grounding_mode` still read `real`, and no later phase could tell
that a whole channel (observed: Semantic Scholar's 6-24 month published window) was missing from the
corpus the bottleneck was diagnosed on. This module turns per-job outcomes into one file every later
reader can consult, and decides the grounding mode from it.
"""
from __future__ import annotations

import json
from pathlib import Path

OK, ZERO, FAILED, UNAVAILABLE = 'ok', 'zero', 'failed', 'unavailable'


def record_count(path) -> int:
    """Records in a connector output file; 0 when the file is missing or unreadable."""
    try:
        data = json.loads(Path(path).read_text())
    except Exception:
        return 0
    if isinstance(data, dict):
        data = data.get('results') or data.get('papers') or data.get('hits') or []
    return len(data) if isinstance(data, list) else 0


def write_status(out_path, queries: int, failed: list, **extra) -> None:
    """Connector side: how many of its queries failed, next to its output file. A connector can return
    records while every one of its own queries failed (observed: OpenAlex answered HTTP 400 to all four
    keyword queries and the semantic booster still added 15 papers), so the record count alone hides it."""
    try:
        Path(str(out_path) + '.status.json').write_text(json.dumps(
            {'queries': int(queries), 'failed_queries': len(failed), 'errors': [str(e)[:200] for e in failed[:3]], **extra},
            ensure_ascii=False, indent=1))
    except Exception:
        pass


def read_status(out_path) -> dict:
    try:
        return json.loads(Path(str(out_path) + '.status.json').read_text())
    except Exception:
        return {}


def row(job: str, connector: str, window, status: str, records: int = 0, role: str = 'primary', out_path=None) -> dict:
    r = {'job': job, 'connector': connector, 'window': f'{window[0]}-{window[1]}mo',
         'status': status, 'records': int(records), 'role': role}
    st = read_status(out_path) if out_path else {}
    if st.get('queries'):
        r.update(queries=st['queries'], failed_queries=st.get('failed_queries', 0), errors=st.get('errors', []))
    return r


def summarize(rows: list, phase: str) -> dict:
    """Per-window totals, the jobs that contributed nothing, and the grounding mode.

    `partial`: at least one window that had an enabled job ended with zero records. `real`: every
    window has records, even if some job in it was missing (that job is still listed).
    """
    windows: dict = {}
    for r in rows:
        w = windows.setdefault(r['window'], {'window': r['window'], 'records': 0, 'ok': [], 'missing': []})
        if r['status'] == OK and r['records'] > 0:
            w['records'] += r['records']
            w['ok'].append(r['job'])
            q, fq = r.get('queries', 0), r.get('failed_queries', 0)
            if q and fq:
                # records arrived, but some (or all) of this job's own queries failed: a gap all the same
                w['missing'].append(f"{r['job']} ({fq}/{q} queries failed"
                                    + (f": {r['errors'][0][:80]}" if r.get('errors') else '') + ')')
        else:
            w['missing'].append(f"{r['job']} ({r['status']})")
    # a job that later succeeded as a compensated or fallback re-run is not missing in its window
    for w in windows.values():
        w['missing'] = [m for m in w['missing'] if m.split(' ')[0] not in w['ok'] or 'queries failed' in m]
    empty = [w['window'] for w in windows.values() if w['records'] == 0]
    missing = [f"{w['window']}: {m}" for w in windows.values() for m in w['missing']]
    return {'phase': phase, 'mode': 'partial' if empty else 'real', 'empty_windows': empty,
            'missing_jobs': missing, 'windows': list(windows.values()), 'jobs': rows}


def write(out_dir, name: str, summary: dict) -> None:
    """Write the coverage file and keep `.connectors_degraded` in step with it (merging whatever the
    connector probe already recorded there about skipped connectors)."""
    out_dir = Path(out_dir)
    (out_dir / name).write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    marker = out_dir / '.connectors_degraded'
    try:
        prior = json.loads(marker.read_text()) if marker.exists() else {}
    except Exception:
        prior = {}
    if summary['missing_jobs'] or summary['empty_windows'] or prior.get('skipped'):
        prior.update({'phase': summary['phase'], 'missing_jobs': summary['missing_jobs'],
                      'empty_windows': summary['empty_windows']})
        marker.write_text(json.dumps(prior, ensure_ascii=False, indent=2))


def one_line(summary: dict | None) -> str:
    """The sentence a reader or a later phase sees; empty when coverage was complete."""
    if not summary or not (summary.get('missing_jobs') or summary.get('empty_windows')):
        return ''
    parts = []
    if summary.get('empty_windows'):
        parts.append('no records at all for window(s) ' + ', '.join(summary['empty_windows']))
    if summary.get('missing_jobs'):
        parts.append('channels that returned nothing: ' + '; '.join(summary['missing_jobs']))
    return '; '.join(parts)
