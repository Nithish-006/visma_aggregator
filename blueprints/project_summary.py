"""Project Summary: cross-bank consolidated view page + /api/project-summary/*.

The Excel export route lives here too but delegates to
reports.project_summary_export.
"""

import traceback

import pandas as pd

from flask import Blueprint, render_template, request, jsonify

from config import VALID_BANK_CODES, now_ist
from extensions import db_manager
import salary_api
from helpers.formatting import format_indian_number
from helpers.bankdata import get_bank_df
from helpers.dataframe import (
    filter_by_date_range, filter_by_category, filter_by_vendor, robust_filter_by_project,
)
from helpers.projects import (
    build_smart_project_groups, parse_project_selection,
)
from helpers.vendor_aliases import get_vendor_alias_resolver
from helpers.material_recon import is_material_purchase, reconcile_material
# project_summary consumes the projects blueprint's client-payments resolver, so
# the landing cards and the registry answer "what has this project received?"
# from one definition instead of two that drifted.
# One-directional: blueprints.projects never imports project_summary.
from blueprints.projects import _attach_client_payments, _attach_material_weight
from auth import login_required

bp = Blueprint('project_summary', __name__)


@bp.route('/project-summary')
@login_required
def project_summary():
    """Project Summary page - consolidated view across all banks"""
    return render_template('project_summary.html')


def _labour_monthly_for_project(project, start_date, end_date):
    """Per-month labour salary for the open canonical project, from the salary API.

    Returns the salary_api.get_labour_summary_for_project shape. When the
    selection carries no canonical id (free-text / no project), returns a benign
    empty-but-available stub so the UI shows its "no attendance" state, not an error.
    """
    ids, _ = parse_project_selection(project)
    if not ids:
        return {'available': True, 'monthly': [], 'total_cost': 0.0,
                'total_days': 0, 'total_ot_hours': 0.0, 'project_names': []}
    return salary_api.get_labour_summary_for_project(
        ids[0], project_display=project, start_date=start_date, end_date=end_date)


