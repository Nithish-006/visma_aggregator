"""Merge one registry entry into another, so two projects become one.

Rows point at a project by the TEXT tag "<id> - NAME" (bank, bills, bill
splits, sales, tracker), and the PO documents / ledger tables hold project_id.
Merging DROP into KEEP:

  * retags every row tagged "<drop id> - ..." (and every "<keep id> - ..." row,
    so odd spellings like "12-GHEE" end up canonical) to KEEP's display,
  * moves DROP's PO documents to KEEP. A project holds any number of them and
    its contract baseline is their sum, so nothing is discarded; a moved
    document with no name is named after DROP, so it stays recognisable,
  * moves the ledger rows (variations, cash, third-party) to KEEP,
  * actuals need care: they *replace* a project's whole contract, so DROP's
    actuals moved as they are would wipe out KEEP's POs. With
    --actuals-as-variations they become variation lines on KEEP instead, plus
    one offsetting line that takes DROP's own PO and variations back out --
    so DROP still contributes exactly its measured figure,
  * adds DROP's overhead to KEEP's, optionally renames KEEP (--name) and opens
    it (--open), and deletes the now-empty DROP entry.

Before committing, it checks that KEEP's contract in force afterwards equals
KEEP's plus DROP's before, to the paisa. All in one transaction; every change
goes into an undo CSV.

NOT moved: labour. It comes from the attendance app's Project Salary API,
keyed by project id, so labour booked against DROP's number stays there until
it is re-pointed in the attendance app. Files stay where they are on disk
(projects/<drop id>/...); the moved documents keep pointing at them.

    python scripts/merge_projects.py --prod --keep 655 --drop 666 --actuals-as-variations --open
    python scripts/merge_projects.py --prod --keep 655 --drop 666 --actuals-as-variations --open --apply
    python scripts/merge_projects.py --prod --revert scripts/merge_changes_<keep>_<drop>_<stamp>.csv --apply
"""
import argparse
import csv
import json
import os
import sys
from datetime import datetime
from decimal import Decimal

import pymysql
import pymysql.cursors
from dotenv import dotenv_values

TAG_TABLES = ('axis_transactions', 'kvb_transactions', 'transactions', 'bill_invoices',
              'bill_project_allocations', 'sales_invoices', 'personal_transactions')
DOCS = 'project_pos'
VARIATIONS = 'project_po_variations'
ACTUALS = 'project_po_actuals'
CENT = Decimal('0.01')
UNDO_KINDS = {'keep_before', 'drop_before', 'move', 'retag', 'relabel', 'inserted', 'deleted'}


def connect(env_file):
    cfg = dotenv_values(env_file)
    return pymysql.connect(
        host=cfg['DB_HOST'], port=int(cfg.get('DB_PORT', 3306)),
        user=cfg['DB_USER'], password=cfg['DB_PASSWORD'],
        database=cfg['DB_DATABASE'], charset='utf8mb4',
        cursorclass=pymysql.cursors.DictCursor, autocommit=False,
    )


def tag_rx(pid):
    # "12 - X" / "12-X" / " 12 -X", never "123 - X"
    return rf'^[[:space:]]*{int(pid)}[[:space:]]*-'


def dec(v):
    return Decimal(str(v or 0)).quantize(CENT)


def tables_with_column(cur, column):
    cur.execute("SELECT c.TABLE_NAME FROM information_schema.COLUMNS c "
                "JOIN information_schema.TABLES t USING (TABLE_SCHEMA, TABLE_NAME) "
                "WHERE c.TABLE_SCHEMA = DATABASE() AND c.COLUMN_NAME = %s "
                "AND t.TABLE_TYPE = 'BASE TABLE'", (column,))
    return {r['TABLE_NAME'].lower() for r in cur.fetchall()}


def fk_tables(cur):
    cur.execute("SELECT DISTINCT TABLE_NAME FROM information_schema.KEY_COLUMN_USAGE "
                "WHERE TABLE_SCHEMA = DATABASE() AND REFERENCED_TABLE_NAME = 'projects' "
                "AND REFERENCED_COLUMN_NAME = 'id' AND COLUMN_NAME = 'project_id'")
    return sorted({r['TABLE_NAME'].lower() for r in cur.fetchall()})


