"""Per-project Excel export for the Project Summary page and registry pop-up.

Both /api/project-summary/export (single selected project) and
/api/projects/<id>/export (registry pop-up) build one workbook per project,
structured like the registry detail pop-up. openpyxl is imported lazily inside
the builders. The legacy multi-project/aggregated report was removed.
"""

import io
import re

import pandas as pd

from flask import request, jsonify, send_file

from config import VALID_BANK_CODES, now_ist
from extensions import db_manager
import salary_api
from helpers.bankdata import get_bank_df
from helpers.dataframe import filter_by_date_range
from helpers.projects import parse_project_selection
from helpers.project_finance import compute_project_finance
from helpers.material_weight import export_bill_kg, WEIGHT_NOTE


def _dmy(value):
    """'2026-10-12' / '2026-10-12 14:03:00' -> '12-10-2026', the app-wide date format."""
    s = str(value or '')[:10]
    m = re.match(r'^(\d{4})-(\d{2})-(\d{2})$', s)
    return f'{m.group(3)}-{m.group(2)}-{m.group(1)}' if m else s


def export_project_summary():
    """Export the selected project's report as the pop-up-structured workbook.

    The Project Summary page only shows its Export button once a single project
    is selected, so an export always targets exactly one project. This resolves
    the canonical selection ("<id> - NAME") to a project id and delegates to
    export_single_project_summary(). There is no multi-project / aggregated
    export — that legacy multi-tab report was removed.
    """
    project = request.args.get('project', None)
    single_id = None
    if project:
        sel_ids, sel_stems = parse_project_selection(project)
        if len(sel_ids) == 1 and not sel_stems:
            single_id = sel_ids[0]
        elif not sel_ids and len(sel_stems) == 1:
            try:
                match = db_manager.find_project_by_stem(sel_stems[0])
            except Exception:
                match = None
            if match:
                single_id = match['id']
    if single_id is None:
        return jsonify({
            'error': 'select_one_project',
            'message': 'Select a single project to export its summary.',
        }), 400
    return export_single_project_summary(single_id)


# ════════════════════════════════════════════════════════════════════════════
# PER-PROJECT EXPORT
#
# One project = one workbook, structured exactly like the registry detail
# pop-up: PO Value → Client Payments → Expenses → Purchase Bills → Sales Bills
# → Labour Payments → Consolidated Summary. The Expenses sheet consolidates the
# category breakdown (with a bar chart), vendor + bank breakdowns, and a
# filterable transactions table.
# ════════════════════════════════════════════════════════════════════════════

# Category buckets — mirror blueprints.projects.api_project_insights so the
# Consolidated Summary's spend composition matches the pop-up's headline.
_LABOUR_CATS = {'LABOUR PAYMENT', 'LABOR PAYMENT', 'LABOUR', 'LABOR'}
_OTHER_EXCLUDE_CATS = {'MATERIAL PURCHASE', 'AMOUNT RECEIVED', 'SALARY AC',
                       'BANK CHARGES', 'DUTIES & TAX'}


def _first_present(*values):
    """First value that isn't None — zero and 0.00 are answers, not absences.

    A plain `a or b` reaches for the fallback whenever the leading value is a
    legitimate zero, which for PO figures means silently reporting a different
    contract than the one asked for.
    """
    for v in values:
        if v is not None:
            return v
    return None


def _make_styles():
    """Build the shared openpyxl style set (lazy import, as elsewhere)."""
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    return {
        'header_font': Font(name='Calibri', bold=True, color='FFFFFF', size=11),
        'header_fill': PatternFill(start_color='2563EB', end_color='2563EB', fill_type='solid'),
        'title_font': Font(name='Calibri', bold=True, size=14, color='1A1A2E'),
        'subtitle_font': Font(name='Calibri', bold=True, size=11, color='4A4A68'),
        'currency_fmt': '#,##0.00',
        'pct_fmt': '0.0%',
        'thin_border': Border(bottom=Side(style='thin', color='E5E7EB')),
        'income_font': Font(name='Calibri', color='059669', bold=True),
        'expense_font': Font(name='Calibri', color='DC2626', bold=True),
        'section_bold': Font(name='Calibri', bold=True, size=11),
        # For the formula spelled out beside a figure — quiet enough not to
        # compete with the number it explains.
        'formula_font': Font(name='Calibri', italic=True, size=9, color='6B7280'),
        'green_amount': Font(name='Calibri', bold=True, color='006100'),
        'red_amount': Font(name='Calibri', bold=True, color='DC2626'),
        'blue_amount': Font(name='Calibri', bold=True, color='2563EB'),
        'green_fill': PatternFill(start_color='C6EFCE', end_color='C6EFCE', fill_type='solid'),
        'block_bg': PatternFill(start_color='FFFDE7', end_color='FFFDE7', fill_type='solid'),
        'project_name_fill': PatternFill(start_color='4472C4', end_color='4472C4', fill_type='solid'),
        'project_name_font': Font(name='Calibri', bold=True, size=14, color='FFFFFF'),
        'separator_fill': PatternFill(start_color='2F2F2F', end_color='2F2F2F', fill_type='solid'),
        # Bank-coloured fonts, mirroring the pop-up's Axis-red / KVB-green badges.
        'bank_axis_font': Font(name='Calibri', bold=True, color='C0392B'),
        'bank_kvb_font': Font(name='Calibri', bold=True, color='1E8449'),
    }


