"""Projects registry: /projects page, /api/projects/*, cash-payments, PO upload
and extraction, and admin normalize/uppercase endpoints."""

import os
import re
import json
import math
import traceback

import pandas as pd

from flask import (
    Blueprint, render_template, request, jsonify, send_file,
)
from werkzeug.utils import secure_filename

from config import Config, now_ist, VALID_BANK_CODES
from extensions import db_manager
from helpers.formatting import format_indian_number
from helpers.bankdata import get_bank_df
from helpers.project_finance import (
    compute_project_finance, is_other_expense_category, resolve_contract,
    PO_LEDGER_GST_RATE,
)
import po_processor
import salary_api
from auth import login_required

bp = Blueprint('projects', __name__)


PROJECTS_UPLOAD_ROOT = os.path.join(Config.UPLOAD_FOLDER, 'projects')
os.makedirs(PROJECTS_UPLOAD_ROOT, exist_ok=True)

PROJECT_PO_EXTENSIONS = {'pdf', 'png', 'jpg', 'jpeg', 'xlsx', 'xls', 'docx', 'doc'}


def _project_po_allowed(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in PROJECT_PO_EXTENSIONS


def _ledger_totals(rows):
    """Roll one ledger's rows up into the {taxable, tax, total} the ladder wants."""
    return {
        'count': len(rows),
        'taxable': round(sum(r['basic_amount'] for r in rows), 2),
        'tax': round(sum(r['tax_amount'] for r in rows), 2),
        'total': round(sum(r['total_amount'] for r in rows), 2),
    }


def _po_summary_for_response(project_id):
    """Compact PO gist for inclusion in JSON responses (or None).

    Carries the extracted baseline and both contract ledgers side by side, so
    the PO section can show the whole ladder: the document as read, the changes
    agreed to it, the work as finally measured, and the contract the rest of the
    app works from. A project with ledger rows but no gist row still answers, so
    a hand-entered contract can be varied and measured too.

    `revised` is the PO plus its variations; `final` is what is actually in
    force, which is the actuals once any exist (see resolve_contract). When
    there are none the two are equal, and every pre-actuals caller reading
    `revised` still gets the right number.
    """
    po = db_manager.get_project_po(project_id)
    variations = db_manager.list_po_ledger(project_id, 'variation')
    actuals = db_manager.list_po_ledger(project_id, 'actual')
    if not po and not variations and not actuals:
        return None
    po = po or {'project_id': project_id, 'line_items': [], 'documents': [],
                'taxable_value': 0, 'total_tax': 0, 'total_value': 0}
    po['variations'] = variations
    po['variation_totals'] = _ledger_totals(variations)
    po['actuals'] = actuals
    po['actual_totals'] = _ledger_totals(actuals)
    contract = resolve_contract(
        {'taxable': po.get('taxable_value'), 'tax': po.get('total_tax'),
         'total': po.get('total_value')},
        po['variation_totals'], po['actual_totals'],
        has_actuals=bool(actuals),
    )
    # Keyed as the PO columns are (taxable_value/total_tax/total_value) because
    # that is what the panel and the registry cache read elsewhere.
    def _as_po_keys(c):
        return {'taxable_value': c['taxable'], 'total_tax': c['tax'],
                'total_value': c['total']}
    po['revised'] = _as_po_keys(contract['revised'])
    po['final'] = _as_po_keys(contract['final'])
    po['gst_rate'] = PO_LEDGER_GST_RATE
    po['total_value_formatted'] = format_indian_number(po['final']['total_value'])
    return po


def _save_po_upload(project_id, file):
    """Write an uploaded PO onto disk under the project, timestamp-named.

    Shared by the first attach and by a replacement, so both land in the same
    place under the same naming rule and neither can overwrite the other's
    document. Returns (abs_path, rel_path, stored_filename), or
    (None, None, error_message) if there is nothing usable to save.
    """
    if not file or not file.filename:
        return None, None, 'No file provided'
    if not _project_po_allowed(file.filename):
        return None, None, 'Unsupported PO file type'

    safe = secure_filename(file.filename)
    ts = now_ist().strftime('%Y%m%d_%H%M%S')
    po_filename = f"{ts}_{safe}"
    proj_dir = os.path.join(PROJECTS_UPLOAD_ROOT, str(project_id))
    os.makedirs(proj_dir, exist_ok=True)
    abs_path = os.path.join(proj_dir, po_filename)
    rel_path = os.path.relpath(abs_path, Config.UPLOAD_FOLDER).replace('\\', '/')
    file.save(abs_path)
    return abs_path, rel_path, po_filename


def _discard_po_upload(abs_path):
    """Roll back a just-written upload after the DB refused it."""
    if abs_path and os.path.exists(abs_path):
        try:
            os.remove(abs_path)
        except OSError:
            pass


def _run_po_extraction(project_id, doc_id, abs_path, filename, *, force=False):
    """Extract one PO document's gist into its project_pos row.

    Never raises: a failed/unavailable extraction is recorded as status
    'failed' so the uploaded file is still kept and the user can reprocess
    or enter the value by hand. Returns the stored PO gist dict (or None).
    """
    db_manager.ensure_project_pos_table()
    try:
        result = po_processor.extract_po(abs_path, filename)
    except Exception as e:
        result = {'success': False, 'error': f'extraction crashed: {e}'}

    if result.get('success'):
        data = result.get('data', {})
        db_manager.upsert_project_po(
            project_id, data, doc_id=doc_id,
            model=result.get('model'),
            status='success',
            error=None,
            raw_json=json.dumps(data, ensure_ascii=False),
            source_filename=filename,
            force=force,
        )
    else:
        db_manager.upsert_project_po(
            project_id, {}, doc_id=doc_id,
            model=None,
            status='failed',
            error=result.get('error', 'extraction failed'),
            raw_json=None,
            source_filename=filename,
            force=force,
        )
    return _po_summary_for_response(project_id)


@bp.route('/projects')
@login_required
def projects_page():
    return render_template('projects.html')


def _attach_client_payments(projects):
    """Enrich each canonical project with its client-payment totals.

    Money comes in two ways:
      * `received_bank` — KVB credits captured from the bank statement. Credit
        rows are tagged with the canonical project in the same "<id> - NAME"
        form shown in the registry (e.g. "647 - POLSONS"); the id is the unique
        key, so matching is an exact id match. Untagged credits are unassigned.
      * `received_cash` — cash handed over outside the bank, recorded manually
        in the project_cash_payments ledger and keyed directly by project id.

    `received_total` is the sum of the two, which is what the cards and the
    payments-vs-PO view use.

    The third-party ledger then adjusts that in both directions:

      * `third_party_out` — money the client paid us that we forwarded straight
        to a contractor on their behalf. Never ours to spend, so it comes off.
      * `third_party_in` — money a third party paid us against this project,
        settling part of the client's obligation directly. Received all the
        same, so it goes on.

    `received_net` is `received_total - third_party_out + third_party_in` — what
    actually reached us and funds the project's own expenses. The gross figure
    stays alongside it, because it is still what came through the bank and the
    cash box; see helpers/project_finance.
    """
    try:
        rows = db_manager.get_kvb_credit_by_project()
    except Exception as e:
        print(f"[!] Could not load client payments: {e}")
        rows = []

    bank_by_id = {}
    for proj_str, amount in rows:
        m = re.match(r'^\s*(\d+)\s*-', proj_str or '')
        if not m:
            continue  # untagged credit — not tied to a canonical project id
        pid = int(m.group(1))
        bank_by_id[pid] = bank_by_id.get(pid, 0.0) + float(amount or 0)

    try:
        cash_by_id = db_manager.get_cash_total_by_project()
    except Exception as e:
        print(f"[!] Could not load cash payments: {e}")
        cash_by_id = {}

    try:
        third_party_by_id = db_manager.get_third_party_totals_by_project()
    except Exception as e:
        print(f"[!] Could not load third-party payments: {e}")
        third_party_by_id = {}

    empty_tp = {'out': 0.0, 'in': 0.0, 'net': 0.0}
    for p in projects:
        pid = p.get('id')
        bank = bank_by_id.get(pid, 0.0)
        cash = cash_by_id.get(pid, 0.0)
        tp = third_party_by_id.get(pid, empty_tp)
        p['received_bank'] = bank
        p['received_cash'] = cash
        p['received_total'] = bank + cash
        # `third_party_total` stays the OUT leg, unchanged in meaning for every
        # reader that predates the incoming one.
        p['third_party_total'] = tp['out']
        p['third_party_out_total'] = tp['out']
        p['third_party_in_total'] = tp['in']
        p['third_party_net'] = tp['net']
        p['received_net'] = (bank + cash) - tp['net']
    return projects


def _attach_material_weight(projects):
    """Add `material_kg` to each project: gross weight of purchased material.

    Every weight-unit line item on its purchase bills, converted to kg, split
    bills at the project's share (helpers/material_weight). One grouped query
    for the whole list, so the cards don't cost a query each.
    """
    try:
        kg_by_id = db_manager.get_material_kg_by_project()
    except Exception as e:
        print(f"[!] Could not load material weight: {e}")
        kg_by_id = {}
    for p in projects:
        p['material_kg'] = float(kg_by_id.get(p.get('id'), 0.0))
    return projects


def _po_and_payments_for_project(project_param):
    """Resolve a canonical "<id> - NAME" selection to its PO value and total
    client payments (bank + cash). Returns (po_value, client_payments) as
    floats; (0, 0) when no single project id can be parsed (e.g. the 'All'
    selection or an untagged value)."""
    m = re.match(r'^\s*(\d+)\s*-', project_param or '')
    if not m:
        return 0.0, 0.0
    pid = int(m.group(1))
    try:
        project = db_manager.get_project(pid)
        if not project:
            return 0.0, 0.0
        po_value = float(project.get('po_total_value') or 0)
        enriched = _attach_client_payments([project])[0]
        return po_value, float(enriched.get('received_total') or 0)
    except Exception as e:
        print(f"[!] Could not load PO/payments for project {pid}: {e}")
        return 0.0, 0.0


@bp.route('/api/projects', methods=['GET'])
@login_required
def api_list_projects():
    db_manager.ensure_projects_table()
    projects = _attach_material_weight(
        _attach_client_payments(db_manager.list_projects()))
    return jsonify({'projects': projects})


@bp.route('/api/projects', methods=['POST'])
@login_required
def api_create_project():
    """Create a new canonical project. Multipart form with optional PO file.

    Form fields:
        id          (required, integer)
        stem_name   (required, non-empty)
        po_file     (optional)
    """
    db_manager.ensure_projects_table()

    raw_id = (request.form.get('id') or '').strip()
    stem = (request.form.get('stem_name') or '').strip().upper()

    if not raw_id or not stem:
        return jsonify({'error': 'id and stem_name are required'}), 400

    # Type must be chosen explicitly — we never default a new entry to "project".
    # Accept the new project_type field, with a fallback to the legacy is_project.
    raw_type = (request.form.get('project_type') or request.form.get('is_project') or '').strip().lower()
    type_aliases = {
        '1': 'project', 'true': 'project', 'yes': 'project', 'project': 'project',
        'design': 'design', 'designs': 'design',
        '0': 'other', 'false': 'other', 'no': 'other', 'other': 'other',
    }
    project_type = type_aliases.get(raw_type)
    if project_type is None:
        return jsonify({'error': 'type_required',
                        'message': 'Choose a type: Project, Design or Other (internal).'}), 400
    try:
        project_id = int(raw_id)
    except ValueError:
        return jsonify({'error': 'id must be an integer'}), 400
    if project_id <= 0:
        return jsonify({'error': 'id must be positive'}), 400

    existing = db_manager.get_project(project_id)
    if existing:
        return jsonify({
            'error': 'duplicate_id',
            'message': f"Project id {project_id} already exists as '{existing['display']}'",
            'existing': existing,
        }), 409
    stem_clash = db_manager.find_project_by_stem(stem)
    if stem_clash:
        return jsonify({
            'error': 'duplicate_stem',
            'message': f"A project named '{stem_clash['stem_name']}' already exists with id {stem_clash['id']}",
            'existing': stem_clash,
        }), 409

    po_filename = None
    po_rel_path = None
    po_save_path = None
    file = request.files.get('po_file')
    if file and file.filename:
        if not _project_po_allowed(file.filename):
            return jsonify({'error': 'Unsupported PO file type'}), 400
        safe = secure_filename(file.filename)
        ts = now_ist().strftime('%Y%m%d_%H%M%S')
        po_filename = f"{ts}_{safe}"
        proj_dir = os.path.join(PROJECTS_UPLOAD_ROOT, str(project_id))
        os.makedirs(proj_dir, exist_ok=True)
        po_save_path = os.path.join(proj_dir, po_filename)
        po_rel_path = os.path.relpath(po_save_path, Config.UPLOAD_FOLDER).replace('\\', '/')
        file.save(po_save_path)

    ok, err = db_manager.create_project(project_id, stem, None, None, project_type)
    if not ok:
        if po_save_path and os.path.exists(po_save_path):
            try:
                os.remove(po_save_path)
            except OSError:
                pass
        if err == 'duplicate_id':
            return jsonify({'error': 'duplicate_id', 'message': 'Project id already exists'}), 409
        if err == 'duplicate_stem':
            return jsonify({'error': 'duplicate_stem', 'message': 'Project name already exists'}), 409
        return jsonify({'error': 'create_failed', 'message': err}), 500

    po_summary = None
    if po_save_path:
        doc_id, err = db_manager.add_project_po_doc(project_id, po_filename, po_rel_path)
        if err:
            print(f"[!] Project {project_id} created but its PO was not attached: {err}")
        else:
            po_summary = _run_po_extraction(project_id, doc_id, po_save_path, po_filename,
                                            force=True)

    return jsonify({
        'success': True,
        'project': db_manager.get_project(project_id),
        'po': po_summary,
    }), 201


@bp.route('/api/projects/<int:project_id>', methods=['PATCH'])
@login_required
def api_update_project(project_id):
    """Update an existing registry entry. Supports changing the type between
    'project', 'design' and 'other', and toggling the closed (inactive) flag.

    JSON body: { "project_type": "project"|"design"|"other" }
            or: { "is_inactive": true|false }
            or: { "overhead": <number> }
    (legacy: { "is_project": true|false } is still accepted)
    """
    project = db_manager.get_project(project_id)
    if not project:
        return jsonify({'error': 'not_found'}), 404

    data = request.get_json(silent=True) or {}

    # Number and/or name. Every row tagged "<id> - NAME" is rewritten with it.
    if 'id' in data or 'stem_name' in data:
        return _rename_project(project, data)

    # Overhead: a manually entered cost, independent of type/closed state.
    if 'overhead' in data:
        raw = data['overhead']
        try:
            overhead = float(raw if raw not in ('', None) else 0)
        except (TypeError, ValueError):
            return jsonify({'error': 'invalid_overhead',
                            'message': 'Overhead must be a number.'}), 400
        if overhead < 0 or not math.isfinite(overhead):
            return jsonify({'error': 'invalid_overhead',
                            'message': 'Overhead must be zero or more.'}), 400
        ok, err = db_manager.set_project_overhead(project_id, overhead)
        if not ok:
            if err == 'not_found':
                return jsonify({'error': 'not_found'}), 404
            return jsonify({'error': 'update_failed', 'message': err}), 500
        return jsonify({'success': True, 'project': db_manager.get_project(project_id)})

    # Closed/active toggle is independent of the type buckets.
    if 'is_inactive' in data:
        ok, err = db_manager.set_project_inactive(project_id, bool(data['is_inactive']))
        if not ok:
            if err == 'not_found':
                return jsonify({'error': 'not_found'}), 404
            return jsonify({'error': 'update_failed', 'message': err}), 500
        return jsonify({'success': True, 'project': db_manager.get_project(project_id)})

    if 'project_type' in data:
        project_type = str(data['project_type']).strip().lower()
    elif 'is_project' in data:
        project_type = 'project' if bool(data['is_project']) else 'other'
    else:
        return jsonify({'error': 'nothing_to_update',
                        'message': 'No supported fields provided'}), 400

    if (project_type not in db_manager.USER_PROJECT_TYPES
            or project.get('project_type') == 'disregard'):
        return jsonify({'error': 'invalid_type',
                        'message': 'Type must be project, design or other.'}), 400

    ok, err = db_manager.set_project_type(project_id, project_type)
    if not ok:
        if err == 'not_found':
            return jsonify({'error': 'not_found'}), 404
        return jsonify({'error': 'update_failed', 'message': err}), 500

    return jsonify({'success': True, 'project': db_manager.get_project(project_id)})


def _parse_identity(project, data):
    """(new_id, new_stem, error_response) from a rename request; either field
    may be omitted to keep the current value."""
    raw_id = data.get('id', project['id'])
    try:
        new_id = int(str(raw_id).strip())
    except (TypeError, ValueError):
        return None, None, (jsonify({'error': 'invalid_id',
                                     'message': 'The number must be a whole number.'}), 400)
    if new_id <= 0:
        return None, None, (jsonify({'error': 'invalid_id',
                                     'message': 'The number must be positive.'}), 400)
    new_stem = ' '.join(str(data.get('stem_name', project['stem_name']) or '').split()).upper()
    if not new_stem:
        return None, None, (jsonify({'error': 'invalid_stem',
                                     'message': 'The name cannot be empty.'}), 400)
    return new_id, new_stem, None


def _rename_project(project, data):
    new_id, new_stem, err_resp = _parse_identity(project, data)
    if err_resp:
        return err_resp
    old_id = project['id']
    ok, err, report = db_manager.rename_project(old_id, new_id, new_stem)
    if not ok:
        if err == 'not_found':
            return jsonify({'error': 'not_found'}), 404
        if err == 'unchanged':
            return jsonify({'error': 'unchanged', 'message': 'Nothing changed.'}), 400
        if err == 'duplicate_id':
            clash = db_manager.get_project(new_id)
            return jsonify({'error': 'duplicate_id',
                            'message': f"Number {new_id} is already "
                                       f"'{clash['display'] if clash else new_id}'."}), 409
        if err == 'id_in_use':
            return jsonify({'error': 'id_in_use',
                            'message': f"Rows in {report['table']} are already tagged "
                                       f"'{new_id} - …' without a registry entry. Pick another "
                                       f"number, or re-tag those rows first."}), 409
        if err == 'duplicate_stem':
            clash = db_manager.find_project_by_stem(new_stem)
            return jsonify({'error': 'duplicate_stem',
                            'message': f"'{new_stem}' is already used by number "
                                       f"{clash['id'] if clash else '?'}."}), 409
        return jsonify({'error': 'update_failed', 'message': err}), 500
    print(f"[projects] renamed {report['old']!r} -> {report['new']!r}: "
          f"tagged={report['tagged']} linked={report['linked']}")
    return jsonify({'success': True, 'old_id': old_id, 'report': report,
                    'project': db_manager.get_project(new_id)})


@bp.route('/api/projects/<int:project_id>/rename-preview', methods=['GET'])
@login_required
def api_rename_preview(project_id):
    """What changing this entry's number/name would touch. Read-only.

    Query: ?id=<new number>&stem_name=<new name> (both optional).
    """
    project = db_manager.get_project(project_id)
    if not project:
        return jsonify({'error': 'not_found'}), 404
    impact = db_manager.project_rename_impact(project_id) or {}
    body = {'current': project['display'], **impact}
    if 'id' in request.args or 'stem_name' in request.args:
        new_id, new_stem, err_resp = _parse_identity(project, request.args)
        if err_resp:
            return err_resp
        body['new'] = f"{new_id} - {new_stem}"
        body['renumber'] = new_id != project_id
        if body['renumber']:
            clash = db_manager.get_project(new_id)
            if clash:
                body['conflict'] = f"Number {new_id} is already '{clash['display']}'."
        stem_clash = db_manager.find_project_by_stem(new_stem)
        if stem_clash and stem_clash['id'] != project_id:
            body['conflict'] = f"'{new_stem}' is already used by number {stem_clash['id']}."
        # Labour comes from the attendance app, which tags work with its own
        # "<id> - NAME" strings and is joined to ours by the number — a number
        # we can't rewrite there. Say how much would come loose.
        if body['renumber']:
            try:
                from salary_api import is_configured, list_project_values
                if is_configured():
                    from helpers.projects import (parse_project_selection,
                                                  project_value_matches_selection)
                    sel = parse_project_selection(project['display'])
                    body['labour_tags'] = [v for v in list_project_values()
                                           if project_value_matches_selection(v, sel)]
            except Exception as e:
                print(f"[projects] rename preview: salary API unavailable: {e}")
    return jsonify(body)


def _payment_summary(project_id):
    """Both manual ledgers plus the refreshed payment totals for a project, so
    the client can update the registry card without a full reload.

    One payload serves the cash and third-party endpoints alike. They are two
    ledgers over the same subtraction — gross received less what was forwarded
    on — so a write to either moves figures the other one displays, and
    returning only the ledger that was touched would leave the other's chips
    stale until the modal was reopened.
    """
    enriched = _attach_client_payments([db_manager.get_project(project_id)])[0]
    return {
        'payments': db_manager.list_cash_payments(project_id),
        'third_party_payments': db_manager.list_third_party_payments(project_id),
        'received_bank': enriched.get('received_bank', 0.0),
        'received_cash': enriched.get('received_cash', 0.0),
        'received_total': enriched.get('received_total', 0.0),
        'third_party_total': enriched.get('third_party_total', 0.0),
        'third_party_out_total': enriched.get('third_party_out_total', 0.0),
        'third_party_in_total': enriched.get('third_party_in_total', 0.0),
        'third_party_net': enriched.get('third_party_net', 0.0),
        'received_net': enriched.get('received_net', 0.0),
    }


@bp.route('/api/projects/<int:project_id>/cash-payments', methods=['GET'])
@login_required
def api_list_cash_payments(project_id):
    """List the cash client payments recorded against a project."""
    db_manager.ensure_projects_table()
    if not db_manager.get_project(project_id):
        return jsonify({'error': 'not_found'}), 404
    return jsonify(_payment_summary(project_id))


@bp.route('/api/projects/<int:project_id>/cash-payments', methods=['POST'])
@login_required
def api_add_cash_payment(project_id):
    """Record a cash payment received from the client for this project.

    JSON body: { "amount": number (required, > 0),
                 "payment_date": "DD-MMM-YYYY" (optional),
                 "note": str (optional) }
    """
    db_manager.ensure_projects_table()
    if not db_manager.get_project(project_id):
        return jsonify({'error': 'not_found'}), 404

    data = request.get_json(silent=True) or {}
    try:
        amount = float(data.get('amount'))
    except (TypeError, ValueError):
        return jsonify({'error': 'invalid_amount',
                        'message': 'Amount must be a number.'}), 400
    if not (amount > 0):
        return jsonify({'error': 'invalid_amount',
                        'message': 'Amount must be greater than zero.'}), 400

    note = (data.get('note') or '').strip() or None
    payment_date = (data.get('payment_date') or '').strip() or None

    ok, err, new_id = db_manager.add_cash_payment(project_id, amount, payment_date, note)
    if not ok:
        if err == 'project_not_found':
            return jsonify({'error': 'not_found'}), 404
        return jsonify({'error': 'create_failed', 'message': err}), 500

    summary = _payment_summary(project_id)
    summary['success'] = True
    summary['id'] = new_id
    return jsonify(summary), 201


@bp.route('/api/projects/<int:project_id>/cash-payments/<int:payment_id>', methods=['DELETE'])
@login_required
def api_delete_cash_payment(project_id, payment_id):
    """Remove a single recorded cash payment."""
    ok, err = db_manager.delete_cash_payment(project_id, payment_id)
    if not ok:
        if err == 'not_found':
            return jsonify({'error': 'not_found'}), 404
        return jsonify({'error': 'delete_failed', 'message': err}), 500

    summary = _payment_summary(project_id)
    summary['success'] = True
    return jsonify(summary)


@bp.route('/api/projects/<int:project_id>/third-party-payments', methods=['GET'])
@login_required
def api_list_third_party_payments(project_id):
    """List the third-party disbursements recorded against a project."""
    db_manager.ensure_projects_table()
    if not db_manager.get_project(project_id):
        return jsonify({'error': 'not_found'}), 404
    return jsonify(_payment_summary(project_id))


@bp.route('/api/projects/<int:project_id>/third-party-payments', methods=['POST'])
@login_required
def api_add_third_party_payment(project_id):
    """Record one third-party ledger entry, in either direction.

    JSON body: { "direction": "out" | "in" (optional, default "out"),
                 "payee": str (required — who it went to, or came from),
                 "amount": number (required, > 0 — the sign is the direction's job),
                 "purpose": str (optional, e.g. "Civil works"),
                 "payment_date": "YYYY-MM-DD" (optional),
                 "note": str (optional) }

    "out" is money paid on the client's behalf out of what they paid us, and
    comes off the received total. "in" is money a third party paid us against
    this project, and goes on to it.
    """
    db_manager.ensure_projects_table()
    if not db_manager.get_project(project_id):
        return jsonify({'error': 'not_found'}), 404

    data = request.get_json(silent=True) or {}

    direction = str(data.get('direction') or 'out').strip().lower()
    if direction not in ('out', 'in'):
        return jsonify({'error': 'invalid_direction',
                        'message': 'Direction must be "out" (paid to a third '
                                   'party) or "in" (received from one).'}), 400

    # One column, two readings: the payee of an outgoing payment, the payer of an
    # incoming one. Callers may send either name for it.
    payee = (data.get('payee') or data.get('payer') or '').strip()
    if not payee:
        return jsonify({'error': 'invalid_payee',
                        'message': ('Enter who the money came from.'
                                    if direction == 'in'
                                    else 'Enter who the money was paid to.')}), 400

    try:
        amount = float(data.get('amount'))
    except (TypeError, ValueError):
        return jsonify({'error': 'invalid_amount',
                        'message': 'Amount must be a number.'}), 400
    if not (amount > 0) or not math.isfinite(amount):
        return jsonify({'error': 'invalid_amount',
                        'message': 'Amount must be greater than zero.'}), 400

    purpose = (data.get('purpose') or '').strip() or None
    note = (data.get('note') or '').strip() or None
    payment_date = (data.get('payment_date') or '').strip() or None

    ok, err, new_id = db_manager.add_third_party_payment(
        project_id, payee, amount, purpose, payment_date, note, direction)
    if not ok:
        if err == 'project_not_found':
            return jsonify({'error': 'not_found'}), 404
        return jsonify({'error': 'create_failed', 'message': err}), 500

    summary = _payment_summary(project_id)
    summary['success'] = True
    summary['id'] = new_id
    return jsonify(summary), 201


@bp.route('/api/projects/<int:project_id>/third-party-payments/<int:payment_id>',
          methods=['DELETE'])
@login_required
def api_delete_third_party_payment(project_id, payment_id):
    """Remove a single recorded third-party payment."""
    ok, err = db_manager.delete_third_party_payment(project_id, payment_id)
    if not ok:
        if err == 'not_found':
            return jsonify({'error': 'not_found'}), 404
        return jsonify({'error': 'delete_failed', 'message': err}), 500

    summary = _payment_summary(project_id)
    summary['success'] = True
    return jsonify(summary)


@bp.route('/api/projects/<int:project_id>/insights', methods=['GET'])
@login_required
def api_project_insights(project_id):
    """One-shot project picture for the registry detail modal tabs.

    Assembles, for a single canonical project:
      * client payments — KVB bank credits tagged with the project (with
        dates and statement context) plus the manual cash ledger;
      * expenses — debit transactions tagged with the project across banks;
      * purchase / sales bills — invoices whose free-text project matches;
      * labour — monthly charges pulled from the linked attendance app DB.

    All sections match strictly by the canonical "<id> -" prefix (the
    module's tagging contract — data is ingested in "<id> - <Stem>" form).
    """
    db_manager.ensure_projects_table()
    project = db_manager.get_project(project_id)
    if not project:
        return jsonify({'error': 'not_found'}), 404

    def project_mask(df):
        """Rows whose Project tag is this project's canonical "<id> -" form."""
        col = 'Project' if 'Project' in df.columns else 'project'
        if col not in df.columns:
            return pd.Series(False, index=df.index)
        s = df[col].astype(str).str.strip()
        return s.str.match(rf'^{project_id}\s*-')

    def row_description(r):
        for col in ('Description', 'Transaction Description', 'transaction_description'):
            val = r.get(col)
            if val is not None and pd.notna(val) and str(val).strip():
                return str(val).strip()
        return ''

    # ── Client payments: KVB credits tagged with this project + cash ledger ──
    bank_payments = []
    bank_total = 0.0
    kvb_df = get_bank_df('kvb')
    if not kvb_df.empty and 'CR Amount' in kvb_df.columns:
        credit_rows = kvb_df[project_mask(kvb_df) & (kvb_df['CR Amount'] > 0)]
        credit_rows = credit_rows.sort_values('date', ascending=False)
        for _, r in credit_rows.iterrows():
            amount = float(r.get('CR Amount', 0))
            bank_total += amount
            bank_payments.append({
                'date': r['date'].strftime('%Y-%m-%d') if pd.notna(r['date']) else '',
                'description': row_description(r),
                'vendor': str(r.get('Client/Vendor', '') or ''),
                'amount': amount,
            })

    cash_payments = db_manager.list_cash_payments(project_id)
    cash_total = sum(float(c.get('amount') or 0) for c in cash_payments)
    received_total = bank_total + cash_total

    # The third-party ledger, both directions. Neither leg is an expense or
    # revenue — the outgoing never funded our work, the incoming is a receipt
    # rather than an earning — so both stay out of the buckets below and only
    # move what is in hand. See helpers/project_finance.
    third_party_payments = db_manager.list_third_party_payments(project_id)
    third_party_out_total = sum(float(t.get('amount') or 0) for t in third_party_payments
                                if t.get('direction') != 'in')
    third_party_in_total = sum(float(t.get('amount') or 0) for t in third_party_payments
                               if t.get('direction') == 'in')
    third_party_net = third_party_out_total - third_party_in_total

    # ── Expenses: debit transactions tagged with this project, all banks ──
    expense_rows = []
    expense_total = 0.0
    other_expense_total = 0.0
    cat_totals = {}
    # Same buckets as cat_totals but only the categories that feed the cost
    # total, so the cost breakdown below is guaranteed to sum to spend_total.
    other_cat_totals = {}
    for bank_code in VALID_BANK_CODES:
        df = get_bank_df(bank_code)
        if df.empty or 'DR Amount' not in df.columns:
            continue
        sub = df[project_mask(df) & (df['DR Amount'] > 0)]
        for _, r in sub.iterrows():
            amount = float(r.get('DR Amount', 0))
            category = str(r.get('Category', 'Uncategorized') or 'Uncategorized')
            expense_total += amount
            bucket = cat_totals.setdefault(category, {'amount': 0.0, 'count': 0})
            bucket['amount'] += amount
            bucket['count'] += 1
            if is_other_expense_category(category):
                other_expense_total += amount
                # Keyed on the normalised category: the membership test above is
                # case-insensitive, so keying raw would split "Site Expenses"
                # and "SITE EXPENSES" into two cost lines for the same head.
                key = category.upper().strip()
                other_cat_totals[key] = other_cat_totals.get(key, 0.0) + amount
            expense_rows.append({
                'date': r['date'].strftime('%Y-%m-%d') if pd.notna(r['date']) else '',
                'bank': bank_code,
                'description': row_description(r),
                'vendor': str(r.get('Client/Vendor', '') or ''),
                'category': category,
                'amount': amount,
            })
    expense_count = len(expense_rows)
    expense_rows.sort(key=lambda x: x['date'], reverse=True)
    expense_rows = expense_rows[:500]
    by_category = [
        {'category': c, 'amount': v['amount'], 'count': v['count']}
        for c, v in sorted(cat_totals.items(), key=lambda kv: kv[1]['amount'], reverse=True)
    ]

    # ── Purchase / sales bills ──
    purchase_bills, purchase_summary = db_manager.get_bills_for_canonical_project(
        project_id, kind='purchase')
    sales_bills, sales_summary = db_manager.get_bills_for_canonical_project(
        project_id, kind='sales')

    # ── Labour from the external salary API (attendance-priced server-side) ──
    labour = salary_api.get_labour_summary_for_project(
        project_id, project_display=project.get('display'))

    # Resolved: _decorate_project_row has already folded both ledgers into the
    # po_* figures, so the contract this measures against is the one actually in
    # force — the actuals if the work has been measured, otherwise the PO plus
    # any agreed variations — not the figure the PDF was signed at. None there
    # means no contract exists at all; a 0.00 means one exists and came to
    # nothing (varied away, or measured at zero).
    po_value = float(project.get('po_total_value') or 0)
    has_po = project.get('po_total_value') is not None
    labour_total = float(labour.get('total_cost') or 0)

    # The whole money model lives in helpers/project_finance so this endpoint
    # and the Excel export can't drift apart. See that module for the formulas.
    fin = compute_project_finance(
        sales={'taxable': sales_summary['total_taxable'],
               'gst': sales_summary['total_gst'],
               'total': sales_summary['total_amount']},
        purchase={'taxable': purchase_summary['total_taxable'],
                  'gst': purchase_summary['total_gst'],
                  'total': purchase_summary['total_amount']},
        po={'taxable': project.get('po_taxable_value'),
            'gst': project.get('po_total_tax'),
            'total': po_value},
        received_total=received_total,
        third_party_total=third_party_out_total,
        third_party_in_total=third_party_in_total,
        other_expense_total=other_expense_total,
        labour_total=labour_total,
        overhead=project.get('overhead'),
        other_cat_totals=other_cat_totals,
        has_po=has_po,
    )

    return jsonify({
        'project': project,
        'summary': {
            'po_value': po_value,
            'received_bank': bank_total,
            'received_cash': cash_total,
            'received_total': received_total,
            # Kept for backward compatibility with existing readers. Aliases
            # `receivable` outright rather than recomputing `po_value -
            # received`: the two agree whenever a PO exists, but a project with
            # no PO (or one varied down to zero) measures against the billed
            # total, and recomputing here would ship two contradictory balances
            # in one response.
            'balance': fin['receivable'],
            # When the attendance app is unreachable, labour comes back as 0 and
            # the cost total quietly loses it — which overstates profit. The UI
            # needs to know the figure is incomplete rather than just low.
            'labour_available': labour.get('available') is not False,
            **fin,
        },
        'payments': {
            'bank': bank_payments,
            'cash': cash_payments,
            'third_party': third_party_payments,
            'bank_total': bank_total,
            'cash_total': cash_total,
            'third_party_total': third_party_out_total,
            'third_party_out_total': third_party_out_total,
            'third_party_in_total': third_party_in_total,
            'third_party_net': third_party_net,
            'total': received_total,
            'net': received_total - third_party_net,
        },
        'expenses': {
            'transactions': expense_rows,
            'total': expense_total,
            'count': expense_count,
            'by_category': by_category,
        },
        'purchase_bills': {'bills': purchase_bills, **purchase_summary},
        'sales_bills': {'bills': sales_bills, **sales_summary},
        'labour': labour,
    })


@bp.route('/api/projects/<int:project_id>/export')
@login_required
def api_export_project(project_id):
    """Per-project Excel export, structured like this project's detail pop-up."""
    from reports.project_summary_export import export_single_project_summary
    return export_single_project_summary(project_id)


def _po_doc_error(err):
    """A per-document action that couldn't tell which document it meant."""
    if err == 'doc_id_required':
        return jsonify({'error': err, 'message': 'This project has several PO documents; '
                                                 'say which one.'}), 400
    if err == 'no_document':
        return jsonify({'error': 'no_po', 'message': 'No PO is attached yet — upload one instead.'}), 400
    return jsonify({'error': 'not_found', 'message': 'That PO document no longer exists.'}), 404


@bp.route('/api/projects/<int:project_id>/upload-po', methods=['POST'])
@login_required
def api_upload_project_po(project_id):
    """Add a PO document to a project. A project can hold any number: another
    order on the same job adds to the contract (see get_project_po)."""
    project = db_manager.get_project(project_id)
    if not project:
        return jsonify({'error': 'not_found'}), 404

    po_save_path, po_rel_path, po_filename = _save_po_upload(
        project_id, request.files.get('po_file'))
    if po_save_path is None:
        return jsonify({'error': po_filename}), 400

    doc_id, err = db_manager.add_project_po_doc(
        project_id, po_filename, po_rel_path, label=request.form.get('label'))
    if err:
        _discard_po_upload(po_save_path)
        return jsonify({'error': err or 'attach_failed'}), 409

    po_summary = _run_po_extraction(project_id, doc_id, po_save_path, po_filename, force=True)

    return jsonify({
        'success': True,
        'doc_id': doc_id,
        'project': db_manager.get_project(project_id),
        'po': po_summary,
    })


@bp.route('/api/projects/<int:project_id>/po-docs/<int:doc_id>', methods=['DELETE'])
@login_required
def api_delete_project_po_doc(project_id, doc_id):
    """Take one PO document off a project. Its figures leave the contract; the
    file itself stays on disk."""
    ok, err = db_manager.delete_project_po_doc(project_id, doc_id)
    if not ok:
        if err == 'not_found':
            return _po_doc_error(err)
        return jsonify({'error': 'delete_failed', 'message': err}), 400
    return jsonify({'success': True, 'project': db_manager.get_project(project_id),
                    'po': _po_summary_for_response(project_id)})


# What replacing a PO document means for the ledgers hanging off it. Both are
# written against one specific contract, so the answer turns entirely on whether
# the incoming document is the same order or a different one — which only the
# person holding both documents can say, so the client states it.
#
#   revision  the same order re-issued: a corrected rate, an amended date, a
#             clean scan of the one already on file. The agreed changes and the
#             measured work still belong to it, so both ledgers are left alone.
#   new       a different order supersedes this one. Its variations and actuals
#             restated the OLD contract's scope and would silently restate the
#             new one, so they are cleared — the replacement starts from the
#             document, with nothing carried over. The ledgers belong to the
#             project, not to one document, so this is only offered while the
#             project has a single document; with several, a superseded order
#             is replaced as a revision or removed.
PO_REPLACE_MODES = ('revision', 'new')


@bp.route('/api/projects/<int:project_id>/replace-po', methods=['POST'])
@login_required
def api_replace_project_po(project_id):
    """Swap in a revised or brand-new PO document and re-extract its figures.

    Always replaces the stored gist outright (force, so a hand-corrected row
    goes too — those corrections described the document being superseded).
    With mode='new' it also empties the variation and actuals ledgers, leaving
    the contract standing at the incoming PO alone.
    """
    project = db_manager.get_project(project_id)
    if not project:
        return jsonify({'error': 'not_found'}), 404
    doc_id, derr = db_manager.resolve_po_doc_id(project_id, request.form.get('doc_id'))
    if derr:
        return _po_doc_error(derr)

    mode = (request.form.get('mode') or 'revision').strip().lower()
    if mode not in PO_REPLACE_MODES:
        return jsonify({'error': 'invalid_mode',
                        'message': "mode must be 'revision' or 'new'."}), 400
    if mode == 'new' and project.get('po_doc_count', 0) > 1:
        return jsonify({'error': 'invalid_mode',
                        'message': 'This project has several PO documents, so its variations '
                                   'and actuals are not cleared by replacing one of them.'}), 400

    po_save_path, po_rel_path, po_filename = _save_po_upload(
        project_id, request.files.get('po_file'))
    if po_save_path is None:
        return jsonify({'error': po_filename}), 400

    old_path, err = db_manager.replace_project_po_doc_file(
        project_id, doc_id, po_filename, po_rel_path)
    if err:
        _discard_po_upload(po_save_path)
        return jsonify({'error': 'replace_failed', 'message': err}), 400

    print(f"[+] Project {project_id} PO replaced ({mode}): {old_path} -> {po_rel_path}")

    # Cleared before extracting, so the summary the extraction hands back
    # already shows the contract the caller asked for.
    cleared = {}
    if mode == 'new':
        for kind, key in (('variation', 'variations'), ('actual', 'actuals')):
            count, cerr = db_manager.clear_po_ledger(project_id, kind)
            cleared[key] = count
            if cerr:
                print(f"[!] Could not clear {kind}s for project {project_id}: {cerr}")

    po_summary = _run_po_extraction(project_id, doc_id, po_save_path, po_filename, force=True)

    # A document we could not read is reported as a failure even though the swap
    # itself stuck: "View PO document" now serves the new file, so its figures
    # have to be typed in by hand rather than inherited from a document nobody
    # is looking at any more. The superseded file stays on disk untouched.
    failed = bool(po_summary and po_summary.get('extraction_status') == 'failed')
    return jsonify({
        'success': not failed,
        'doc_id': doc_id,
        'mode': mode,
        'cleared': cleared,
        'project': db_manager.get_project(project_id),
        'po': po_summary,
        'message': ((po_summary or {}).get('extraction_error') if failed else None),
    })


@bp.route('/api/admin/normalize-projects', methods=['POST'])
@login_required
def api_admin_normalize_projects():
    """One-shot bulk normalization: rewrite any project value matching a canonical
    keyword to the canonical "<id> - <Stem>" form. Idempotent — safe to re-run.

    Body / query: ?apply=1  to commit. Default is dry-run.
    """
    apply_changes = (
        request.args.get('apply') == '1' or
        (request.get_json(silent=True) or {}).get('apply') is True
    )

    mappings = [
        ('663 - Siruvani',       ['siruvani']),
        ('662 - Infinium',       ['infinium']),
        ('659 - Jamuna',         ['jamuna']),
        ('664 - Vetha Kuzhumam', ['vetha', 'kuzhum']),
    ]
    # Expense Tracker (personal_transactions) is intentionally excluded — that
    # module keeps its free-text project field.
    tables = ['axis_transactions', 'kvb_transactions', 'transactions',
              'bill_invoices', 'sales_invoices']

    report = {'apply': apply_changes, 'tables': {}, 'totals': {'preview': 0, 'applied': 0}}

    try:
        with db_manager.get_connection() as conn:
            cursor = conn.cursor()

            cursor.execute("SHOW TABLES")
            present = {r[0].lower() for r in cursor.fetchall()}

            for tbl in tables:
                if tbl.lower() not in present:
                    continue

                table_block = []
                for canonical, keywords in mappings:
                    like_clauses = " OR ".join(["project LIKE %s"] * len(keywords))
                    like_params = [f"%{kw}%" for kw in keywords]

                    cursor.execute(
                        f"SELECT TRIM(project) AS p, COUNT(*) "
                        f"FROM `{tbl}` "
                        f"WHERE project IS NOT NULL AND ({like_clauses}) AND project <> %s "
                        f"GROUP BY TRIM(project) ORDER BY 2 DESC",
                        tuple(like_params + [canonical])
                    )
                    variants = [{'value': v, 'count': c} for v, c in cursor.fetchall()]
                    if not variants:
                        continue

                    total = sum(v['count'] for v in variants)
                    block = {'canonical': canonical, 'variants': variants, 'preview_rows': total}
                    report['totals']['preview'] += total

                    if apply_changes:
                        cursor.execute(
                            f"UPDATE `{tbl}` SET project = %s "
                            f"WHERE project IS NOT NULL AND ({like_clauses}) AND project <> %s",
                            tuple([canonical] + like_params + [canonical])
                        )
                        block['applied_rows'] = cursor.rowcount
                        report['totals']['applied'] += cursor.rowcount

                    table_block.append(block)

                if table_block:
                    report['tables'][tbl] = table_block

            if apply_changes:
                conn.commit()
            cursor.close()
        return jsonify(report)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@bp.route('/api/admin/uppercase-canonical-stems', methods=['POST'])
@login_required
def api_admin_uppercase_stems():
    """One-shot: uppercase every project stem in the registry and propagate
    the change to every data table that references that canonical display.

    ?apply=1 to commit. Default is dry-run. Idempotent.
    """
    apply_changes = (
        request.args.get('apply') == '1' or
        (request.get_json(silent=True) or {}).get('apply') is True
    )
    DATA_TABLES = ['axis_transactions', 'kvb_transactions', 'transactions',
                   'bill_invoices', 'sales_invoices']

    report = {'apply': apply_changes, 'projects': [], 'data_tables': {}}

    try:
        with db_manager.get_connection() as conn:
            cursor = conn.cursor(dictionary=True)

            cursor.execute("SHOW TABLES")
            present = {list(r.values())[0].lower() for r in cursor.fetchall()}

            cursor.execute("SELECT id, stem_name FROM projects ORDER BY id")
            projects = cursor.fetchall()

            cursor_write = conn.cursor()
            for proj in projects:
                old_stem = proj['stem_name']
                new_stem = old_stem.upper()
                if old_stem == new_stem:
                    continue
                pid = proj['id']
                old_display = f"{pid} - {old_stem}"
                new_display = f"{pid} - {new_stem}"
                entry = {'id': pid, 'old': old_display, 'new': new_display}
                report['projects'].append(entry)

                # Preview / apply propagation into data tables
                for tbl in DATA_TABLES:
                    if tbl not in present:
                        continue
                    cursor_write.execute(
                        f"SELECT COUNT(*) FROM `{tbl}` WHERE project = %s",
                        (old_display,)
                    )
                    n = cursor_write.fetchone()[0]
                    if n == 0:
                        continue
                    report['data_tables'].setdefault(tbl, []).append(
                        {'old': old_display, 'new': new_display, 'preview_rows': n}
                    )
                    if apply_changes:
                        cursor_write.execute(
                            f"UPDATE `{tbl}` SET project = %s WHERE project = %s",
                            (new_display, old_display)
                        )

                if apply_changes:
                    cursor_write.execute(
                        "UPDATE projects SET stem_name = %s WHERE id = %s",
                        (new_stem, pid)
                    )

            if apply_changes:
                conn.commit()
            cursor.close()
            cursor_write.close()
        return jsonify(report)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@bp.route('/api/projects/<int:project_id>/po', methods=['GET'])
@login_required
def api_download_project_po(project_id):
    """Serve a PO document: ?doc=<id>, or the project's first one."""
    docs = [d for d in db_manager.list_project_po_docs(project_id) if d.get('po_path')]
    want = request.args.get('doc')
    doc = next((d for d in docs if str(d['id']) == str(want)), None) if want else \
        (docs[0] if docs else None)
    if not doc:
        return jsonify({'error': 'not_found'}), 404
    abs_path = os.path.join(Config.UPLOAD_FOLDER, doc['po_path'])
    if not os.path.exists(abs_path):
        return jsonify({'error': 'file_missing_on_disk'}), 410
    return send_file(abs_path, as_attachment=False, download_name=doc['po_filename'])


@bp.route('/api/projects/<int:project_id>/po-data', methods=['GET'])
@login_required
def api_get_project_po_data(project_id):
    """Return the extracted PO gist for a project (for the detail view)."""
    project = db_manager.get_project(project_id)
    if not project:
        return jsonify({'error': 'not_found'}), 404
    po = _po_summary_for_response(project_id)
    return jsonify({'project_id': project_id, 'po': po})


@bp.route('/api/projects/<int:project_id>/process-po', methods=['POST'])
@login_required
def api_process_project_po(project_id):
    """(Re)run AI extraction on one already-attached PO document."""
    project = db_manager.get_project(project_id)
    if not project:
        return jsonify({'error': 'not_found'}), 404
    body = request.get_json(silent=True) or {}
    doc_id, derr = db_manager.resolve_po_doc_id(
        project_id, body.get('doc_id', request.args.get('doc_id')))
    if derr:
        return _po_doc_error(derr)
    doc = next(d for d in db_manager.list_project_po_docs(project_id) if d['id'] == doc_id)
    if not doc.get('po_path'):
        return jsonify({'error': 'no_po', 'message': 'This PO has no file to read; '
                                                     'its values were typed in.'}), 400

    abs_path = os.path.join(Config.UPLOAD_FOLDER, doc['po_path'])
    if not os.path.exists(abs_path):
        return jsonify({'error': 'file_missing_on_disk'}), 410

    po_summary = _run_po_extraction(
        project_id, doc_id, abs_path, doc.get('po_filename') or os.path.basename(abs_path),
        force=True,
    )
    failed = po_summary and po_summary.get('extraction_status') == 'failed'
    return jsonify({
        'success': not failed,
        'po': po_summary,
        'message': (po_summary or {}).get('extraction_error') if failed else None,
    })


@bp.route('/api/projects/<int:project_id>/po-data', methods=['PUT'])
@login_required
def api_update_project_po_data(project_id):
    """Save user-corrected PO gist fields (flips status to 'manual').

    Takes the whole extracted gist, line items included: `line_items` is a list
    of {description, quantity, unit, rate, amount, gst_rate, tax_amount} and
    replaces the stored list outright, with line_item_count re-derived from it.
    Anything the extractor read is therefore correctable — a misread line no
    longer has to be absorbed into the header totals.
    """
    project = db_manager.get_project(project_id)
    if not project:
        return jsonify({'error': 'not_found'}), 404

    fields = dict(request.get_json(silent=True) or {})
    doc_id = fields.pop('doc_id', None)
    if doc_id not in (None, ''):
        doc_id, derr = db_manager.resolve_po_doc_id(project_id, doc_id)
        if derr:
            return _po_doc_error(derr)
    else:
        doc_id = None
    ok, err = db_manager.update_project_po_fields(project_id, fields, doc_id=doc_id)
    if not ok:
        if err == 'no_editable_fields':
            return jsonify({'error': err, 'message': 'No editable fields supplied.'}), 400
        if err in ('doc_id_required', 'not_found'):
            return _po_doc_error(err)
        return jsonify({'error': 'update_failed', 'message': err}), 400
    return jsonify({'success': True, 'po': _po_summary_for_response(project_id)})


# ── PO ledgers: variations and actuals ──────────────────────────────────────
# Two ways a signed contract moves, sharing one set of routes because they share
# one row shape (see DatabaseManager.PO_LEDGERS):
#
#   po-variations  changes agreed after signing — extra tonnage, or scope
#                  dropped. Deltas, added to the PO.
#   po-actuals     the work as finally measured. An absolute restatement that
#                  replaces the PO and its variations outright, because a
#                  project that came in under its PO can't honestly be written
#                  as a big negative variation.
#
# Either way the extracted gist stays untouched, so the contract value moves
# without the stored PO drifting from the PDF behind "View PO document".

# The URL slug is the only thing a caller controls, and it is a fixed set here
# — `kind` never reaches the ledger CRUD as free text.
_LEDGER_SLUGS = {'po-variations': 'variation', 'po-actuals': 'actual'}
_LEDGER_SLUG_RULE = '<any("po-variations", "po-actuals"):slug>'
_LEDGER_GONE = {'variation': 'That variation no longer exists.',
                'actual': 'That actuals entry no longer exists.'}


@bp.route(f'/api/projects/<int:project_id>/{_LEDGER_SLUG_RULE}', methods=['POST'])
@login_required
def api_add_po_ledger_row(project_id, slug):
    """Record one variation, or one line of the work as actually measured."""
    kind = _LEDGER_SLUGS[slug]
    if not db_manager.get_project(project_id):
        return jsonify({'error': 'not_found'}), 404
    row, err = db_manager.add_po_ledger_row(
        project_id, kind, request.get_json(silent=True) or {})
    if err:
        return jsonify({'error': 'invalid', 'message': err}), 400
    return jsonify({'success': True, 'row': row,
                    'po': _po_summary_for_response(project_id)})


@bp.route(f'/api/projects/<int:project_id>/{_LEDGER_SLUG_RULE}/<int:row_id>', methods=['PUT'])
@login_required
def api_update_po_ledger_row(project_id, slug, row_id):
    kind = _LEDGER_SLUGS[slug]
    row, err = db_manager.update_po_ledger_row(
        project_id, kind, row_id, request.get_json(silent=True) or {})
    if err == 'not_found':
        return jsonify({'error': 'not_found', 'message': _LEDGER_GONE[kind]}), 404
    if err:
        return jsonify({'error': 'invalid', 'message': err}), 400
    return jsonify({'success': True, 'row': row,
                    'po': _po_summary_for_response(project_id)})


@bp.route(f'/api/projects/<int:project_id>/{_LEDGER_SLUG_RULE}/<int:row_id>', methods=['DELETE'])
@login_required
def api_delete_po_ledger_row(project_id, slug, row_id):
    kind = _LEDGER_SLUGS[slug]
    ok, err = db_manager.delete_po_ledger_row(project_id, kind, row_id)
    if err == 'not_found':
        return jsonify({'error': 'not_found', 'message': _LEDGER_GONE[kind]}), 404
    if not ok:
        return jsonify({'error': 'delete_failed', 'message': err}), 400
    return jsonify({'success': True, 'po': _po_summary_for_response(project_id)})