def require_doc_schema(cur):
    cur.execute("SELECT COUNT(*) n FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = %s AND COLUMN_NAME IN ('id', 'label')", (DOCS,))
    if cur.fetchone()['n'] < 2:
        sys.exit(f'{DOCS} is still one-PO-per-project. Deploy the multi-document PO change '
                 f'(the app migrates it on boot) before merging.')


def contract(cur, pid):
    """The contract in force for one project, as the app resolves it:
    actuals if any exist, otherwise the PO documents plus variations."""
    out = {}
    for name, table in (('docs', DOCS), ('var', VARIATIONS), ('act', ACTUALS)):
        cols = ('SUM(taxable_value) b, SUM(total_tax) t, SUM(total_value) s' if table == DOCS
                else 'SUM(basic_amount) b, SUM(tax_amount) t, SUM(total_amount) s')
        cur.execute(f"SELECT COUNT(*) n, {cols} FROM `{table}` WHERE project_id = %s", (pid,))
        r = cur.fetchone()
        out[name] = {'n': r['n'], 'taxable': dec(r['b']), 'tax': dec(r['t']), 'total': dec(r['s'])}
    if out['act']['n']:
        final = dict(out['act'])
    else:
        final = {k: out['docs'][k] + out['var'][k] for k in ('taxable', 'tax', 'total')}
    out['final'] = final
    return out


def resolve(cur, ref):
    if str(ref).strip().isdigit():
        cur.execute("SELECT * FROM projects WHERE id = %s", (int(ref),))
        row = cur.fetchone()
        if row:
            return row
        sys.exit(f'No registry entry with id {ref}')
    cur.execute("SELECT * FROM projects WHERE UPPER(TRIM(stem_name)) = UPPER(TRIM(%s))", (ref,))
    rows = cur.fetchall()
    if len(rows) == 1:
        return rows[0]
    cur.execute("SELECT id, stem_name, project_type FROM projects WHERE stem_name LIKE %s",
                (f'%{ref.strip()}%',))
    near = ', '.join(f"{r['id']} - {r['stem_name']} ({r['project_type']})" for r in cur.fetchall())
    sys.exit(f"No single entry named {ref!r}. Similar: {near or 'none'}. Pass the id instead.")


def plan(cur, keep, drop, new_stem, actuals_as_variations):
    problems, notes = [], []
    keep_id, drop_id = keep['id'], drop['id']
    if keep_id == drop_id:
        sys.exit('--keep and --drop are the same entry')
    if keep['project_type'] != drop['project_type']:
        problems.append(f"types differ: keep is {keep['project_type']!r}, "
                        f"drop is {drop['project_type']!r}")
    new_display = f'{keep_id} - {new_stem}'
    if new_stem.upper() != keep['stem_name'].upper():
        cur.execute("SELECT id FROM projects WHERE UPPER(stem_name) = UPPER(%s) AND id NOT IN (%s, %s)",
                    (new_stem, keep_id, drop_id))
        if cur.fetchone():
            problems.append(f'another entry is already named {new_stem!r}')

    present = tables_with_column(cur, 'project')
    retag = []
    for t in TAG_TABLES:
        if t not in present:
            continue
        for pid in (drop_id, keep_id):
            cur.execute(f"SELECT id, project FROM `{t}` WHERE project REGEXP %s ORDER BY id",
                        (tag_rx(pid),))
            retag += [{'table': t, 'id': r['id'], 'old': r['project'], 'from': pid}
                      for r in cur.fetchall() if r['project'] != new_display]
    # Any other table with a project column holding these numbers is not handled.
    for t in sorted(present - set(TAG_TABLES)):
        cur.execute(f"SELECT COUNT(*) n FROM `{t}` WHERE project REGEXP %s OR project REGEXP %s",
                    (tag_rx(drop_id), tag_rx(keep_id)))
        if cur.fetchone()['n']:
            problems.append(f'{t} also tags these projects and is not handled by this script')

    kc, dc = contract(cur, keep_id), contract(cur, drop_id)
    expected = {k: kc['final'][k] + dc['final'][k] for k in ('taxable', 'tax', 'total')}

    # Actuals replace a project's whole contract, so they cannot simply move.
    convert = None
    if kc['act']['n'] and (dc['docs']['n'] or dc['var']['n'] or dc['act']['n']):
        problems.append(f"KEEP {keep_id} has actuals, which would replace DROP's contract outright; "
                        f"merge the other way round or settle KEEP's actuals first")
    if dc['act']['n']:
        if not actuals_as_variations:
            problems.append(f"DROP {drop_id} has {dc['act']['n']} actuals rows, which would replace "
                            f"KEEP's whole contract if moved: pass --actuals-as-variations")
        else:
            cur.execute(f"SELECT * FROM `{ACTUALS}` WHERE project_id = %s ORDER BY id", (drop_id,))
            acts = cur.fetchall()
            sup = {k: dc['docs'][k] + dc['var'][k] for k in ('taxable', 'tax', 'total')}
            convert = {'actuals': acts, 'superseded': sup}

    with_id = tables_with_column(cur, 'id')
    moves, relabel = [], []
    for t in fk_tables(cur):
        if t == ACTUALS and convert:
            continue
        cur.execute(f"SELECT * FROM `{t}` WHERE project_id = %s", (drop_id,))
        rows = cur.fetchall()
        if rows and t not in with_id:
            problems.append(f'{t} has no id column; cannot record its rows for undo')
            continue
        moves += [{'table': t, 'id': r['id']} for r in rows]
        if t == DOCS:
            relabel += [{'id': r['id'], 'old': r.get('label'), 'new': drop['stem_name']}
                        for r in rows if not (r.get('label') or '').strip()]

    overhead = Decimal(keep.get('overhead') or 0) + Decimal(drop.get('overhead') or 0)
    notes.append(f"labour booked under {drop_id} in the attendance app is NOT moved; "
                 f"re-point it there to {keep_id}")
    return {'new_display': new_display, 'retag': retag, 'moves': moves, 'relabel': relabel,
            'convert': convert, 'overhead': overhead, 'problems': problems, 'notes': notes,
            'keep_contract': kc, 'drop_contract': dc, 'expected': expected}