@bp.route('/api/project-summary/combined')
@login_required
def get_project_summary_combined():
    """Get combined transaction data from all banks with filters"""
    start_date = request.args.get('start_date', None)
    end_date = request.args.get('end_date', None)
    project = request.args.get('project', None)
    category = request.args.get('category', None)
    vendor = request.args.get('vendor', None)

    # Labour salary (monthly) for the open project — sourced from the salary API.
    labour_monthly = _labour_monthly_for_project(project, start_date, end_date)

    combined_rows = []

    for bank_code in VALID_BANK_CODES:
        df = get_bank_df(bank_code).copy()
        if df.empty:
            continue

        df = filter_by_date_range(df, start_date, end_date)
        df = robust_filter_by_project(df, project)
        df = filter_by_category(df, category)
        df = filter_by_vendor(df, vendor)

        if df.empty:
            continue

        df['bank'] = bank_code
        combined_rows.append(df)

    if not combined_rows:
        return jsonify({
            'summary': {
                'total_income': 0, 'total_income_formatted': '₹0',
                'total_bank_transfer': 0, 'total_bank_transfer_formatted': '₹0',
                'total_expense': 0, 'total_expense_formatted': '₹0',
                'total_transactions': 0,
            },
            'category_breakdown': [],
            'labour_monthly': labour_monthly,
            'vendor_breakdown': [],
            'transactions': [],
            'bank_transactions': {}
        })

    combined = pd.concat(combined_rows, ignore_index=True)

    # Summary — Income = KVB credits only, Bank Transfer = Axis credits only
    kvb_df = combined[combined['bank'] == 'kvb']
    axis_df = combined[combined['bank'] == 'axis']
    total_income = float(kvb_df['CR Amount'].sum()) if not kvb_df.empty else 0
    total_bank_transfer = float(axis_df['CR Amount'].sum()) if not axis_df.empty else 0
    total_expense = float(combined['DR Amount'].sum())

    summary = {
        'total_income': total_income,
        'total_income_formatted': format_indian_number(total_income),
        'total_bank_transfer': total_bank_transfer,
        'total_bank_transfer_formatted': format_indian_number(total_bank_transfer),
        'total_expense': total_expense,
        'total_expense_formatted': format_indian_number(total_expense),
        'total_transactions': len(combined),
    }

    # Category breakdown (expenses only)
    expense_df = combined[combined['DR Amount'] > 0]
    category_breakdown = []
    if not expense_df.empty:
        cat_totals = expense_df.groupby('Category')['DR Amount'].agg(['sum', 'count']).sort_values('sum', ascending=False)
        total_exp = float(cat_totals['sum'].sum())
        for cat_name, row in cat_totals.iterrows():
            amt = float(row['sum'])
            pct = (amt / total_exp * 100) if total_exp > 0 else 0
            display_cat = "MATERIAL PURCHASE (BANK)" if cat_name == "MATERIAL PURCHASE" else cat_name
            category_breakdown.append({
                'category': cat_name,
                'display_category': display_cat,
                'amount': amt,
                'amount_formatted': format_indian_number(amt),
                'count': int(row['count']),
                'percentage': round(pct, 1)
            })

    # NOTE: the old stem-grouped "project breakdown" was removed. Labour
    # salary is fetched up front via _labour_monthly_for_project() and
    # returned to the page as `labour_monthly` (per-month, for this project).


    # Vendor breakdown (top vendors by expense)
    vendor_col = 'Client/Vendor' if 'Client/Vendor' in combined.columns else 'client_vendor'
    vendor_breakdown = []
    if vendor_col in combined.columns and not expense_df.empty:
        vendor_totals = expense_df.groupby(vendor_col)['DR Amount'].agg(['sum', 'count']).sort_values('sum', ascending=False).head(20)
        total_vendor_exp = float(vendor_totals['sum'].sum())
        for vendor_name, row in vendor_totals.iterrows():
            v_amt = float(row['sum'])
            v_pct = (v_amt / total_vendor_exp * 100) if total_vendor_exp > 0 else 0
            vendor_breakdown.append({
                'vendor': str(vendor_name) if vendor_name and str(vendor_name) != 'nan' else 'Unknown',
                'amount': v_amt,
                'amount_formatted': format_indian_number(v_amt),
                'count': int(row['count']),
                'percentage': round(v_pct, 1)
            })

    # Per-bank transactions (separate lists for side-by-side display)
    bank_transactions = {}
    for bank_code in VALID_BANK_CODES:
        bank_df = combined[combined['bank'] == bank_code]
        if bank_df.empty:
            bank_transactions[bank_code] = []
            continue
        bank_recent = bank_df.sort_values('date', ascending=False).head(50)
        bank_txn_list = []
        for _, row in bank_recent.iterrows():
            bank_txn_list.append({
                'date': row['date'].strftime('%Y-%m-%d') if pd.notna(row['date']) else '',
                'description': str(row.get('Description', row.get('transaction_description', ''))),
                'vendor': str(row.get('Client/Vendor', row.get('client_vendor', 'Unknown'))),
                'category': str(row.get('Category', 'Uncategorized')),
                'dr_amount': float(row.get('DR Amount', 0)),
                'cr_amount': float(row.get('CR Amount', 0)),
                'dr_formatted': format_indian_number(float(row.get('DR Amount', 0))) if float(row.get('DR Amount', 0)) > 0 else '',
                'cr_formatted': format_indian_number(float(row.get('CR Amount', 0))) if float(row.get('CR Amount', 0)) > 0 else '',
                'project': str(row.get('Project', row.get('project', ''))) if pd.notna(row.get('Project', row.get('project', ''))) else '',
                'bank': bank_code
            })
        bank_transactions[bank_code] = bank_txn_list

    # Recent transactions (last 50 for combined table display)
    recent = combined.sort_values('date', ascending=False).head(50)
    transactions_list = []
    for _, row in recent.iterrows():
        transactions_list.append({
            'date': row['date'].strftime('%Y-%m-%d') if pd.notna(row['date']) else '',
            'description': str(row.get('Description', row.get('transaction_description', ''))),
            'vendor': str(row.get('Client/Vendor', row.get('client_vendor', 'Unknown'))),
            'category': str(row.get('Category', 'Uncategorized')),
            'dr_amount': float(row.get('DR Amount', 0)),
            'cr_amount': float(row.get('CR Amount', 0)),
            'dr_formatted': format_indian_number(float(row.get('DR Amount', 0))) if float(row.get('DR Amount', 0)) > 0 else '',
            'cr_formatted': format_indian_number(float(row.get('CR Amount', 0))) if float(row.get('CR Amount', 0)) > 0 else '',
            'project': str(row.get('Project', row.get('project', ''))) if pd.notna(row.get('Project', row.get('project', ''))) else '',
            'bank': row.get('bank', '')
        })

    return jsonify({
        'summary': summary,
        'category_breakdown': category_breakdown,
        'labour_monthly': labour_monthly,
        'vendor_breakdown': vendor_breakdown,
        'transactions': transactions_list,
        'bank_transactions': bank_transactions
    })


