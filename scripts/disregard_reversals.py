"""Tag failed / refunded bank payments "Disregard" and retire their parking entries.

A payment that bounced or was refunded shows on the statement twice: the money
going out and the same money coming back. Neither half is a cost or an income,
but each half was tagged by hand -- some onto a made-up registry "Other" entry
per vendor and, inconsistently, some
onto a real project, where the dead half still counts. This script moves both
halves of every pair found by the 2026-12-09 audit onto ONE tag,
"99 - DISREGARD", registry type 'disregard' (a pickable tag that the registry
page and the summary cards never list). It then deletes the parking entries
that are left empty.

The pairs are listed explicitly in a data file (see DEFAULT_PAIRS_FILE), matched by the bank's own reference
number (REV IMPS-<ref>, NEFT/RETURN/<ref>). Each row is checked against the
date, amounts and tag it had at audit time: a row that changed since is NOT
touched and is reported instead. The expense tracker's copy of each row (same
date, amount and direction, same old tag) gets the same tag.

    python scripts/disregard_reversals.py --prod                 # preview
    python scripts/disregard_reversals.py --prod --apply         # write + audit CSV
    python scripts/disregard_reversals.py --prod --revert CSV --apply

Deploy the code that knows the 'disregard' type BEFORE --apply: older code
reads an unknown type as 'project' and would list DISREGARD as a project.
"""
import argparse
import csv
import json
import os
import sys
from datetime import date, datetime
from decimal import Decimal

import pymysql
import pymysql.cursors
from dotenv import dotenv_values

DISREGARD_ID = 99
DISREGARD_STEM = 'DISREGARD'
DISREGARD_TAG = f'{DISREGARD_ID} - {DISREGARD_STEM}'

# The rows to move live in a data file, not here: they are live bank data
# (payees, amounts), which stays out of git like the audit CSVs. Format:
#   {"retire_ids": [<registry ids to delete once empty>],
#    "pairs": [{"table", "id", "date", "dr", "cr", "expected_tag", "what"}, ...]}
# expected_tag is the registry number the row was tagged with at audit time
# (null = untagged); a row that no longer matches is reported, not touched.
DEFAULT_PAIRS_FILE = os.path.join('scripts', 'disregard_pairs.json')
PAIRS, RETIRE_IDS = [], ()


def load_pairs(path):
    global PAIRS, RETIRE_IDS
    with open(path, encoding='utf-8') as f:
        data = json.load(f)
    PAIRS = [(r['table'], int(r['id']), r['date'], str(r['dr']), str(r['cr']),
              r['expected_tag'], r.get('what', '')) for r in data['pairs']]
    RETIRE_IDS = tuple(int(i) for i in data.get('retire_ids', []))


TAG_TABLES = ('axis_transactions', 'kvb_transactions', 'transactions', 'bill_invoices',
              'bill_project_allocations', 'sales_invoices', 'personal_transactions')
FK_TABLES = ('project_pos', 'project_po_variations', 'project_po_actuals',
             'project_cash_payments', 'project_third_party_payments')
BANK_CODE = {'axis_transactions': 'axis', 'kvb_transactions': 'kvb'}


def connect(env_file):
    cfg = dotenv_values(env_file)
    return pymysql.connect(
        host=cfg['DB_HOST'], port=int(cfg.get('DB_PORT', 3306)),
        user=cfg['DB_USER'], password=cfg['DB_PASSWORD'],
        database=cfg['DB_DATABASE'], charset='utf8mb4',
        cursorclass=pymysql.cursors.DictCursor, autocommit=False,
    )


def tag_rx(pid):
    return rf'^[[:space:]]*{int(pid)}[[:space:]]*-'


def tag_id(value):
    import re
    m = re.match(r'^\s*(\d+)\s*-', value or '')
    return int(m.group(1)) if m else None


def present_tables(cur):
    cur.execute("SELECT TABLE_NAME FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_TYPE = 'BASE TABLE'")
    return {r['TABLE_NAME'].lower() for r in cur.fetchall()}