def _write_project_bills_sheet(ws, bills, project_label, sheet_title,
                               party_label, party_key, gstin_key, total_font, st,
                               show_weight=False):
    """Project-grouped bills sheet for a SINGLE project (one project block).

    A trimmed sibling of export_project_summary's write_bills_sheet: same
    auditor layout (project header → per-bill line items → bill totals →
    project total), but for just this project's bills.

    show_weight (purchase bills): print the gross weight (every weight-unit
    line item, converted to kg) at the top of the sheet, each bill's kg on its
    Bill Total row, and the project's kg on the total row —
    helpers/material_weight decides what counts and how it converts.
    """
    from openpyxl.styles import Font, Alignment, PatternFill

    title_font = st['title_font']
    header_font = st['header_font']
    header_fill = st['header_fill']
    currency_fmt = st['currency_fmt']
    thin_border = st['thin_border']
    green_fill = st['green_fill']
    block_bg = st['block_bg']
    project_name_fill = st['project_name_fill']
    project_name_font = st['project_name_font']

    BILL_COLS = 15
    bill_header_labels = [
        'SL.NO', party_label, 'GSTIN', 'INVOICE #', 'DATE',
        'DESCRIPTION', 'HSN/SAC', 'QTY', 'UOM', 'RATE',
        'TAXABLE AMT', 'CGST', 'SGST', 'IGST', 'TOTAL'
    ]

    ws.cell(row=1, column=1, value=sheet_title).font = title_font
    cr = 3
    bill_kgs = [export_bill_kg(b) for b in bills] if show_weight else []
    total_kg = sum(bill_kgs)
    if show_weight:
        # Headline first: the gross tonnage bought for this project, ahead of
        # the bill-by-bill evidence below it.
        # Placed in the already-wide vendor / invoice / date / description
        # columns so auto-width doesn't stretch the narrow SL.NO column.
        ws.cell(row=cr, column=2, value='TOTAL GROSS WEIGHT').font = Font(bold=True, size=12)
        wc = ws.cell(row=cr, column=4, value=total_kg)
        wc.number_format = '#,##0.00" kg"'
        wc.font = Font(bold=True, size=12, color='1A1A2E')
        tc = ws.cell(row=cr, column=5, value=total_kg / 1000)
        tc.number_format = '#,##0.000" MT"'
        tc.font = Font(bold=True, size=12, color='2563EB')
        ws.cell(row=cr, column=6, value=(
            WEIGHT_NOTE + " Split bills count this project's share."
        )).font = st['formula_font']
        cr += 2
    block_start = cr

    # ── PROJECT HEADER (blue fill, white text) ──
    for c in range(1, BILL_COLS + 1):
        ws.cell(row=cr, column=c).fill = project_name_fill
    ws.cell(row=cr, column=1, value=f'PROJECT :  {project_label.upper()}').font = project_name_font
    cr += 2

    # ── COLUMN HEADERS ──
    for ci, lbl in enumerate(bill_header_labels, 1):
        cell = ws.cell(row=cr, column=ci, value=lbl)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center', vertical='center')
    cr += 1

    grand_taxable = grand_cgst = grand_sgst = grand_igst = grand_total = 0
    bill_serial = 0

    for bill in bills:
        bill_serial += 1
        line_items = bill.get('line_items', [])
        b_kg = bill_kgs[bill_serial - 1] if show_weight else 0
        b_taxable = float(bill.get('subtotal', 0) or 0)
        b_cgst = float(bill.get('total_cgst', 0) or 0)
        b_sgst = float(bill.get('total_sgst', 0) or 0)
        b_igst = float(bill.get('total_igst', 0) or 0)
        b_total = float(bill.get('total_amount', 0) or 0)

        if line_items:
            for li_idx, item in enumerate(line_items):
                if li_idx == 0:
                    ws.cell(row=cr, column=1, value=bill_serial)
                    ws.cell(row=cr, column=2, value=bill.get(party_key, ''))
                    ws.cell(row=cr, column=3, value=bill.get(gstin_key, ''))
                    ws.cell(row=cr, column=4, value=bill.get('invoice_number', ''))
                    ws.cell(row=cr, column=5, value=bill.get('invoice_date', ''))
                ws.cell(row=cr, column=6, value=item.get('description', ''))
                ws.cell(row=cr, column=7, value=item.get('hsn_sac_code', ''))
                qty = item.get('quantity', 0)
                if qty:
                    ws.cell(row=cr, column=8, value=qty).number_format = '#,##0.00'
                ws.cell(row=cr, column=9, value=item.get('uom', ''))
                rate = item.get('rate_per_unit', 0)
                if rate:
                    ws.cell(row=cr, column=10, value=rate).number_format = currency_fmt
                taxable = item.get('taxable_value', 0)
                if taxable:
                    ws.cell(row=cr, column=11, value=taxable).number_format = currency_fmt
                if item.get('cgst_amount', 0):
                    ws.cell(row=cr, column=12, value=item['cgst_amount']).number_format = currency_fmt
                if item.get('sgst_amount', 0):
                    ws.cell(row=cr, column=13, value=item['sgst_amount']).number_format = currency_fmt
                if item.get('igst_amount', 0):
                    ws.cell(row=cr, column=14, value=item['igst_amount']).number_format = currency_fmt
                cr += 1
        else:
            ws.cell(row=cr, column=1, value=bill_serial)
            ws.cell(row=cr, column=2, value=bill.get(party_key, ''))
            ws.cell(row=cr, column=3, value=bill.get(gstin_key, ''))
            ws.cell(row=cr, column=4, value=bill.get('invoice_number', ''))
            ws.cell(row=cr, column=5, value=bill.get('invoice_date', ''))
            cr += 1

        # ── Bill Total row ──
        ws.cell(row=cr, column=6, value='Bill Total').font = Font(bold=True)
        for col, val in ((11, b_taxable), (12, b_cgst), (13, b_sgst), (14, b_igst), (15, b_total)):
            cell = ws.cell(row=cr, column=col, value=val)
            cell.font = Font(bold=True)
            cell.number_format = currency_fmt
        if b_kg:
            kc = ws.cell(row=cr, column=8, value=b_kg)
            kc.font = Font(bold=True)
            kc.number_format = '#,##0.00'
            ws.cell(row=cr, column=9, value='KG').font = Font(bold=True)
        for c in range(1, BILL_COLS + 1):
            ws.cell(row=cr, column=c).border = thin_border
        cr += 1

        # ── Split label ──
        # For a bill split across projects, this block shows only THIS project's
        # share. Spell that out so the auditor knows the amounts are partial and
        # where the rest went (the same invoice # appears in the other projects'
        # sheets with their shares).
        if int(bill.get('allocation_count', 1) or 1) > 1:
            pct = float(bill.get('share_ratio', 0) or 0) * 100
            bill_full = float(bill.get('bill_total_amount', 0) or 0)
            others = [str(p) for p in (bill.get('other_projects') or []) if p]
            others_txt = f' — also on: {", ".join(others)}' if others else ''
            note = (f"⑂ SPLIT — this project's share: {pct:.1f}% of "
                    f"₹{bill_full:,.2f}{others_txt}")
            nc = ws.cell(row=cr, column=6, value=note)
            nc.font = Font(italic=True, bold=True, color='B45309')
            for c in range(1, BILL_COLS + 1):
                ws.cell(row=cr, column=c).border = thin_border
            cr += 1

        grand_taxable += b_taxable
        grand_cgst += b_cgst
        grand_sgst += b_sgst
        grand_igst += b_igst
        grand_total += b_total

    # ── PROJECT / GRAND TOTAL (green fill) ──
    for c in range(1, BILL_COLS + 1):
        ws.cell(row=cr, column=c).fill = green_fill
    ws.cell(row=cr, column=1, value=f'PROJECT TOTAL — {project_label.upper()}').font = Font(bold=True)
    for col, val in ((11, grand_taxable), (12, grand_cgst), (13, grand_sgst),
                     (14, grand_igst), (15, grand_total)):
        cell = ws.cell(row=cr, column=col, value=val)
        cell.font = total_font
        cell.number_format = currency_fmt
    if show_weight:
        kc = ws.cell(row=cr, column=8, value=total_kg)
        kc.font = Font(bold=True)
        kc.number_format = '#,##0.00'
        ws.cell(row=cr, column=9, value='KG').font = Font(bold=True)

    # ── Mild-yellow background over the block's content rows (line items + bill
    # totals); the blue project header / column headers and the green project
    # total keep their own fills, matching the prior auditor theme. ──
    blank = PatternFill(fill_type=None)
    for rr in range(block_start, cr + 1):
        for c in range(1, BILL_COLS + 1):
            cell = ws.cell(row=rr, column=c)
            if cell.fill == blank or cell.fill == PatternFill():
                cell.fill = block_bg

    col_widths = {'A': 8, 'B': 28, 'C': 18, 'D': 18, 'E': 16, 'F': 35, 'G': 12,
                  'H': 10, 'I': 8, 'J': 12, 'K': 15, 'L': 12, 'M': 12, 'N': 12, 'O': 15}
    for col_letter, width in col_widths.items():
        ws.column_dimensions[col_letter].width = width