@bp.route('/api/project-summary/bank-transactions')
@login_required
def get_project_summary_bank_transactions():
    """Get paginated bank transactions for a specific bank with filters"""
    bank_code = request.args.get('bank_code', 'axis')
    page = int(request.args.get('page', 1))
    per_page = int(request.args.get('per_page', 15))
    start_date = request.args.get('start_date', None)
    end_date = request.args.get('end_date', None)
    project = request.args.get('project', None)
    category = request.args.get('category', None)
    vendor = request.args.get('vendor', None)

    if bank_code not in VALID_BANK_CODES:
        return jsonify({'transactions': [], 'total': 0, 'page': page, 'per_page': per_page, 'total_pages': 0})

    df = get_bank_df(bank_code).copy()
    if df.empty:
        return jsonify({'transactions': [], 'total': 0, 'page': page, 'per_page': per_page, 'total_pages': 0})

    df = filter_by_date_range(df, start_date, end_date)
    df = robust_filter_by_project(df, project)
    df = filter_by_category(df, category)
    df = filter_by_vendor(df, vendor)

    df = df.sort_values('date', ascending=False)
    total = len(df)
    total_pages = (total + per_page - 1) // per_page if total > 0 else 0

    start_idx = (page - 1) * per_page
    end_idx = start_idx + per_page
    page_df = df.iloc[start_idx:end_idx]

    transactions = []
    for _, row in page_df.iterrows():
        dr_amount = float(row.get('DR Amount', 0))
        vendor = str(row.get('Client/Vendor', row.get('client_vendor', 'Unknown')))
        category = str(row.get('Category', 'Uncategorized'))
        project = str(row.get('Project', row.get('project', ''))) if pd.notna(row.get('Project', row.get('project', ''))) else ''
        transactions.append({
            'date': row['date'].strftime('%Y-%m-%d') if pd.notna(row['date']) else '',
            'description': str(row.get('Description', row.get('transaction_description', ''))),
            'vendor': vendor,
            'category': category,
            'dr_amount': dr_amount,
            'cr_amount': float(row.get('CR Amount', 0)),
            'dr_formatted': format_indian_number(dr_amount) if dr_amount > 0 else '',
            'cr_formatted': format_indian_number(float(row.get('CR Amount', 0))) if float(row.get('CR Amount', 0)) > 0 else '',
            'project': project,
        })

    return jsonify({
        'transactions': transactions,
        'total': total,
        'page': page,
        'per_page': per_page,
        'total_pages': total_pages
    })