def plan(cur):
    """Work out every change without writing. Returns (changes, problems, retire)."""
    changes, problems = [], []
    used_tracker = set()
    cur.execute("SELECT id, stem_name, project_type FROM projects WHERE id = %s", (DISREGARD_ID,))
    existing = cur.fetchone()
    if existing and (existing['stem_name'] != DISREGARD_STEM or existing['project_type'] != 'disregard'):
        problems.append(f"registry id {DISREGARD_ID} is already '{existing['stem_name']}' "
                        f"({existing['project_type']})")

    for table, rid, d, dr, cr, want_tag, what in PAIRS:
        cur.execute(f"SELECT id, transaction_date, dr_amount, cr_amount, project FROM `{table}` "
                    f"WHERE id = %s", (rid,))
        row = cur.fetchone()
        if row is None:
            problems.append(f'{table} {rid}: row missing')
            continue
        got = (str(row['transaction_date'])[:10], Decimal(row['dr_amount'] or 0),
               Decimal(row['cr_amount'] or 0))
        if got != (d, Decimal(dr), Decimal(cr)):
            problems.append(f'{table} {rid}: now {got}, audit saw {(d, dr, cr)} -- skipped')
            continue
        cur_tag = (row['project'] or '').strip()
        if cur_tag == DISREGARD_TAG:
            continue  # already done
        if tag_id(cur_tag) != want_tag or (want_tag is None and cur_tag):
            problems.append(f"{table} {rid}: tagged '{cur_tag}' now, audit saw {want_tag} -- skipped")
            continue
        changes.append({'table': table, 'id': rid, 'old': row['project'], 'what': what})

        # The tracker's copy: same date, amount and direction, same old tag.
        is_credit = Decimal(cr) > 0
        amount = Decimal(cr) if is_credit else Decimal(dr)
        if want_tag is None:
            continue
        cur.execute("SELECT id, project FROM personal_transactions "
                    "WHERE transaction_date = %s AND amount = %s AND transaction_type = %s "
                    "AND project REGEXP %s ORDER BY id",
                    (d, amount, 'income' if is_credit else 'expense', tag_rx(want_tag)))
        for t in cur.fetchall():
            if t['id'] in used_tracker:
                continue
            used_tracker.add(t['id'])
            changes.append({'table': 'personal_transactions', 'id': t['id'], 'old': t['project'],
                            'what': f'tracker copy of {table} {rid}'})
            break
    return changes, problems


def leftovers(cur, tables, pid, moving):
    """Rows still tagged/linked to pid once `moving` has been applied."""
    left = []
    moving_keys = {(c['table'], c['id']) for c in moving}
    for t in TAG_TABLES:
        if t not in tables:
            continue
        cur.execute(f"SELECT id FROM `{t}` WHERE project REGEXP %s", (tag_rx(pid),))
        left += [f'{t} {r["id"]}' for r in cur.fetchall() if (t, r['id']) not in moving_keys]
    for t in FK_TABLES:
        if t not in tables:
            continue
        cur.execute(f"SELECT COUNT(*) AS n FROM `{t}` WHERE project_id = %s", (pid,))
        if cur.fetchone()['n']:
            left.append(f'{t} (linked rows)')
    return left