def inr(d):
    return f"{d:,.2f}"


def show(keep, drop, p, args):
    print(f"KEEP {keep['id']} - {keep['stem_name']}   <-   DROP {drop['id']} - {drop['stem_name']}")
    print(f"Result: {p['new_display']}{'  (open)' if args.open else ''}")
    by = {}
    for r in p['retag']:
        by[(r['table'], r['old'])] = by.get((r['table'], r['old']), 0) + 1
    print(f"\n== {len(p['retag'])} tagged row(s) to retag to {p['new_display']!r}")
    for (t, old), n in sorted(by.items()):
        print(f'   {t:<26} {old!r:<34} {n:>5}')
    mv = {}
    for m in p['moves']:
        mv[m['table']] = mv.get(m['table'], 0) + 1
    print(f"\n== rows to move to {keep['id']}: {mv or 'none'}")
    for r in p['relabel']:
        print(f"   PO document {r['id']} will be named {r['new']!r}")
    if p['convert']:
        c = p['convert']
        print(f"\n== {len(c['actuals'])} actuals row(s) of {drop['id']} become variations on {keep['id']}, "
              f"plus one offsetting line of -{inr(c['superseded']['total'])} "
              f"(DROP's PO {inr(p['drop_contract']['docs']['total'])} + variations "
              f"{inr(p['drop_contract']['var']['total'])}, which its actuals replaced)")
    kc, dc = p['keep_contract']['final'], p['drop_contract']['final']
    print(f"\n== contract in force: {inr(kc['total'])} + {inr(dc['total'])} "
          f"= {inr(p['expected']['total'])} expected after the merge")
    print(f"== overhead: {keep.get('overhead') or 0} + {drop.get('overhead') or 0} = {p['overhead']}")
    for n in p['notes']:
        print('   note:', n)
    for msg in p['problems']:
        print('   !!', msg)


def insert_row(cur, table, row):
    cols = [k for k in row if row[k] is not None]
    cur.execute(f"INSERT INTO `{table}` ({', '.join(f'`{c}`' for c in cols)}) VALUES "
                f"({', '.join(['%s'] * len(cols))})", [row[c] for c in cols])
    return cur.lastrowid


def sync_mirror(cur, pid):
    """projects.po_filename/po_path mirror the first document with a file."""
    cur.execute(f"SELECT po_filename, po_path FROM `{DOCS}` WHERE project_id = %s "
                f"AND po_path IS NOT NULL ORDER BY id LIMIT 1", (pid,))
    r = cur.fetchone() or {}
    cur.execute("UPDATE projects SET po_filename = %s, po_path = %s WHERE id = %s",
                (r.get('po_filename'), r.get('po_path'), pid))