@bp.route('/api/project-summary/vendors')
@login_required
def get_project_summary_vendors():
    """Get paginated vendor breakdown across all banks with filters"""
    page = int(request.args.get('page', 1))
    per_page = int(request.args.get('per_page', 15))
    start_date = request.args.get('start_date', None)
    end_date = request.args.get('end_date', None)
    project = request.args.get('project', None)
    category = request.args.get('category', None)
    vendor = request.args.get('vendor', None)

    combined_rows = []
    for bank_code in VALID_BANK_CODES:
        df = get_bank_df(bank_code).copy()
        if df.empty:
            continue
        df = filter_by_date_range(df, start_date, end_date)
        df = robust_filter_by_project(df, project)
        df = filter_by_category(df, category)
        df = filter_by_vendor(df, vendor)
        if not df.empty:
            combined_rows.append(df)

    if not combined_rows:
        return jsonify({'vendors': [], 'total': 0, 'page': page, 'per_page': per_page, 'total_pages': 0})

    combined = pd.concat(combined_rows, ignore_index=True)
    expense_df = combined[combined['DR Amount'] > 0]

    if expense_df.empty:
        return jsonify({'vendors': [], 'total': 0, 'page': page, 'per_page': per_page, 'total_pages': 0})

    vendor_col = 'Client/Vendor' if 'Client/Vendor' in expense_df.columns else 'client_vendor'
    vendor_totals = expense_df.groupby(vendor_col)['DR Amount'].agg(['sum', 'count']).sort_values('sum', ascending=False)
    total_exp = float(vendor_totals['sum'].sum())

    total = len(vendor_totals)
    total_pages = (total + per_page - 1) // per_page if total > 0 else 0

    start_idx = (page - 1) * per_page
    end_idx = start_idx + per_page
    page_vendors = vendor_totals.iloc[start_idx:end_idx]

    vendors = []
    for vendor_name, row in page_vendors.iterrows():
        v_amt = float(row['sum'])
        v_pct = (v_amt / total_exp * 100) if total_exp > 0 else 0
        vendors.append({
            'vendor': str(vendor_name) if vendor_name and str(vendor_name) != 'nan' else 'Unknown',
            'amount': v_amt,
            'amount_formatted': format_indian_number(v_amt),
            'count': int(row['count']),
            'percentage': round(v_pct, 1)
        })

    return jsonify({
        'vendors': vendors,
        'total': total,
        'page': page,
        'per_page': per_page,
        'total_pages': total_pages
    })


@bp.route('/api/project-summary/project-cards')
@login_required
def get_project_summary_project_cards():
    """Registry-fed landing cards for the project-summary page.

    One card per canonical registry entry. Bank totals are matched by the
    "<id> -" project tag, with an exact registry-name fallback for rows that
    lack the prefix (see below). No stem fuzz, so free-text variants are still
    kept apart. Expense = debits across banks.

    The card's headline KPIs are the registry's: PO Value, Received, Balance
    (plus Net where the third-party ledger has been used). They are struck from
    the same fields the registry card uses, so the two pages cannot disagree.

    Income is *not* computed here. It is the same "client payments received"
    figure the registry shows — KVB credits plus the manual cash ledger — taken
    from _attach_client_payments so the two pages can't disagree about what a
    project has been paid. This card used to sum credits across every bank and
    ignore cash, which made it quietly differ from the registry on both counts.
    `income_net` applies the third-party ledger to that: less what was passed
    straight on to a third party, plus what a third party paid us directly. See
    helpers/project_finance for why those move cash in hand and nothing else.
    """
    db_manager.ensure_projects_table()
    registry = _attach_material_weight(_attach_client_payments(db_manager.list_projects()))

    # Exact-name fallback for the id-prefix match below. A row tagged with a bare
    # project name and no "<id> -" prefix (legacy data, or a tag the statement
    # parser assigned) would otherwise be silently dropped from every card. We
    # rescue it only on an EXACT match to a registry stem or display name — never
    # a fuzzy stem — so unrelated free-text variants are still kept apart.
    name_to_id = {}
    for p in registry:
        name_to_id[str(p['stem_name']).strip().lower()] = p['id']
        name_to_id[str(p['display']).strip().lower()] = p['id']

    totals = {}  # project id -> {'expense', 'count'}
    for bank_code in VALID_BANK_CODES:
        df = get_bank_df(bank_code)
        if df.empty:
            continue
        col = 'Project' if 'Project' in df.columns else 'project'
        if col not in df.columns:
            continue
        raw = df[col].astype(str).str.strip()
        # Primary: the canonical "<id> -" tag prefix.
        pid = pd.to_numeric(raw.str.extract(r'^(\d+)\s*-', expand=False), errors='coerce')
        # Fallback: rows without the prefix whose value exactly names a project.
        missing = pid.isna()
        if missing.any():
            pid.loc[missing] = raw[missing].str.lower().map(name_to_id)
        sub = df[pid.notna()]
        if sub.empty:
            continue
        grouped = sub.groupby(pid[pid.notna()].astype(int)).agg(
            expense=('DR Amount', 'sum'),
            count=('DR Amount', 'size'),
        )
        for pid, row in grouped.iterrows():
            t = totals.setdefault(int(pid), {'expense': 0.0, 'count': 0})
            t['expense'] += float(row['expense'])
            t['count'] += int(row['count'])

    cards = []
    for p in registry:
        if p.get('project_type') == 'disregard':
            continue  # a tag for failed payments, not a project
        t = totals.get(p['id'], {'expense': 0.0, 'count': 0})
        income = float(p.get('received_total') or 0)
        third_party = float(p.get('third_party_total') or 0)
        third_party_in = float(p.get('third_party_in_total') or 0)
        income_net = float(p.get('received_net') or 0)
        # The contract in force — the PO as varied, or the actuals once they
        # replace it (_decorate_project_row settles that). Carried so this card
        # can show the registry's own three KPIs (PO Value / Received /
        # Balance) rather than a second, differently-worded set: the two pages
        # list the same projects side by side and any divergence in the
        # headline figures reads as one of them being wrong.
        po_value = p.get('po_total_value')
        cards.append({
            'id': p['id'],
            'stem_name': p['stem_name'],
            'display': p['display'],
            'project_type': p.get('project_type', 'project'),
            'is_inactive': bool(p.get('is_inactive', False)),
            'po_total_value': None if po_value is None else float(po_value),
            'po_extraction_status': p.get('po_extraction_status'),
            'income': income,
            'income_formatted': format_indian_number(income),
            'third_party_total': third_party,
            'third_party_formatted': format_indian_number(third_party),
            'third_party_in_total': third_party_in,
            'third_party_in_formatted': format_indian_number(third_party_in),
            'income_net': income_net,
            'income_net_formatted': format_indian_number(income_net),
            'expense': t['expense'],
            'expense_formatted': format_indian_number(t['expense']),
            'txn_count': t['count'],
            # Gross weight of purchased material, kg (see _attach_material_weight).
            'material_kg': float(p.get('material_kg') or 0),
        })
    return jsonify({'projects': cards})