def export_single_project_summary(project_id):
    """Per-project Excel export, structured like the registry detail pop-up.

    Sheets, in pop-up order:
      1. PO Value
      2. Client Payments (KVB bank credits + cash ledger)
      3. Expenses
      4. Purchase Bills
      5. Sales Bills
      6. Labour Payments
      7. Consolidated Summary
    Then the analytical extras, scoped to this project:
      Expense by Category, Vendor Breakdown, Axis Txns, KVB Txns.
    """
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment
    from openpyxl.utils import get_column_letter

    db_manager.ensure_projects_table()
    project = db_manager.get_project(project_id)
    if not project:
        return jsonify({'error': 'not_found'}), 404

    start_date = request.args.get('start_date', None)
    end_date = request.args.get('end_date', None)

    if start_date and end_date:
        date_label = f"Period: {start_date} to {end_date}"
    elif start_date:
        date_label = f"Period: from {start_date}"
    elif end_date:
        date_label = f"Period: up to {end_date}"
    else:
        date_label = ''

    display = project.get('display') or f"{project_id} - {project.get('stem_name', '')}"
    stem_name = project.get('stem_name', '') or display
    # Full PO gist (terms, tax split, payment terms, scope line items) so the
    # PO Value sheet mirrors everything we persist — nothing dropped to a headline.
    try:
        po_gist = db_manager.get_project_po(project_id) or {}
    except Exception as e:
        print(f"[!] Error fetching PO gist for project export: {e}")
        po_gist = {}
    # The joined column already includes agreed variations, so it wins outright.
    # Testing it for falsiness rather than None would hand the baseline back to a
    # contract whose variations happen to cancel its PO out to zero.
    po_value = float(_first_present(project.get('po_total_value'),
                                    po_gist.get('total_value')) or 0)
    # None here means no PO at all, which is not the same as a contract varied
    # down to zero — the receivable rule below turns on that distinction.
    has_po = _first_present(project.get('po_total_value'), po_gist.get('total_value')) is not None
    try:
        variations = db_manager.list_po_ledger(project_id, 'variation')
    except Exception as e:
        print(f"[!] Error fetching PO variations for project export: {e}")
        variations = []
    try:
        actuals = db_manager.list_po_ledger(project_id, 'actual')
    except Exception as e:
        print(f"[!] Error fetching PO actuals for project export: {e}")
        actuals = []
    var_taxable = sum(float(v.get('basic_amount') or 0) for v in variations)
    var_tax = sum(float(v.get('tax_amount') or 0) for v in variations)
    var_total = sum(float(v.get('total_amount') or 0) for v in variations)
    act_taxable = sum(float(a.get('basic_amount') or 0) for a in actuals)
    act_tax = sum(float(a.get('tax_amount') or 0) for a in actuals)
    act_total = sum(float(a.get('total_amount') or 0) for a in actuals)
    has_actuals = bool(actuals)
    # The PO as extracted, before any variation. Read here rather than inside the
    # PO Value sheet: the Consolidated Summary needs it too, and a figure that
    # only exists if some other sheet happened to run first is a trap.
    base_taxable = float(po_gist.get('taxable_value') or 0)
    base_tax = float(po_gist.get('total_tax') or 0)

    st = _make_styles()
    currency_fmt = st['currency_fmt']
    pct_fmt = st['pct_fmt']

    # ── Gather this project's bank transactions across banks ──
    # Keep this in lock-step with the registry-card matching in
    # blueprints/project_summary.py: the "<id> -" prefix is primary, with an
    # exact registry-name fallback so a prefix-less legacy/parser row that shows
    # on the on-screen card is not silently missing from the exported workbook.
    _name_matches = {n for n in (stem_name.strip().lower(), display.strip().lower()) if n}

    def project_mask(df):
        col = 'Project' if 'Project' in df.columns else 'project'
        if col not in df.columns:
            return pd.Series(False, index=df.index)
        s = df[col].astype(str).str.strip()
        mask = s.str.match(rf'^{project_id}\s*-')
        if _name_matches:
            mask = mask | s.str.lower().isin(_name_matches)
        return mask

    combined_rows = []
    for bc in VALID_BANK_CODES:
        df = get_bank_df(bc).copy()
        if df.empty:
            continue
        df = filter_by_date_range(df, start_date, end_date)
        df = df[project_mask(df)]
        if df.empty:
            continue
        df['bank'] = bc
        combined_rows.append(df)
    combined = pd.concat(combined_rows, ignore_index=True) if combined_rows else pd.DataFrame()

    # ── Client payments: KVB credits + cash ledger ──
    kvb_df = combined[combined['bank'] == 'kvb'] if not combined.empty else pd.DataFrame()
    if not kvb_df.empty and 'CR Amount' in kvb_df.columns:
        bank_credits = kvb_df[kvb_df['CR Amount'] > 0].sort_values('date', ascending=False)
    else:
        bank_credits = pd.DataFrame()
    received_bank = float(bank_credits['CR Amount'].sum()) if not bank_credits.empty else 0.0
    cash_payments = db_manager.list_cash_payments(project_id)
    received_cash = sum(float(c.get('amount') or 0) for c in cash_payments)
    received_total = received_bank + received_cash
    # The third-party ledger, both directions: paid on the client's behalf out of
    # that receipt, and received from someone other than the client against this
    # project. Pass-throughs — they move what is in hand, never a cost or a
    # revenue line. See helpers/project_finance.
    third_party_payments = db_manager.list_third_party_payments(project_id)
    third_party_total = sum(float(t.get('amount') or 0) for t in third_party_payments
                            if t.get('direction') != 'in')
    third_party_in_total = sum(float(t.get('amount') or 0) for t in third_party_payments
                               if t.get('direction') == 'in')
    third_party_net = third_party_total - third_party_in_total
    received_net = received_total - third_party_net
    # Whether the ledger touched this project at all, in either direction. Every
    # "net received" wording below turns on this rather than on the out leg
    # alone: with only an incoming entry the net still differs from the gross.
    has_third_party = bool(third_party_total or third_party_in_total)

    # ── Expenses: debit transactions, all banks ──
    expense_df = combined[combined['DR Amount'] > 0] if not combined.empty else pd.DataFrame()
    v_col = 'Client/Vendor' if (not combined.empty and 'Client/Vendor' in combined.columns) else 'client_vendor'

    # ── Bills with line items, filtered to this project ──
    def _belongs(bill):
        proj = str(bill.get('project', '') or '').strip()
        return bool(re.match(rf'^{project_id}\s*-', proj))

    try:
        purchase_bills = [b for b in db_manager.get_bills_with_line_items_for_export(
            start_date=start_date, end_date=end_date) if _belongs(b)]
    except Exception as e:
        print(f"[!] Error fetching purchase bills for project export: {e}")
        purchase_bills = []
    try:
        sales_bills = [b for b in db_manager.get_sales_bills_with_line_items_for_export(
            start_date=start_date, end_date=end_date) if _belongs(b)]
    except Exception as e:
        print(f"[!] Error fetching sales bills for project export: {e}")
        sales_bills = []

    material_total = sum(float(b.get('total_amount') or 0) for b in purchase_bills)
    # Gross weight of the material bought: weight-unit line items in kg,
    # split bills at this project's share.
    material_kg = sum(export_bill_kg(b) for b in purchase_bills)
    material_kg_bills = sum(1 for b in purchase_bills if export_bill_kg(b) > 0)

    # ── Labour from the salary API ──
    try:
        labour_summary = salary_api.get_labour_summary_for_project(
            project_id, project_display=display, start_date=start_date, end_date=end_date)
    except Exception as e:
        print(f"[!] Labour summary error (project {project_id}): {e}")
        labour_summary = {'available': False, 'monthly': [], 'total_cost': 0.0}
    labour_total = float(labour_summary.get('total_cost') or 0)
    try:
        labour_monthly_detail = salary_api.get_monthly_labour_summary(
            start_date=start_date, end_date=end_date, project=display)
    except Exception as e:
        print(f"[!] Labour monthly detail error (project {project_id}): {e}")
        labour_monthly_detail = []

    # ── Other (non-material, non-labour, non-internal) expense ──
    other_expense_total = 0.0
    if not expense_df.empty and 'Category' in expense_df.columns:
        up = expense_df['Category'].astype(str).str.upper().str.strip()
        keep = ~(up.isin(_OTHER_EXCLUDE_CATS) | up.isin(_LABOUR_CATS))
        other_expense_total = float(expense_df[keep]['DR Amount'].sum())

    # ── Value ladder + GST position ──
    # Shared with the registry detail pop-up via helpers/project_finance so the
    # sheet and the pop-up can't drift; this workbook is that pop-up in Excel.
    def _bill_sums(bills):
        return {
            'taxable': sum(float(b.get('subtotal') or 0) for b in bills),
            'gst': sum(float(b.get('total_cgst') or 0) + float(b.get('total_sgst') or 0)
                       + float(b.get('total_igst') or 0) for b in bills),
            'total': sum(float(b.get('total_amount') or 0) for b in bills),
        }

    sales = _bill_sums(sales_bills)
    purchase = _bill_sums(purchase_bills)

    # These lists are date-filtered. Whether the project HAS sales bills is not
    # a question about the period, so ask it unfiltered — otherwise a range that
    # excludes every sales bill would silently fall back to the full PO value
    # and report it against period-scoped costs as a fabricated profit.
    try:
        _, all_sales_summary = db_manager.get_bills_for_canonical_project(
            project_id, kind='sales', limit=1)
        has_sales_bills = all_sales_summary['total_amount'] > 0
    except Exception as e:
        print(f"[!] Error checking sales bills for project {project_id}: {e}")
        has_sales_bills = sales['total'] > 0

    fin = compute_project_finance(
        sales=sales,
        purchase=purchase,
        # The joined columns lead, because they carry the contract actually in
        # force — both ledgers folded in, so the actuals if the work has been
        # measured, else the PO plus variations; po_gist holds only the baseline
        # as extracted, so reading it first would export the contract at its
        # signed value and quietly drop every change since. It stays as the
        # fallback for a project whose gist row exists but never made it into
        # the join.
        po={'taxable': _first_present(project.get('po_taxable_value'), po_gist.get('taxable_value')),
            'gst': _first_present(project.get('po_total_tax'), po_gist.get('total_tax')),
            'total': po_value},
        received_total=received_total,
        third_party_total=third_party_total,
        third_party_in_total=third_party_in_total,
        other_expense_total=other_expense_total,
        labour_total=labour_total,
        overhead=project.get('overhead'),
        has_sales_bills=has_sales_bills,
        has_po=has_po,
    )
    value_basic = fin['value']['basic']
    value_gst = fin['value']['gst']
    value_total = fin['value']['total']
    # Where the value came from. A project with no sales bills falls back to the
    # PO, and the section that prints these figures has to say so — calling the
    # contract "billed" would report invoicing that never happened.
    value_source = fin['value']['source']
    # Which figure the balance is struck against: the contract ('po'), or the
    # billed total when there is no PO to measure by.
    contract_source = fin['contract']['source']
    sales_taxable, sales_gst = sales['taxable'], sales['gst']
    purchase_taxable, purchase_gst = purchase['taxable'], purchase['gst']
    gst_extra = fin['gst']['extra']
    gst_extra_cost = fin['gst']['extra_cost']
    overhead = fin['overhead']
    spend_total = fin['spend_total']
    # The three bottom lines of the Consolidated Summary: one cost total, struck
    # against cash received, the contract, and the invoices raised.
    cash_position = fin['cash_position']
    profit = fin['profit']
    billed_profit = fin['billed_profit']
    contract_total = fin['contract']['total']
    sales_total_value = fin['gst']['sales_total']
    has_sales_bills_flag = fin['has_sales_bills']
    # What the client still owes against the project's value.
    balance = fin['receivable']
    # Sheet 1 reconciles against the PO specifically (it prints PO Value and a
    # "% Received" computed from it), so it keeps its own PO-based balance
    # rather than the value-ladder one.
    # Net, matching helpers/project_finance: money forwarded straight on to a
    # contractor never paid down the PO, so it cannot count towards settling it.
    po_balance = po_value - received_net

    wb = Workbook()
    wb.remove(wb.active)

    def style_header_row(ws, row_num, col_count):
        for col in range(1, col_count + 1):
            cell = ws.cell(row=row_num, column=col)
            cell.font = st['header_font']
            cell.fill = st['header_fill']
            cell.alignment = Alignment(horizontal='center', vertical='center')

    # Banner fills carry long labels in column 1 (project header, project total,
    # column-header band) that Excel spills over empty neighbours — they must not
    # dictate column A's width.
    _BANNER_FILLS = {'4472C4', 'C6EFCE', '2563EB', '2F2F2F'}

    def _is_col1_banner(cell):
        f = cell.fill
        if f is not None and getattr(f, 'patternType', None) == 'solid':
            rgb = (f.fgColor.rgb or '')[-6:].upper()
            return rgb in _BANNER_FILLS
        return False

    def auto_width(ws, cap=50):
        """Expand columns to fit content so the sheet opens fully readable.

        The title row and column-1 banner cells (which spill in Excel) are
        excluded so they don't blow out column A, and any preset column width is
        treated as a floor — auto_width only ever widens, never narrows.
        """
        for col_cells in ws.columns:
            max_len = 0
            col_letter = get_column_letter(col_cells[0].column)
            for cell in col_cells:
                if cell.row == 1:                       # decorative title row
                    continue
                if cell.column == 1 and _is_col1_banner(cell):
                    continue
                try:
                    val = str(cell.value) if cell.value is not None else ''
                    max_len = max(max_len, len(val))
                except Exception:
                    pass
            existing = ws.column_dimensions[col_letter].width or 0
            ws.column_dimensions[col_letter].width = max(existing, min(max_len + 3, cap))

    def kv_row(ws, row, label, value, *, fmt=None, font=None, bold_label=True,
               formula=None):
        lcell = ws.cell(row=row, column=1, value=label)
        if bold_label:
            lcell.font = Font(bold=True)
        vcell = ws.cell(row=row, column=2, value=value)
        if fmt:
            vcell.number_format = fmt
        if font:
            vcell.font = font
        # Column C: how the figure was arrived at, with its actual operands, for
        # rows whose name alone doesn't settle what was subtracted from what.
        if formula:
            ws.cell(row=row, column=3, value=formula).font = st['formula_font']

    def bank_font(bc):
        return st['bank_axis_font'] if bc == 'axis' else st['bank_kvb_font'] if bc == 'kvb' else None

    # ─────────────────────────────────────────────── SHEET 1: PO Value ──
    # Comprehensive PO breakdown: every term we persist (number/date/client,
    # the taxable + tax + total split, amount-in-words, payment terms, the PO
    # document) followed by the full scope line-item table, then the received /
    # balance roll-up. Nothing is collapsed to a single headline value.
    ws = wb.create_sheet('PO Value')
    ws.cell(row=1, column=1, value=f'PO Value — {display}').font = st['title_font']
    pct = (received_net / po_value) if po_value > 0 else 0
    # This sheet reconciles against the PO alone, so its balance and % are both
    # PO-based. The value-ladder balance (which may be sales-bill sourced) is
    # reported on the Consolidated Summary instead — mixing the two here would
    # print a "Balance Due" that contradicts the "% Received" beside it.
    bal_label = 'Excess Received (vs PO)' if po_balance < -0.5 else 'Balance Due (vs PO)'

    r = 3
    ws.cell(row=r, column=1, value='PO TERMS').font = st['subtitle_font']; r += 1
    kv_row(ws, r, 'PO Number', po_gist.get('po_number') or project.get('po_number') or '—'); r += 1
    kv_row(ws, r, 'PO Date', po_gist.get('po_date') or '—'); r += 1
    kv_row(ws, r, 'Client', po_gist.get('client_name') or '—'); r += 1
    kv_row(ws, r, 'Currency', po_gist.get('currency') or 'INR'); r += 1
    po_docs = po_gist.get('documents') or []
    kv_row(ws, r, 'PO Documents' if len(po_docs) > 1 else 'PO Document',
           ', '.join(d.get('label') or d.get('po_filename') or f"Document {i + 1}"
                     for i, d in enumerate(po_docs))
           or project.get('po_filename') or '—'); r += 1
    if po_gist.get('extraction_status'):
        kv_row(ws, r, 'Extraction Status', str(po_gist.get('extraction_status'))); r += 1
    r += 1

    # ── Value split (taxable → tax → total) ──
    # Baseline figures, matching the scope line items printed below and the PO
    # document itself. The two ledgers are shown as their own lines rather than
    # folded silently into these: po_value carries whichever is in force, so
    # printing a ledger-inclusive total over a baseline-only split would give the
    # client a breakdown that contradicts its own arithmetic with nothing on the
    # sheet to explain the gap. Actuals *replace* the PO and its variations
    # (see resolve_contract), so once they exist the revised figure is shown as
    # the superseded rung and the actuals total becomes the headline.
    ws.cell(row=r, column=1, value='VALUE BREAKDOWN').font = st['subtitle_font']; r += 1
    kv_row(ws, r, 'Taxable Value', base_taxable, fmt=currency_fmt); r += 1
    kv_row(ws, r, 'Total Tax', base_tax, fmt=currency_fmt); r += 1
    if variations:
        kv_row(ws, r, 'PO Value (as extracted)', base_taxable + base_tax, fmt=currency_fmt); r += 1
        kv_row(ws, r, f'Variations ({len(variations)})', var_total, fmt=currency_fmt); r += 1
    if has_actuals:
        # The pre-actuals figure, kept for the record and clearly not the total.
        if variations:
            kv_row(ws, r, 'Revised PO Value (superseded)',
                   base_taxable + base_tax + var_total, fmt=currency_fmt); r += 1
        else:
            kv_row(ws, r, 'PO Value (superseded)', base_taxable + base_tax, fmt=currency_fmt); r += 1
        kv_row(ws, r, f'Actuals ({len(actuals)})', act_total, fmt=currency_fmt); r += 1
        kv_row(ws, r, 'Final PO Value (Total)', po_value, fmt=currency_fmt, font=st['blue_amount']); r += 1
    else:
        kv_row(ws, r, 'PO Value (Total)', po_value, fmt=currency_fmt, font=st['blue_amount']); r += 1
    if po_gist.get('amount_in_words'):
        kv_row(ws, r, 'Amount in Words', str(po_gist.get('amount_in_words'))); r += 1
    if po_gist.get('payment_terms'):
        kv_row(ws, r, 'Payment Terms', str(po_gist.get('payment_terms'))); r += 1
    r += 1

    # ── Scope line items (description / qty / unit / rate / amount) ──
    # GST is priced per line only when someone entered it in the PO editor — the
    # extractor reads a document-level tax total — so the pair of GST columns is
    # earned by the data rather than always printed empty.
    line_items = po_gist.get('line_items') or []
    if line_items:
        li_gst = any(it.get('gst_rate') or it.get('tax_amount') for it in line_items)
        ws.cell(row=r, column=1, value=f'SCOPE LINE ITEMS ({len(line_items)})').font = st['subtitle_font']; r += 1
        li_headers = ['SL.NO', 'Description', 'Qty', 'Unit', 'Rate',
                      'Base Value' if li_gst else 'Amount']
        if li_gst:
            li_headers += ['GST %', 'GST Amount']
        for ci, h in enumerate(li_headers, 1):
            ws.cell(row=r, column=ci, value=h)
        style_header_row(ws, r, len(li_headers))
        r += 1
        li_total = 0.0
        li_tax_total = 0.0
        for idx, it in enumerate(line_items, 1):
            ws.cell(row=r, column=1, value=idx)
            ws.cell(row=r, column=2, value=str(it.get('description') or '—'))
            qv = it.get('quantity')
            if qv not in (None, '', 0):
                ws.cell(row=r, column=3, value=float(qv)).number_format = '#,##0.###'
            ws.cell(row=r, column=4, value=str(it.get('unit') or '—'))
            rv = it.get('rate')
            if rv not in (None, '', 0):
                ws.cell(row=r, column=5, value=float(rv)).number_format = currency_fmt
            av = it.get('amount')
            if av not in (None, '', 0):
                amt = float(av)
                ws.cell(row=r, column=6, value=amt).number_format = currency_fmt
                li_total += amt
            if li_gst:
                gr = it.get('gst_rate')
                if gr not in (None, ''):
                    ws.cell(row=r, column=7, value=float(gr) / 100).number_format = '0.##%'
                tv = it.get('tax_amount')
                if tv not in (None, '', 0):
                    tax = float(tv)
                    ws.cell(row=r, column=8, value=tax).number_format = currency_fmt
                    li_tax_total += tax
            r += 1
        ws.cell(row=r, column=2, value='Line Items Total').font = Font(bold=True)
        tc = ws.cell(row=r, column=6, value=li_total)
        tc.font = Font(bold=True)
        tc.number_format = currency_fmt
        if li_gst:
            ttc = ws.cell(row=r, column=8, value=li_tax_total)
            ttc.font = Font(bold=True)
            ttc.number_format = currency_fmt
        r += 2
    else:
        scope_n = po_gist.get('line_item_count')
        if scope_n:
            kv_row(ws, r, 'Scope Items', int(scope_n)); r += 2

    # A ledger line can be outside GST (the GST / N/A choice in the grid, stored
    # as a zero rate). A bare 0.00 in the GST column can't be told from a line
    # nobody has priced yet, so an exempt one says so in the auditor's own word.
    def write_ledger_gst(row_no, entry):
        cell = ws.cell(row=row_no, column=7)
        if float(entry.get('gst_rate') or 0) == 0:
            cell.value = 'N/A'
            cell.alignment = Alignment(horizontal='right')
        else:
            cell.value = float(entry.get('tax_amount') or 0)
            cell.number_format = currency_fmt

    # ── Variations: the agreed changes between the PO and the contract ──
    # The scope items above are the PO as signed; these are what moved since.
    # Without them the sheet shows a total the client can't reconcile to the
    # document, so they are listed in full rather than netted into a figure.
    if variations:
        ws.cell(row=r, column=1, value=f'VARIATIONS ({len(variations)})').font = st['subtitle_font']; r += 1
        v_headers = ['SL.NO', 'Change', 'Weight', 'Unit', 'Rate', 'Basic', 'GST', 'Total']
        for ci, h in enumerate(v_headers, 1):
            ws.cell(row=r, column=ci, value=h)
        style_header_row(ws, r, len(v_headers))
        r += 1
        for idx, v in enumerate(variations, 1):
            ws.cell(row=r, column=1, value=idx)
            ws.cell(row=r, column=2, value=str(v.get('description') or '—'))
            ws.cell(row=r, column=3, value=float(v.get('quantity') or 0)).number_format = '#,##0.###'
            ws.cell(row=r, column=4, value=str(v.get('unit') or '—'))
            ws.cell(row=r, column=5, value=float(v.get('rate') or 0)).number_format = currency_fmt
            for col, key in ((6, 'basic_amount'), (8, 'total_amount')):
                ws.cell(row=r, column=col, value=float(v.get(key) or 0)).number_format = currency_fmt
            write_ledger_gst(r, v)
            r += 1
        ws.cell(row=r, column=2, value='Net Change').font = Font(bold=True)
        nc = ws.cell(row=r, column=8, value=var_total)
        nc.font = Font(bold=True)
        nc.number_format = currency_fmt
        r += 2

    # ── Actuals: the work as finally measured ──
    # These replace the PO and its variations outright — the figure the project
    # actually came to. Listed in full for the same reason as the variations:
    # so the client can reconcile the headline total to the lines behind it.
    if actuals:
        ws.cell(row=r, column=1, value=f'ACTUALS ({len(actuals)})').font = st['subtitle_font']; r += 1
        a_headers = ['SL.NO', 'Item', 'Weight', 'Unit', 'Rate', 'Basic', 'GST', 'Total']
        for ci, h in enumerate(a_headers, 1):
            ws.cell(row=r, column=ci, value=h)
        style_header_row(ws, r, len(a_headers))
        r += 1
        for idx, a in enumerate(actuals, 1):
            ws.cell(row=r, column=1, value=idx)
            ws.cell(row=r, column=2, value=str(a.get('description') or '—'))
            ws.cell(row=r, column=3, value=float(a.get('quantity') or 0)).number_format = '#,##0.###'
            ws.cell(row=r, column=4, value=str(a.get('unit') or '—'))
            ws.cell(row=r, column=5, value=float(a.get('rate') or 0)).number_format = currency_fmt
            for col, key in ((6, 'basic_amount'), (8, 'total_amount')):
                ws.cell(row=r, column=col, value=float(a.get(key) or 0)).number_format = currency_fmt
            write_ledger_gst(r, a)
            r += 1
        ws.cell(row=r, column=2, value='Final PO Value').font = Font(bold=True)
        ac = ws.cell(row=r, column=8, value=act_total)
        ac.font = Font(bold=True)
        ac.number_format = currency_fmt
        r += 2

    # ── Received / balance roll-up ──
    ws.cell(row=r, column=1, value='RECEIVED vs PO').font = st['subtitle_font']; r += 1
    kv_row(ws, r, 'Received — Bank (KVB)', received_bank, fmt=currency_fmt, font=st['income_font']); r += 1
    kv_row(ws, r, 'Received — Cash', received_cash, fmt=currency_fmt, font=st['income_font']); r += 1
    kv_row(ws, r, 'Total Received', received_total, fmt=currency_fmt, font=st['income_font']); r += 1
    # Only the legs that actually happened: on the great majority of projects
    # these rows would be zeroes and a restatement of the line above.
    if third_party_total or third_party_in_total:
        if third_party_total:
            kv_row(ws, r, 'Less: Paid to Third Parties', -third_party_total,
                   fmt=currency_fmt, font=st['red_amount']); r += 1
        if third_party_in_total:
            kv_row(ws, r, 'Add: Received from Third Parties', third_party_in_total,
                   fmt=currency_fmt, font=st['income_font']); r += 1
        kv_row(ws, r, 'Net Received (for VISMA)', received_net,
               fmt=currency_fmt, font=st['income_font']); r += 1
    kv_row(ws, r, bal_label, abs(po_balance), fmt=currency_fmt,
           font=(st['red_amount'] if po_balance > 0.5 else st['green_amount'])); r += 1
    kv_row(ws, r, '% Received', pct, fmt=pct_fmt); r += 1

    # ──────────────────────────────────────── SHEET 2: Client Payments ──
    ws = wb.create_sheet('Client Payments')
    ws.cell(row=1, column=1, value=f'Client Payments — {display}').font = st['title_font']
    # Chips row
    kv_row(ws, 3, 'Bank (KVB)', received_bank, fmt=currency_fmt, font=st['income_font'])
    ws.cell(row=3, column=3, value=f'{len(bank_credits)} credit(s)').font = Font(italic=True, color='6B7280')
    kv_row(ws, 4, 'Cash', received_cash, fmt=currency_fmt, font=st['income_font'])
    ws.cell(row=4, column=3, value=f'{len(cash_payments)} entr{"y" if len(cash_payments) == 1 else "ies"}').font = Font(italic=True, color='6B7280')
    kv_row(ws, 5, 'Total Received', received_total, fmt=currency_fmt, font=st['income_font'])
    # The chip rows are counted rather than pinned, because how many there are
    # depends on which directions this project's third-party ledger actually ran.
    cr = 6
    if third_party_total or third_party_in_total:
        tp_out_rows = [t for t in third_party_payments if t.get('direction') != 'in']
        tp_in_rows = [t for t in third_party_payments if t.get('direction') == 'in']
        if third_party_total:
            kv_row(ws, cr, 'Less: Paid to Third Parties', -third_party_total,
                   fmt=currency_fmt, font=st['red_amount'])
            ws.cell(row=cr, column=3, value=f'{len(tp_out_rows)} payment(s)').font = Font(italic=True, color='6B7280')
            cr += 1
        if third_party_in_total:
            kv_row(ws, cr, 'Add: Received from Third Parties', third_party_in_total,
                   fmt=currency_fmt, font=st['income_font'])
            ws.cell(row=cr, column=3, value=f'{len(tp_in_rows)} receipt(s)').font = Font(italic=True, color='6B7280')
            cr += 1
        kv_row(ws, cr, 'Net Received (for VISMA)', received_net, fmt=currency_fmt, font=st['income_font'])
        cr += 1
    hr = cr + 1
    # Combined history table
    headers = ['Date', 'Source', 'Particulars', 'Vendor', 'Amount']
    for ci, h in enumerate(headers, 1):
        ws.cell(row=hr, column=ci, value=h)
    style_header_row(ws, hr, len(headers))
    pay_entries = []
    for _, row in bank_credits.iterrows():
        desc = ''
        for c in ('Description', 'Transaction Description', 'transaction_description'):
            if c in row and pd.notna(row.get(c)) and str(row.get(c)).strip():
                desc = str(row.get(c)).strip()
                break
        pay_entries.append({
            'date': row['date'].strftime('%d-%m-%Y') if pd.notna(row.get('date')) else '',
            'sort': row['date'] if pd.notna(row.get('date')) else None,
            'source': 'KVB', 'particulars': desc,
            'vendor': str(row.get('Client/Vendor', '') or ''),
            'amount': float(row.get('CR Amount', 0)),
        })
    for c in cash_payments:
        pay_entries.append({
            'date': _dmy(c.get('payment_date') or c.get('created_at')),
            'sort': c.get('payment_date') or c.get('created_at') or '',
            'source': 'Cash', 'particulars': c.get('note') or '',
            'vendor': '', 'amount': float(c.get('amount') or 0),
        })
    # The third-party ledger, listed in the same history and signed by direction
    # so the column foots to what actually reached us rather than to the gross
    # receipt from the client.
    for t in third_party_payments:
        incoming = t.get('direction') == 'in'
        amount = float(t.get('amount') or 0)
        pay_entries.append({
            'date': _dmy(t.get('payment_date') or t.get('created_at')),
            'sort': t.get('payment_date') or t.get('created_at') or '',
            'source': 'Third-Party In' if incoming else 'Third-Party Out',
            'particulars': t.get('purpose') or t.get('note') or '',
            'vendor': t.get('payee') or '',
            'amount': amount if incoming else -amount,
        })
    pay_entries.sort(key=lambda x: str(x['sort'] or ''), reverse=True)
    rr = hr + 1
    for e in pay_entries:
        ws.cell(row=rr, column=1, value=e['date'])
        ws.cell(row=rr, column=2, value=e['source']).font = (
            st['bank_kvb_font'] if e['source'] == 'KVB' else Font(bold=True, color='6B7280'))
        ws.cell(row=rr, column=3, value=e['particulars'])
        ws.cell(row=rr, column=4, value=e['vendor'])
        ac = ws.cell(row=rr, column=5, value=e['amount'])
        ac.number_format = currency_fmt
        ac.font = st['red_amount'] if e['amount'] < 0 else st['income_font']
        rr += 1
    ws.cell(row=rr, column=1, value='TOTAL').font = Font(bold=True)
    tc = ws.cell(row=rr, column=5, value=received_net)
    tc.font = Font(bold=True)
    tc.number_format = currency_fmt
    for col, w in (('A', 13), ('B', 10), ('C', 40), ('D', 24), ('E', 16)):
        ws.column_dimensions[col].width = w

    # ──────────────────────────────────────────────── SHEET 3: Expenses ──
    # Consolidated analytical sheet: total, a category breakdown, vendor + bank
    # breakdowns, and a filterable transactions table (Excel column auto-filter).
    ws = wb.create_sheet('Expenses')
    ws.cell(row=1, column=1, value=f'Expenses — {display}').font = st['title_font']
    if date_label:
        ws.cell(row=2, column=1, value=date_label).font = Font(italic=True, color='6B7280')
    expense_total = float(expense_df['DR Amount'].sum()) if not expense_df.empty else 0.0
    kv_row(ws, 3, 'Total Spent', expense_total, fmt=currency_fmt, font=st['expense_font'])
    ws.cell(row=3, column=3, value=f'{len(expense_df)} transaction(s)').font = Font(italic=True, color='6B7280')

    has_cats = (not expense_df.empty) and ('Category' in expense_df.columns)

    # ── BY CATEGORY ──
    r = 5
    ws.cell(row=r, column=1, value='BY CATEGORY').font = st['subtitle_font']
    r += 1
    for ci, h in enumerate(['Category', 'Amount'], 1):
        ws.cell(row=r, column=ci, value=h)
    style_header_row(ws, r, 2)
    r += 1
    if has_cats:
        cat_grp = expense_df.groupby('Category')['DR Amount'].sum().sort_values(ascending=False)
        for cat, amt in cat_grp.items():
            ws.cell(row=r, column=1, value=str(cat))
            ws.cell(row=r, column=2, value=float(amt)).number_format = currency_fmt
            r += 1
    ws.cell(row=r, column=1, value='TOTAL').font = Font(bold=True)
    tc = ws.cell(row=r, column=2, value=expense_total)
    tc.font = Font(bold=True)
    tc.number_format = currency_fmt
    r += 1

    # ── BY VENDOR ──
    r += 1
    ws.cell(row=r, column=1, value='BY VENDOR').font = st['subtitle_font']
    r += 1
    for ci, h in enumerate(['Vendor', 'Amount'], 1):
        ws.cell(row=r, column=ci, value=h)
    style_header_row(ws, r, 2)
    r += 1
    if not expense_df.empty and v_col in expense_df.columns:
        ven_grp = expense_df.groupby(v_col)['DR Amount'].sum().sort_values(ascending=False)
        for vn, amt in ven_grp.items():
            ws.cell(row=r, column=1, value=str(vn) if str(vn) != 'nan' else 'Unknown')
            ws.cell(row=r, column=2, value=float(amt)).number_format = currency_fmt
            r += 1

    # ── BY BANK ──
    r += 1
    ws.cell(row=r, column=1, value='BY BANK').font = st['subtitle_font']
    r += 1
    for ci, h in enumerate(['Bank', 'Amount'], 1):
        ws.cell(row=r, column=ci, value=h)
    style_header_row(ws, r, 2)
    r += 1
    if not expense_df.empty and 'bank' in expense_df.columns:
        bank_grp = expense_df.groupby('bank')['DR Amount'].sum().sort_values(ascending=False)
        for bcode, amt in bank_grp.items():
            bcell = ws.cell(row=r, column=1, value=str(bcode).upper())
            bf = bank_font(str(bcode))
            if bf:
                bcell.font = bf
            ws.cell(row=r, column=2, value=float(amt)).number_format = currency_fmt
            r += 1

    # ── TRANSACTIONS (filterable) ──
    r += 1
    ws.cell(row=r, column=1, value='TRANSACTIONS').font = st['subtitle_font']
    r += 1
    txn_header_row = r
    headers = ['Date', 'Paid To', 'Category', 'Bank', 'Amount']
    for ci, h in enumerate(headers, 1):
        ws.cell(row=r, column=ci, value=h)
    style_header_row(ws, r, len(headers))
    r += 1
    if not expense_df.empty:
        for _, row in expense_df.sort_values('date', ascending=False).iterrows():
            vend = str(row.get(v_col, '') or '')
            desc = ''
            for c in ('Description', 'Transaction Description', 'transaction_description'):
                if c in row and pd.notna(row.get(c)) and str(row.get(c)).strip():
                    desc = str(row.get(c)).strip()
                    break
            paid_to = vend if vend and vend.lower() not in ('unknown', 'nan', '') else desc
            bcode = str(row.get('bank', '') or '')
            ws.cell(row=r, column=1, value=row['date'].strftime('%d-%m-%Y') if pd.notna(row.get('date')) else '')
            ws.cell(row=r, column=2, value=paid_to)
            ws.cell(row=r, column=3, value=str(row.get('Category', '') or ''))
            bcell = ws.cell(row=r, column=4, value=bcode.upper())
            bf = bank_font(bcode)
            if bf:
                bcell.font = bf
            ac = ws.cell(row=r, column=5, value=float(row.get('DR Amount', 0)))
            ac.number_format = currency_fmt
            ac.font = st['expense_font']
            r += 1
    txn_last_row = r - 1
    # Excel column auto-filter over the transactions table.
    ws.auto_filter.ref = f'A{txn_header_row}:E{max(txn_last_row, txn_header_row)}'

    for col, w in (('A', 14), ('B', 34), ('C', 22), ('D', 10), ('E', 16)):
        ws.column_dimensions[col].width = w

    # ──────────────────────────────────────────── SHEET 4: Purchase Bills ──
    if purchase_bills:
        _write_project_bills_sheet(
            wb.create_sheet('Purchase Bills'), purchase_bills, stem_name,
            sheet_title=f'Purchase Bills — {display}',
            party_label='VENDOR', party_key='vendor_name', gstin_key='vendor_gstin',
            total_font=st['red_amount'], st=st, show_weight=True)
    else:
        ws = wb.create_sheet('Purchase Bills')
        ws.cell(row=1, column=1, value='No purchase bills tagged to this project.')

    # ─────────────────────────────────────────────── SHEET 5: Sales Bills ──
    if sales_bills:
        _write_project_bills_sheet(
            wb.create_sheet('Sales Bills'), sales_bills, stem_name,
            sheet_title=f'Sales Bills — {display}',
            party_label='BUYER', party_key='buyer_name', gstin_key='buyer_gstin',
            total_font=st['green_amount'], st=st)
    else:
        ws = wb.create_sheet('Sales Bills')
        ws.cell(row=1, column=1, value='No sales bills tagged to this project.')

    # ───────────────────────────────────────────── SHEET 6: Labour Payments ──
    ws = wb.create_sheet('Labour Payments')
    ws.cell(row=1, column=1, value=f'Labour Payments — {display}').font = st['title_font']
    if not labour_summary.get('available', False):
        ws.cell(row=3, column=1, value=(
            'Could not reach the attendance app database — labour charges are '
            'unavailable.')).font = Font(italic=True, color='6B7280')
    else:
        # Monthly summary (mirrors the pop-up Labour tab)
        r = 3
        ws.cell(row=r, column=1, value='MONTHLY SUMMARY').font = st['subtitle_font']
        r += 1
        for ci, h in enumerate(['Month', 'Present Days', 'Workers', 'OT Hours', 'Cost'], 1):
            ws.cell(row=r, column=ci, value=h)
        style_header_row(ws, r, 5)
        r += 1
        for m in labour_summary.get('monthly', []):
            ws.cell(row=r, column=1, value=m.get('label', ''))
            ws.cell(row=r, column=2, value=m.get('days', 0))
            ws.cell(row=r, column=3, value=m.get('workers', 0))
            ws.cell(row=r, column=4, value=m.get('ot_hours', 0))
            ws.cell(row=r, column=5, value=float(m.get('cost', 0))).number_format = currency_fmt
            r += 1
        ws.cell(row=r, column=1, value='TOTAL').font = Font(bold=True)
        tc = ws.cell(row=r, column=5, value=labour_total)
        tc.font = st['green_amount']
        tc.number_format = currency_fmt
        r += 2
        # Per-worker detail per month
        labour_currency = currency_fmt
        for month_data in labour_monthly_detail:
            ws.cell(row=r, column=1,
                    value=f"{month_data['month_name'].upper()} — WORKER DETAIL").font = st['subtitle_font']
            r += 1
            wheaders = ['S.No', 'NAME', 'DESIGNATION', 'PRESENT DAYS', 'OT HOURS',
                        'BASE/DAY', 'BASE PAY', 'OT PAY', 'TOTAL SALARY']
            for ci, h in enumerate(wheaders, 1):
                ws.cell(row=r, column=ci, value=h)
            style_header_row(ws, r, len(wheaders))
            r += 1
            sno = 1
            for w in month_data['workers']:
                ws.cell(row=r, column=1, value=sno)
                ws.cell(row=r, column=2, value=w['name'])
                ws.cell(row=r, column=3, value=w['designation'])
                ws.cell(row=r, column=4, value=w['present_days'])
                ws.cell(row=r, column=5, value=w['ot_hours'])
                ws.cell(row=r, column=6, value=w['base_salary_per_day']).number_format = labour_currency
                ws.cell(row=r, column=7, value=w['base_pay']).number_format = labour_currency
                ws.cell(row=r, column=8, value=w['ot_pay']).number_format = labour_currency
                ws.cell(row=r, column=9, value=w['total_salary']).number_format = labour_currency
                sno += 1
                r += 1
            ws.cell(row=r, column=3, value='Month total').font = Font(bold=True)
            tc = ws.cell(row=r, column=9, value=float(month_data.get('total_salary', 0)))
            tc.font = st['green_amount']
            tc.number_format = labour_currency
            r += 2
    for col, w in (('A', 16), ('B', 24), ('C', 16), ('D', 13), ('E', 12),
                   ('F', 12), ('G', 13), ('H', 12), ('I', 14)):
        ws.column_dimensions[col].width = w

    # ──────────────────────────────────────── SHEET 7: Consolidated Summary ──
    ws = wb.create_sheet('Consolidated Summary')
    NUM = 3
    cr = 1
    for c in range(1, NUM + 1):
        ws.cell(row=cr, column=c).fill = st['project_name_fill']
    ws.cell(row=cr, column=1, value=f'PROJECT :  {display.upper()}').font = st['project_name_font']
    cr += 2

    def section(ws, row, text):
        ws.cell(row=row, column=1, value=text).font = st['section_bold']
        for c in range(1, NUM + 1):
            ws.cell(row=row, column=c).fill = st['green_fill']
        return row + 1

    def operand(v):
        """An amount as it appears inside a formula note."""
        return f'{v:,.2f}'

    def signed_font(v):
        return st['green_amount'] if v >= 0 else st['red_amount']

    # Material bought by weight leads the sheet: it's the figure asked for
    # first, and the one that doesn't appear anywhere in the money ladder below.
    cr = section(ws, cr, 'MATERIAL PURCHASED (by weight)')
    kv_row(ws, cr, 'Total Gross Weight (kg)', material_kg, fmt='#,##0.00" kg"',
           font=st['section_bold'],
           formula=(f'weight line items (KG / MT / QTL / GMS, in kg) across {material_kg_bills} of {len(purchase_bills)} '
                    "purchase bills   ·   split bills at this project's share")); cr += 1
    kv_row(ws, cr, 'Total Gross Tonnage (MT)', material_kg / 1000, fmt='#,##0.000" MT"',
           font=st['blue_amount'], formula='kg ÷ 1,000'); cr += 2

    # Laid out like the app's Project value panel, so the sheet and the screen
    # can be read side by side: the PO as signed, the changes agreed since, the
    # work as finally measured, and the contract figure the balance is measured
    # against. Actuals replace the PO and its variations (see resolve_contract),
    # so when they exist the balance turns on the actuals total, not the revised.
    cr = section(ws, cr, 'CONTRACT')
    kv_row(ws, cr, 'Basic Value (as per PO)', base_taxable, fmt=currency_fmt); cr += 1
    kv_row(ws, cr, 'GST (as per PO)', base_tax, fmt=currency_fmt); cr += 1
    kv_row(ws, cr, 'Total (as per PO)', base_taxable + base_tax, fmt=currency_fmt); cr += 1
    if variations:
        kv_row(ws, cr, f'Variations ({len(variations)}) — Basic', var_taxable, fmt=currency_fmt); cr += 1
        kv_row(ws, cr, 'Variations — GST', var_tax, fmt=currency_fmt); cr += 1
        kv_row(ws, cr, 'Variations — Total', var_total, fmt=currency_fmt); cr += 1
    if has_actuals:
        label = 'Revised PO Value (superseded)' if variations else 'PO Value (superseded)'
        kv_row(ws, cr, label, base_taxable + base_tax + var_total, fmt=currency_fmt); cr += 1
        kv_row(ws, cr, f'Actuals ({len(actuals)}) — Basic', act_taxable, fmt=currency_fmt); cr += 1
        kv_row(ws, cr, 'Actuals — GST', act_tax, fmt=currency_fmt); cr += 1
        kv_row(ws, cr, 'Actuals — Total', act_total, fmt=currency_fmt); cr += 1
        kv_row(ws, cr, 'Final PO Value', po_value, fmt=currency_fmt, font=st['blue_amount']); cr += 2
    else:
        kv_row(ws, cr, 'Revised PO Value', po_value, fmt=currency_fmt, font=st['blue_amount']); cr += 2

    cr = section(ws, cr, 'PAYMENTS RECEIVED')
    kv_row(ws, cr, 'Received — Bank (KVB)', received_bank, fmt=currency_fmt, font=st['income_font']); cr += 1
    kv_row(ws, cr, 'Received — Cash', received_cash, fmt=currency_fmt, font=st['income_font']); cr += 1
    kv_row(ws, cr, 'Total Received', received_total, fmt=currency_fmt, font=st['income_font']); cr += 1
    if third_party_total or third_party_in_total:
        tp_out_n = len([t for t in third_party_payments if t.get('direction') != 'in'])
        tp_in_n = len([t for t in third_party_payments if t.get('direction') == 'in'])
        # The net formula names only the legs that ran, so it always reads as the
        # arithmetic actually performed on the rows above it.
        net_formula = f'{operand(received_total)} received'
        if third_party_total:
            kv_row(ws, cr, f'Less: Paid to Third Parties ({tp_out_n})', -third_party_total,
                   fmt=currency_fmt, font=st['red_amount'],
                   formula='paid to others on the client\'s behalf — not our expense'); cr += 1
            net_formula += f' − {operand(third_party_total)} passed on'
        if third_party_in_total:
            kv_row(ws, cr, f'Add: Received from Third Parties ({tp_in_n})', third_party_in_total,
                   fmt=currency_fmt, font=st['income_font'],
                   formula='paid to us by someone other than the client — not extra revenue'); cr += 1
            net_formula += f' + {operand(third_party_in_total)} from third parties'
        kv_row(ws, cr, 'Net Received (for VISMA)', received_net, fmt=currency_fmt,
               font=st['income_font'],
               formula=net_formula + '   ·   what funds this project'); cr += 1
    # Measured against the contract, not the invoices — see helpers/project_finance.
    # Spelled out because this is the row most easily confused with the Net
    # Position below: this one is what the client still owes, that one is what is
    # left after spending what they've already paid.
    kv_row(ws, cr, ('Excess Received' if balance < -0.5 else 'Current Balance'), abs(balance),
           fmt=currency_fmt, font=(st['red_amount'] if balance > 0.5 else st['green_amount']),
           formula=(f'{operand(contract_total)} contract − {operand(received_net)} '
                    + ('net received' if has_third_party else 'received')
                    + '   ·   what the client still owes')); cr += 2

    # What we actually invoiced — reported in its own right, and a different
    # question from the contract the balance below is struck against. With no
    # sales bills there is nothing invoiced and this falls back to the PO, so the
    # heading names its real source rather than reporting the contract as billed.
    VALUE_HEAD = {
        'sales_bills': 'BILLED VALUE  (sales bills)',
        'po': 'PROJECT VALUE  (from the PO — no sales bills tagged)',
        'none': 'PROJECT VALUE  (no sales bills or PO)',
    }
    cr = section(ws, cr, VALUE_HEAD.get(value_source, 'PROJECT VALUE'))
    kv_row(ws, cr, 'Basic Value', value_basic, fmt=currency_fmt); cr += 1
    kv_row(ws, cr, 'GST', value_gst, fmt=currency_fmt); cr += 1
    kv_row(ws, cr, 'Total Value', value_total, fmt=currency_fmt, font=st['blue_amount']); cr += 2

    cr = section(ws, cr, 'GST POSITION')
    kv_row(ws, cr, 'Purchase — Basic', purchase_taxable, fmt=currency_fmt); cr += 1
    kv_row(ws, cr, 'Purchase — GST', purchase_gst, fmt=currency_fmt); cr += 1
    kv_row(ws, cr, 'Sales — Basic', sales_taxable, fmt=currency_fmt); cr += 1
    kv_row(ws, cr, 'Sales — GST', sales_gst, fmt=currency_fmt); cr += 1
    kv_row(ws, cr, ('GST Credit (carried forward)' if gst_extra < -0.5 else 'GST Extra (payable)'),
           abs(gst_extra), fmt=currency_fmt,
           font=(st['green_amount'] if gst_extra < -0.5 else st['red_amount'])); cr += 2

    cr = section(ws, cr, 'SPEND COMPOSITION')
    kv_row(ws, cr, 'Material Purchase (bills)', material_total, fmt=currency_fmt); cr += 1
    kv_row(ws, cr, 'Other Expense', other_expense_total, fmt=currency_fmt); cr += 1
    kv_row(ws, cr, 'Labour Payment', labour_total, fmt=currency_fmt, font=st['blue_amount']); cr += 1
    kv_row(ws, cr, 'GST Payable', gst_extra_cost, fmt=currency_fmt); cr += 1
    kv_row(ws, cr, 'Overhead', overhead, fmt=currency_fmt); cr += 1
    kv_row(ws, cr, 'Total Cost', spend_total, fmt=currency_fmt, font=st['expense_font']); cr += 2

    # Three bottom lines, not one. They share a cost total and differ only in
    # what it is subtracted from — cash received, the contract, or the invoices
    # raised — and that difference is the whole point, so each row carries its
    # own formula with the actual operands in column C. Collapsing them to a
    # single "Balance" is what made the figure ambiguous to read.
    cr = section(ws, cr, 'NET POSITION')
    # Struck against the *net* receipt: money forwarded to a third party never
    # stayed in hand, so counting it here would report cash we no longer hold.
    kv_row(ws, cr,
           ('Net Position (Net Received − Total Cost)' if has_third_party
            else 'Net Position (Received − Total Cost)'), cash_position,
           fmt=currency_fmt, font=signed_font(cash_position),
           formula=f'{operand(received_net)} '
                   f'{"net received" if has_third_party else "received"} '
                   f'− {operand(spend_total)} cost'
                   '   ·   cash in hand against cash spent'); cr += 1

    # The contract, and what the job earns on it. With no PO there is no contract
    # to measure against, so this falls back to the billed total and the label has
    # to name what it actually subtracted from.
    kv_row(ws, cr,
           ('Profit (PO Contract Value − Total Cost)' if contract_source == 'po'
            else 'Profit (Billed Value − Total Cost — no PO)'),
           profit, fmt=currency_fmt, font=signed_font(profit),
           formula=f'{operand(contract_total)} contract − {operand(spend_total)} cost'
                   '   ·   what the job earns, however much is invoiced'); cr += 1

    # Same subtraction against invoices actually raised. Printed as a note rather
    # than a number when nothing has been billed: a bare negative there reads as
    # a loss, when it only means no invoice has gone out yet.
    if has_sales_bills_flag:
        kv_row(ws, cr, 'Billed Profit (Sales Bills Value − Total Cost)', billed_profit,
               fmt=currency_fmt, font=signed_font(billed_profit),
               formula=f'{operand(sales_total_value)} billed − {operand(spend_total)} cost'
                       '   ·   earned on the invoices raised so far'); cr += 1
    else:
        kv_row(ws, cr, 'Billed Profit (Sales Bills Value − Total Cost)',
               'No sales bills tagged', font=st['formula_font'],
               formula='nothing invoiced yet, so there is no billed figure to strike'); cr += 1
    ws.column_dimensions['A'].width = 30
    ws.column_dimensions['B'].width = 22

    # Built last so every figure above is in scope, but it opens the workbook:
    # it's the whole project on one page, and the sheets behind it are the
    # evidence for it. Moving rather than reordering the code keeps the other
    # sheets exactly as they were.
    wb.move_sheet(ws, offset=-(len(wb.worksheets) - 1))

    # Expand every sheet's columns to fit their content so the workbook opens
    # fully readable — no manual column-widening needed. Runs last so it sizes
    # against the final content of every sheet (overrides the per-sheet widths).
    for sheet in wb.worksheets:
        auto_width(sheet, cap=50)

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    safe_stem = re.sub(r'[^A-Za-z0-9_-]+', '_', stem_name).strip('_') or f'project_{project_id}'
    filename = f"Project_{project_id}_{safe_stem}_{now_ist().strftime('%Y%m%d_%H%M%S')}.xlsx"
    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=filename
    )