def run(args):
    conn = connect('.env.prod' if args.prod else '.env')
    print('==', 'PROD (Railway)' if args.prod else 'LOCAL')
    cur = conn.cursor()
    require_doc_schema(cur)
    keep, drop = resolve(cur, args.keep), resolve(cur, args.drop)
    new_stem = (args.name or keep['stem_name']).strip().upper()
    p = plan(cur, keep, drop, new_stem, args.actuals_as_variations)
    show(keep, drop, p, args)
    if not args.apply:
        print('\nDry run -- nothing written. Re-run with --apply.')
        return
    if p['problems']:
        sys.exit('Refusing to apply while there are problems above.')

    stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    audit = os.path.join('scripts', f"merge_changes_{keep['id']}_{drop['id']}_{stamp}.csv")
    log = [('keep_before', 'projects', keep['id'], json.dumps(keep, default=str), ''),
           ('drop_before', 'projects', drop['id'], json.dumps(drop, default=str), '')]
    keep_id, drop_id = keep['id'], drop['id']
    try:
        cur.execute("SELECT id FROM projects WHERE id IN (%s, %s) FOR UPDATE", (keep_id, drop_id))
        for m in p['moves']:
            cur.execute(f"UPDATE `{m['table']}` SET project_id = %s WHERE id = %s AND project_id = %s",
                        (keep_id, m['id'], drop_id))
            assert cur.rowcount == 1, m
            log.append(('move', m['table'], m['id'], drop_id, keep_id))
        for r in p['relabel']:
            cur.execute(f"UPDATE `{DOCS}` SET label = %s WHERE id = %s", (r['new'], r['id']))
            log.append(('relabel', DOCS, r['id'], r['old'] or '', r['new']))

        c = p['convert']
        if c:
            prefix = drop['stem_name']
            for a in c['actuals']:
                new_id = insert_row(cur, VARIATIONS, {
                    'project_id': keep_id, 'description': f"{prefix} - {a['description'] or ''}".strip(),
                    'quantity': a['quantity'], 'unit': a['unit'], 'rate': a['rate'],
                    'gst_rate': a['gst_rate'], 'basic_amount': a['basic_amount'],
                    'tax_amount': a['tax_amount'], 'total_amount': a['total_amount'],
                    'variation_date': a['actual_date']})
                log.append(('inserted', VARIATIONS, new_id, '', ''))
            sup = c['superseded']
            if sup['total'] or sup['taxable'] or sup['tax']:
                gst = (sup['tax'] / sup['taxable'] * 100).quantize(CENT) if sup['taxable'] else Decimal(0)
                new_id = insert_row(cur, VARIATIONS, {
                    'project_id': keep_id,
                    'description': f"{prefix} - PO replaced by the measured actuals above",
                    'quantity': Decimal('-1'), 'unit': None, 'rate': sup['taxable'], 'gst_rate': gst,
                    'basic_amount': -sup['taxable'], 'tax_amount': -sup['tax'],
                    'total_amount': -sup['total']})
                log.append(('inserted', VARIATIONS, new_id, '', ''))
            for a in c['actuals']:
                cur.execute(f"DELETE FROM `{ACTUALS}` WHERE id = %s AND project_id = %s", (a['id'], drop_id))
                assert cur.rowcount == 1
                log.append(('deleted', ACTUALS, a['id'], json.dumps(a, default=str), ''))

        sets, vals = ['stem_name = %s', 'overhead = %s'], [new_stem, p['overhead']]
        if args.open:
            sets.append('is_inactive = 0')
        if not keep.get('description') and drop.get('description'):
            sets.append('description = %s')
            vals.append(drop['description'])
        # Free the name first: DROP may hold the stem KEEP is being renamed to.
        cur.execute("UPDATE projects SET stem_name = %s WHERE id = %s",
                    (f"{drop['stem_name']} (merged {stamp})", drop_id))
        cur.execute(f"UPDATE projects SET {', '.join(sets)} WHERE id = %s", vals + [keep_id])
        sync_mirror(cur, keep_id)

        for r in p['retag']:
            cur.execute(f"UPDATE `{r['table']}` SET project = %s WHERE id = %s AND project = %s",
                        (p['new_display'], r['id'], r['old']))
            assert cur.rowcount == 1, r
            log.append(('retag', r['table'], r['id'], r['old'], p['new_display']))

        # Nothing may still point at DROP (ON DELETE CASCADE would eat it silently).
        for t in fk_tables(cur):
            cur.execute(f"SELECT COUNT(*) n FROM `{t}` WHERE project_id = %s", (drop_id,))
            assert cur.fetchone()['n'] == 0, f'{t} still holds rows for {drop_id}'
        for t in TAG_TABLES:
            if t in tables_with_column(cur, 'project'):
                cur.execute(f"SELECT COUNT(*) n FROM `{t}` WHERE project REGEXP %s", (tag_rx(drop_id),))
                assert cur.fetchone()['n'] == 0, f'{t} still tags {drop_id}'
        cur.execute("DELETE FROM projects WHERE id = %s", (drop_id,))
        assert cur.rowcount == 1

        after = contract(cur, keep_id)['final']
        for k in ('taxable', 'tax', 'total'):
            assert after[k] == p['expected'][k], \
                f"contract {k} would be {after[k]}, expected {p['expected'][k]} -- rolled back"

        with open(audit, 'w', newline='', encoding='utf-8') as f:
            w = csv.writer(f)
            w.writerow(['kind', 'table', 'id', 'old', 'new'])
            w.writerows(log)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    print(f"\nApplied. {len(p['retag'])} rows retagged, {len(p['moves'])} rows moved, "
          f"entry {drop_id} deleted. Contract in force now {inr(after['total'])}. Undo file: {audit}")