@bp.route('/api/project-summary/projects')
@login_required
def get_project_summary_projects():
    """Get list of unique projects, categories, and vendors across all banks"""
    all_projects = set()
    all_categories = set()
    all_vendors = set()

    for bank_code in VALID_BANK_CODES:
        df = get_bank_df(bank_code)
        if df.empty:
            continue

        project_col = 'Project' if 'Project' in df.columns else 'project'
        if project_col in df.columns:
            raw_names = [str(p) for p in df[project_col].dropna().unique()
                         if str(p).strip() and str(p).lower() != 'nan']
            stem_groups = build_smart_project_groups(raw_names, [])
            all_projects.update(stem.upper() for stem in stem_groups.keys())

        if 'Category' in df.columns:
            cats = df['Category'].dropna().unique()
            all_categories.update([str(c) for c in cats if str(c) != 'nan'])

        vendor_col = 'Client/Vendor' if 'Client/Vendor' in df.columns else 'client_vendor'
        if vendor_col in df.columns:
            vendors = df[vendor_col].dropna().unique()
            all_vendors.update([str(v) for v in vendors if str(v) != 'nan' and str(v) != 'Unknown'])

    return jsonify({
        'projects': sorted(list(all_projects)),
        'categories': sorted(list(all_categories)),
        'vendors': sorted(list(all_vendors))
    })


