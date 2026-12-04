"""Amazon settlement statements -> data/statements/

Runs in the daily GitHub Action after sync.py (separate step, never blocks
the data.json commit). Read-only: it lists Amazon's automatically generated
settlement reports (GET_V2_SETTLEMENT_REPORT_DATA_FLAT_FILE_V2, the same
statement Seller Central offers under Payments > Reports Repository) and
downloads any it has not saved yet.

Writes:
  data/statements/<settlement-id>.txt   the statement exactly as Amazon sends it (tab-separated)
  data/statements/index.json            one summary per statement, newest first, for the Accounting tab

Needs the SP-API app's "Finance and Accounting" role.
"""
import csv
import gzip
import io
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

from sync import get_access_token, MARKETPLACE_ID

API = 'https://sellingpartnerapi-na.amazon.com'
ROOT = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(ROOT, 'data', 'statements')
INDEX_PATH = os.path.join(OUT_DIR, 'index.json')
REPORT_TYPE = 'GET_V2_SETTLEMENT_REPORT_DATA_FLAT_FILE_V2'
KEEP = 26  # about a year of two-week settlements


def call(token, path, params=None, tries=6):
    headers = {'x-amz-access-token': token, 'Accept': 'application/json'}
    r = None
    for attempt in range(tries):
        r = requests.get(API + path, headers=headers, params=params, timeout=30)
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(min(60, 2 ** attempt * 2))
            continue
        if r.status_code == 403:
            raise RuntimeError('HTTP 403 — the SP-API app is probably missing the "Finance and Accounting" '
                               'role (re-authorize and update A1_SPAPI_REFRESH_TOKEN after adding it)')
        r.raise_for_status()
        return r.json()
    r.raise_for_status()


def money(v):
    try:
        return float(str(v).replace(',', '')) if str(v).strip() else 0.0
    except ValueError:
        return 0.0


def bucket(row):
    ttype = (row.get('transaction-type') or '').lower()
    atype = (row.get('amount-type') or '').lower()
    desc = (row.get('amount-description') or '').lower()
    if 'tax' in atype or 'tax' in desc:
        return 'tax'
    if 'refund' in ttype:
        return 'refunds'
    if atype == 'promotion' or 'promotion' in desc:
        return 'promotions'
    if ttype == 'order' and atype == 'itemprice':
        return 'sales'
    if 'fee' in atype or 'fee' in desc or 'commission' in desc or 'fee' in ttype:
        return 'fees'
    return 'other'


def summarize(text):
    rows = list(csv.DictReader(io.StringIO(text), delimiter='\t'))
    if not rows:
        return None
    head = rows[0]
    buckets = {'sales': 0.0, 'fees': 0.0, 'refunds': 0.0, 'promotions': 0.0, 'tax': 0.0, 'other': 0.0}
    lines = {}
    orders = set()
    for r in rows[1:]:
        amt = money(r.get('amount'))
        if not amt:
            continue
        buckets[bucket(r)] += amt
        key = (r.get('transaction-type') or '', r.get('amount-type') or '', r.get('amount-description') or '')
        lines[key] = lines.get(key, 0.0) + amt
        if r.get('order-id'):
            orders.add(r['order-id'])
    total = money(head.get('total-amount'))
    line_sum = sum(buckets.values())
    return {
        'settlement_id': head.get('settlement-id', ''),
        'start': head.get('settlement-start-date', ''),
        'end': head.get('settlement-end-date', ''),
        'deposit_date': head.get('deposit-date', ''),
        'currency': head.get('currency', 'USD'),
        'payout': round(total, 2),
        'buckets': {k: round(v, 2) for k, v in buckets.items()},
        'difference': round(total - line_sum, 2),
        'orders': len(orders),
        'lines': [{'transaction_type': k[0], 'amount_type': k[1], 'description': k[2], 'amount': round(v, 2)}
                  for k, v in sorted(lines.items(), key=lambda kv: kv[1])],
    }


def run():
    os.makedirs(OUT_DIR, exist_ok=True)
    index = {}
    try:
        with open(INDEX_PATH) as f:
            for s in json.load(f).get('statements', []):
                index[s['settlement_id']] = s
    except (OSError, ValueError, KeyError):
        pass

    print('Getting access token...')
    token = get_access_token()
    since = (datetime.now(timezone.utc) - timedelta(days=89)).strftime('%Y-%m-%dT00:00:00Z')
    print('Listing settlement reports...')
    try:
        data = call(token, '/reports/2021-06-30/reports', {
            'reportTypes': REPORT_TYPE, 'processingStatuses': 'DONE',
            'marketplaceIds': MARKETPLACE_ID, 'createdSince': since, 'pageSize': 100})
    except Exception as e:
        print(f'  ✗ Could not list settlement reports: {e}')
        return 1
    reports = data.get('reports', [])
    print(f'  ✓ {len(reports)} settlement reports in the last 90 days')

    new = 0
    for rep in sorted(reports, key=lambda r: r.get('createdTime', ''), reverse=True):
        doc_id = rep.get('reportDocumentId')
        if not doc_id or any(s.get('report_document_id') == doc_id for s in index.values()):
            continue
        try:
            doc = call(token, f'/reports/2021-06-30/documents/{doc_id}')
            raw = requests.get(doc['url'], timeout=60).content
            if (doc.get('compressionAlgorithm') or '').upper() == 'GZIP':
                raw = gzip.decompress(raw)
            try:
                text = raw.decode('utf-8')
            except UnicodeDecodeError:
                text = raw.decode('latin-1')
            summary = summarize(text)
            if not summary or not summary['settlement_id']:
                continue
            fname = f"{summary['settlement_id']}.txt"
            with open(os.path.join(OUT_DIR, fname), 'w', encoding='utf-8', newline='') as f:
                f.write(text)
            summary['file'] = fname
            summary['report_document_id'] = doc_id
            index[summary['settlement_id']] = summary
            new += 1
            time.sleep(1)
        except Exception as e:
            print(f'  ✗ Report {rep.get("reportId")}: {e}')

    statements = sorted(index.values(), key=lambda s: s.get('end', ''), reverse=True)[:KEEP]
    keep_files = {s.get('file') for s in statements}
    for name in os.listdir(OUT_DIR):
        if name.endswith('.txt') and name not in keep_files:
            os.remove(os.path.join(OUT_DIR, name))
    with open(INDEX_PATH, 'w') as f:
        json.dump({'_generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                   'statements': statements}, f, indent=2)
    print(f'✓ data/statements written — {len(statements)} statements ({new} new)')
    return 0


if __name__ == '__main__':
    sys.exit(run())