def revert(args):
    conn = connect('.env.prod' if args.prod else '.env')
    cur = conn.cursor()
    with open(args.revert, encoding='utf-8') as f:
        rows = list(csv.DictReader(f))
    unknown = {r['kind'] for r in rows} - UNDO_KINDS
    if unknown:
        sys.exit(f'{args.revert} was written by an older version of this script '
                 f'({", ".join(sorted(unknown))}); revert it by hand.')
    print(f'== reverting {len(rows)} change(s) from {args.revert}')
    if not args.apply:
        print('Dry run -- nothing written. Re-run with --apply.')
        return

    try:
        keep = json.loads(next(r['old'] for r in rows if r['kind'] == 'keep_before'))
        drop = json.loads(next(r['old'] for r in rows if r['kind'] == 'drop_before'))
        # KEEP's old name first: the merged name may be DROP's original one.
        cur.execute("UPDATE projects SET stem_name = %s, overhead = %s, po_filename = %s, "
                    "po_path = %s, description = %s, is_inactive = %s WHERE id = %s",
                    (keep['stem_name'], keep['overhead'], keep['po_filename'], keep['po_path'],
                     keep['description'], keep['is_inactive'], keep['id']))
        insert_row(cur, 'projects', {k: v for k, v in drop.items() if k != 'created_at'})
        for r in rows:
            if r['kind'] == 'inserted':
                cur.execute(f"DELETE FROM `{r['table']}` WHERE id = %s", (int(r['id']),))
            elif r['kind'] == 'deleted':
                insert_row(cur, r['table'], json.loads(r['old']))
            elif r['kind'] == 'move':
                cur.execute(f"UPDATE `{r['table']}` SET project_id = %s WHERE id = %s AND project_id = %s",
                            (int(r['old']), int(r['id']), int(r['new'])))
            elif r['kind'] == 'relabel':
                cur.execute(f"UPDATE `{r['table']}` SET label = %s WHERE id = %s",
                            (r['old'] or None, int(r['id'])))
            elif r['kind'] == 'retag':
                cur.execute(f"UPDATE `{r['table']}` SET project = %s WHERE id = %s AND project = %s",
                            (r['old'], int(r['id']), r['new']))
        sync_mirror(cur, keep['id'])
        sync_mirror(cur, drop['id'])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    print('Reverted.')


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--prod', action='store_true', help='use .env.prod')
    ap.add_argument('--keep', help='entry that survives (id or exact name)')
    ap.add_argument('--drop', help='entry merged in and deleted (id or exact name)')
    ap.add_argument('--name', help="final name for the merged entry (default: KEEP's)")
    ap.add_argument('--open', action='store_true', help='mark the merged entry open')
    ap.add_argument('--actuals-as-variations', action='store_true',
                    help="carry DROP's actuals over as variations (see module doc)")
    ap.add_argument('--apply', action='store_true', help='write (default: preview only)')
    ap.add_argument('--revert', metavar='AUDIT_CSV', help='undo an applied run')
    a = ap.parse_args()
    if a.revert:
        revert(a)
    elif not (a.keep and a.drop):
        ap.error('--keep and --drop are required')
    else:
        run(a)