@bp.route('/api/project-summary/filter-options')
@login_required
def get_project_summary_filter_options():
    """Get dynamic filter options constrained by current filters (exclude-field pattern)"""
    start_date = request.args.get('start_date', None)
    end_date = request.args.get('end_date', None)
    project = request.args.get('project', None)
    category = request.args.get('category', None)
    vendor = request.args.get('vendor', None)

    def get_filtered_df(exclude_field):
        """Get combined df across all banks, applying all filters except the excluded one"""
        rows = []
        for bank_code in VALID_BANK_CODES:
            df = get_bank_df(bank_code).copy()
            if df.empty:
                continue
            df = filter_by_date_range(df, start_date, end_date)
            if exclude_field != 'project':
                df = robust_filter_by_project(df, project)
            if exclude_field != 'category':
                df = filter_by_category(df, category)
            if exclude_field != 'vendor':
                df = filter_by_vendor(df, vendor)
            if not df.empty:
                rows.append(df)
        if not rows:
            return pd.DataFrame()
        return pd.concat(rows, ignore_index=True)

    # Projects: filtered by date, category, vendor (not project itself)
    # Return only cleaned stem-grouped project names (same as project breakdown)
    proj_df = get_filtered_df('project')
    all_projects = set()
    if not proj_df.empty:
        project_col = 'Project' if 'Project' in proj_df.columns else 'project'
        if project_col in proj_df.columns:
            raw_names = [str(p) for p in proj_df[project_col].dropna().unique()
                         if str(p).strip() and str(p).lower() != 'nan']
            stem_groups = build_smart_project_groups(raw_names, [])
            all_projects = {stem.upper() for stem in stem_groups.keys()}

    # Categories: filtered by date, project, vendor (not category itself)
    cat_df = get_filtered_df('category')
    all_categories = set()
    if not cat_df.empty:
        if 'Category' in cat_df.columns:
            vals = cat_df['Category'].dropna().unique()
            all_categories.update([str(c) for c in vals if str(c) != 'nan'])

    # Vendors: filtered by date, project, category (not vendor itself)
    vend_df = get_filtered_df('vendor')
    all_vendors = set()
    if not vend_df.empty:
        vendor_col = 'Client/Vendor' if 'Client/Vendor' in vend_df.columns else 'client_vendor'
        if vendor_col in vend_df.columns:
            vals = vend_df[vendor_col].dropna().unique()
            all_vendors.update([str(v) for v in vals if str(v) != 'nan' and str(v) != 'Unknown'])

    return jsonify({
        'projects': sorted(list(all_projects)),
        'categories': sorted(list(all_categories)),
        'vendors': sorted(list(all_vendors))
    })


@bp.route('/api/project-summary/bills')
@login_required
def get_project_summary_bills():
    """Get bills for project summary with filters and pagination"""
    start_date = request.args.get('start_date', None)
    end_date = request.args.get('end_date', None)
    project = request.args.get('project', None)
    vendor = request.args.get('vendor', None)
    page = int(request.args.get('page', 1))
    per_page = int(request.args.get('per_page', 15))

    try:
        bills, total, summary = db_manager.get_bills_for_project_summary(
            start_date=start_date,
            end_date=end_date,
            project=project,
            vendor=vendor,
            page=page,
            per_page=per_page
        )
        return jsonify({
            'bills': bills,
            'total': total,
            'page': page,
            'per_page': per_page,
            'total_pages': (total + per_page - 1) // per_page if total > 0 else 0,
            'summary': summary
        })
    except Exception as e:
        print(f"[!] Bills fetch error: {e}")
        return jsonify({
            'bills': [],
            'total': 0,
            'page': page,
            'per_page': per_page,
            'total_pages': 0,
            'summary': {'total_amount': 0, 'total_gst': 0}
        })


@bp.route('/api/project-summary/sales-bills')
@login_required
def get_project_summary_sales_bills():
    """Get sales bills for project summary with filters and pagination"""
    start_date = request.args.get('start_date', None)
    end_date = request.args.get('end_date', None)
    project = request.args.get('project', None)
    vendor = request.args.get('vendor', None)
    page = int(request.args.get('page', 1))
    per_page = int(request.args.get('per_page', 15))

    try:
        bills, total, summary = db_manager.get_sales_bills_for_project_summary(
            start_date=start_date,
            end_date=end_date,
            project=project,
            vendor=vendor,
            page=page,
            per_page=per_page
        )
        return jsonify({
            'bills': bills,
            'total': total,
            'page': page,
            'per_page': per_page,
            'total_pages': (total + per_page - 1) // per_page if total > 0 else 0,
            'summary': summary
        })
    except Exception as e:
        print(f"[!] Sales bills fetch error: {e}")
        return jsonify({
            'bills': [],
            'total': 0,
            'page': page,
            'per_page': per_page,
            'total_pages': 0,
            'summary': {'total_amount': 0, 'total_gst': 0}
        })