def run(args):
    conn = connect('.env.prod' if args.prod else '.env')
    target = 'PROD (Railway)' if args.prod else 'LOCAL'
    cur = conn.cursor()
    tables = present_tables(cur)
    changes, problems = plan(cur)

    print(f'== {target}: {len(changes)} row(s) to tag {DISREGARD_TAG!r}')
    for c in changes:
        print(f"   {c['table']:<22} {c['id']:>6}  {str(c['old'] or '(untagged)'):<28} {c['what']}")
    retire, keep = [], []
    for pid in RETIRE_IDS:
        cur.execute("SELECT id, stem_name, project_type FROM projects WHERE id = %s", (pid,))
        p = cur.fetchone()
        if p is None:
            continue
        left = leftovers(cur, tables, pid, changes)
        (keep if left else retire).append((p, left))
    print(f'== registry entries to delete: {[f"{p["id"]} - {p["stem_name"]}" for p, _ in retire]}')
    for p, left in keep:
        print(f'   KEEP {p["id"]} - {p["stem_name"]}: still holds {left}')
    for msg in problems:
        print('   !!', msg)

    if not args.apply:
        print('\nDry run -- nothing written. Re-run with --apply.')
        return
    if problems:
        sys.exit('Refusing to apply while there are problems above.')

    stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    audit = os.path.join('scripts', f'disregard_changes_{stamp}.csv')
    try:
        cur.execute("SELECT id FROM projects WHERE id = %s", (DISREGARD_ID,))
        created = cur.fetchone() is None
        if created:
            cur.execute("INSERT INTO projects (id, stem_name, is_project, project_type) "
                        "VALUES (%s, %s, 0, 'disregard')", (DISREGARD_ID, DISREGARD_STEM))
        for c in changes:
            cur.execute(f"UPDATE `{c['table']}` SET project = %s WHERE id = %s",
                        (DISREGARD_TAG, c['id']))
            assert cur.rowcount == 1, c
        deleted = []
        for p, _ in retire:
            cur.execute("SELECT * FROM projects WHERE id = %s", (p['id'],))
            full = cur.fetchone()
            cur.execute("DELETE FROM projects WHERE id = %s", (p['id'],))
            assert cur.rowcount == 1, p
            deleted.append(full)
        with open(audit, 'w', newline='', encoding='utf-8') as f:
            w = csv.writer(f)
            w.writerow(['kind', 'table', 'id', 'old', 'new'])
            if created:
                w.writerow(['created', 'projects', DISREGARD_ID, '', DISREGARD_TAG])
            for c in changes:
                w.writerow(['retag', c['table'], c['id'],
                            '\\N' if c['old'] is None else c['old'], DISREGARD_TAG])
            for full in deleted:
                w.writerow(['deleted', 'projects', full['id'], json.dumps(full, default=str), ''])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    print(f'\nApplied. {len(changes)} rows tagged, {len(deleted)} entries deleted. Undo file: {audit}')


def revert(args):
    conn = connect('.env.prod' if args.prod else '.env')
    cur = conn.cursor()
    with open(args.revert, encoding='utf-8') as f:
        rows = list(csv.DictReader(f))
    print(f'== reverting {len(rows)} change(s) from {args.revert}')
    if not args.apply:
        for r in rows:
            print('  ', r['kind'], r['table'], r['id'])
        print('\nDry run -- nothing written. Re-run with --apply.')
        return
    try:
        for r in rows:
            if r['kind'] == 'deleted':
                full = json.loads(r['old'])
                cols = [k for k in full if full[k] is not None]
                cur.execute(f"INSERT INTO projects ({', '.join(cols)}) VALUES "
                            f"({', '.join(['%s'] * len(cols))})", [full[k] for k in cols])
        for r in rows:
            if r['kind'] == 'retag':
                old = None if r['old'] == '\\N' else r['old']
                cur.execute(f"UPDATE `{r['table']}` SET project = %s WHERE id = %s AND project = %s",
                            (old, int(r['id']), r['new']))
        for r in rows:
            if r['kind'] == 'created':
                cur.execute("DELETE FROM projects WHERE id = %s AND project_type = 'disregard'",
                            (int(r['id']),))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    print('Reverted.')


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--prod', action='store_true', help='use .env.prod')
    ap.add_argument('--apply', action='store_true', help='write (default: preview only)')
    ap.add_argument('--revert', metavar='AUDIT_CSV', help='undo an applied run')
    ap.add_argument('--pairs', default=DEFAULT_PAIRS_FILE, help='the rows to move (JSON)')
    a = ap.parse_args()
    if not a.revert:
        load_pairs(a.pairs)
    revert(a) if a.revert else run(a)