# Fetch cap for the reconciliation's bill rows. Well above any real project's
# bill count; if a project ever hits it the response says so rather than
# quietly reconciling a subset.
_RECON_BILL_LIMIT = 2000


@bp.route('/api/project-summary/material-reconciliation')
@login_required
def get_project_summary_material_reconciliation():
    """Purchase bills vs bank MATERIAL PURCHASE debits, per supplier.

    Whole-project by design — the filter bar deliberately does not reach it.
    Pairing one month of payments with every bill on the project would invent
    conflicts out of ordinary part-payment timing, which is the same mistake
    the old period-scoped KPI tiles made against the whole-contract PO value.

    Needs a canonical "<id> - NAME" project: both sides are joined by registry
    id, so a free-text selection has nothing to reconcile on and gets
    ``available: false`` rather than a misleading empty-but-clean panel.
    """
    project = request.args.get('project', None)
    ids, _ = parse_project_selection(project)
    if not ids:
        return jsonify({
            'available': False,
            'reason': 'Reconciliation needs a project from the registry.',
        })
    project_id = ids[0]

    try:
        bill_rows, bill_summary = db_manager.get_bills_for_canonical_project(
            project_id, 'purchase', limit=_RECON_BILL_LIMIT)
    except Exception as e:
        print(f"[!] Material reconciliation bills fetch error: {e}")
        traceback.print_exc()
        return jsonify({'available': False,
                        'reason': "Couldn't read this project's purchase bills."})

    bills = [{
        'id': r.get('id'),
        'invoice_number': r.get('invoice_number') or '—',
        'invoice_date': r.get('invoice_date') or '',
        'vendor_name': r.get('vendor_name') or 'Unknown',
        'total_amount': float(r.get('total_amount') or 0),
        'project': r.get('project') or '',
        # A bill split across projects contributes only its share here, and the
        # auditor needs to know that before chasing the rest of its value.
        'is_split': bool(r.get('allocation_count') and r['allocation_count'] > 1),
    } for r in bill_rows]

    # Bank side: every MATERIAL PURCHASE debit tagged to this project, across
    # banks. KVB is the account these are normally paid from, but an Axis row
    # carrying the category is spend the auditor still has to account for, so
    # we don't filter it out — each row shows which bank it came from.
    txns = []
    for bank_code in VALID_BANK_CODES:
        df = get_bank_df(bank_code)
        if df.empty:
            continue
        df = robust_filter_by_project(df, project)
        if df.empty:
            continue
        df = df[df['DR Amount'] > 0]
        if df.empty:
            continue
        for _, row in df.iterrows():
            category = str(row.get('Category', ''))
            if not is_material_purchase(category):
                continue
            txns.append({
                'date': row['date'].strftime('%Y-%m-%d') if pd.notna(row['date']) else '',
                'vendor': str(row.get('Client/Vendor', row.get('client_vendor', 'Unknown'))),
                'description': str(row.get('Description', row.get('transaction_description', ''))),
                'dr_amount': float(row.get('DR Amount', 0)),
                'bank': bank_code,
            })

    result = reconcile_material(bills, txns,
                                resolver=get_vendor_alias_resolver())

    # Format once, server-side, so every figure on the panel reads in the same
    # lakhs/crores convention as the rest of the page.
    for group in result['groups']:
        group['billed_formatted'] = format_indian_number(group['billed'])
        group['paid_formatted'] = format_indian_number(group['paid'])
        group['difference_formatted'] = format_indian_number(abs(group['difference']))
        for bill in group['bills']:
            bill['amount_formatted'] = format_indian_number(bill['total_amount'])
        for txn in group['txns']:
            txn['amount_formatted'] = format_indian_number(txn['dr_amount'])

    s = result['summary']
    for key in ('billed_total', 'paid_total', 'unbilled_total', 'unpaid_total',
                'mismatch_total'):
        s[key + '_formatted'] = format_indian_number(s[key])
    s['difference_formatted'] = format_indian_number(abs(s['difference']))

    return jsonify({
        'available': True,
        'project': project,
        'project_id': project_id,
        # True when the project has more bills than we fetched, so the panel can
        # say its totals are partial instead of reporting a phantom shortfall.
        'truncated': len(bill_rows) >= _RECON_BILL_LIMIT,
        'bills_total_all': float(bill_summary.get('total_amount') or 0),
        'summary': s,
        'groups': result['groups'],
    })


@bp.route('/api/vendor-aliases', methods=['GET'])
@login_required
def list_vendor_aliases():
    """Every vendor-identity ruling a person has saved, both kinds."""
    db_manager.ensure_vendor_alias_tables()
    return jsonify({'rules': db_manager.list_vendor_aliases()})


@bp.route('/api/vendor-aliases/link', methods=['POST'])
@login_required
def link_vendor_alias():
    """Record that a set of spellings all name one supplier.

    JSON body: { "aliases": [str, ...], "canonical": str }, or "alias" for a
    single one. Every alias is folded into ``canonical``, so pass the fuller
    registered name as the canonical one.

    Merging a whole row means sending *every* spelling in it, not just its
    label: the others were grouped by the name matcher, and once the label is
    rewritten to another supplier they would no longer match it and would break
    away into a row of their own.
    """
    data = request.get_json(silent=True) or {}
    canonical = (data.get('canonical') or '').strip()
    raw_aliases = data.get('aliases')
    if raw_aliases is None:
        raw_aliases = [data.get('alias')]
    aliases = []
    for name in raw_aliases if isinstance(raw_aliases, list) else []:
        name = (str(name or '')).strip()
        if name and name.upper() != canonical.upper() and name not in aliases:
            aliases.append(name)

    if not canonical or not aliases:
        return jsonify({'error': 'invalid_request',
                        'message': 'Give at least one other name and the '
                                   'supplier to fold it into.'}), 400

    db_manager.ensure_vendor_alias_tables()
    saved = [a for a in aliases if db_manager.link_vendor_alias(a, canonical)]
    if not saved:
        return jsonify({'error': 'save_failed',
                        'message': "Couldn't save that."}), 500
    return jsonify({'success': True, 'aliases': saved,
                    'canonical': canonical}), 201


@bp.route('/api/vendor-aliases/split', methods=['POST'])
@login_required
def split_vendor_alias():
    """Record that two spellings are different suppliers.

    JSON body: { "left": str, "right": str }. This is the ruling that undoes a
    wrong merge — the panel offers it on each name folded into a row.
    """
    data = request.get_json(silent=True) or {}
    left = (data.get('left') or '').strip()
    right = (data.get('right') or '').strip()
    if not left or not right:
        return jsonify({'error': 'invalid_request',
                        'message': 'Both vendor names are required.'}), 400
    if left.upper() == right.upper():
        return jsonify({'error': 'invalid_request',
                        'message': 'That is the same name twice.'}), 400

    db_manager.ensure_vendor_alias_tables()
    if not db_manager.split_vendor_alias(left, right):
        return jsonify({'error': 'save_failed',
                        'message': "Couldn't save that."}), 500
    return jsonify({'success': True, 'left': left, 'right': right}), 201


@bp.route('/api/vendor-aliases/<kind>/<int:rule_id>', methods=['DELETE'])
@login_required
def delete_vendor_alias(kind, rule_id):
    """Undo one ruling, handing that pair back to the name matcher."""
    if kind not in ('link', 'split'):
        return jsonify({'error': 'invalid_request'}), 400
    if not db_manager.delete_vendor_alias_rule(kind, rule_id):
        return jsonify({'error': 'not_found'}), 404
    return jsonify({'success': True})


@bp.route('/api/project-summary/date-range')
@login_required
def get_project_summary_date_range():
    """Get the default date range for the project-summary page.

    Always returns 2026-01-01 .. today, regardless of what dates the bank
    dataframes contain. This is the post-cutover default; users can still
    pick narrower or earlier ranges manually.
    """
    today = now_ist().strftime('%Y-%m-%d')
    return jsonify({
        'min_date': '2026-01-01',
        'max_date': today,
    })


# The Excel export body lives in reports.project_summary_export (it was ~1290
# lines); this route is a thin delegator.
from reports.project_summary_export import export_project_summary as _build_export


@bp.route('/api/project-summary/export')
@login_required
def export_project_summary():
    """Export professional project summary report as multi-tab Excel."""
    return _build_export()
