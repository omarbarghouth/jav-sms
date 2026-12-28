"""Upload an existing risk assessment, check what was read from it, and save it.

The review page posts the same field names as the normal new-assessment form, and saving runs that same
view, so the matrix, the calculations, the actions and the approval steps are the existing ones.
The uploaded file is kept in permanent storage and linked to the assessment it produced.
"""
import io
import re
import uuid
from datetime import date

from flask import abort, current_app, flash, redirect, render_template, request, send_file, session, url_for

import ra_extract
import storage
from models import db, AuditFile, Department, Hazard, RiskAssessment

PENDING, SOURCE = 'ra_import', 'ra_source'
ROW_NAMES = (('activity', 'activity'), ('generic_hazard', 'generic_hazard'), ('specific', 'specific'),
             ('consequences', 'consequences'), ('defenses', 'defenses'), ('mitigations', 'mitigations'),
             ('lik_i', 'lik_i'), ('sev_i', 'sev_i'), ('lik_r', 'lik_r'), ('sev_r', 'sev_r'),
             ('manager', 'resp_manager'), ('due', 'due_date'))
REQUIRED = (('title', 'Title'), ('department_id', 'Department'), ('responsible_name', 'Responsible person'),
            ('assessment_date', 'Assessment date'))
_tolerance = None


def _uploader():
    return session.get('admin_name') or session.get('admin_user') or ''


def _pending(token):
    """The file of an import in progress, for the person who uploaded it."""
    rec = AuditFile.query.filter_by(entity=PENDING, entity_id=token).first()
    if not rec or rec.uploaded_by != _uploader()[:100]:
        abort(404)
    return rec


def _page(token, rec, data, errors=()):
    departments = Department.query.order_by(Department.name).all()
    fields = data['fields']
    wanted = (fields.get('department') or '').strip().lower()
    if wanted and not fields.get('department_id'):
        match = [d for d in departments if wanted in ((d.name or '').lower(), (d.code or '').lower())]
        if match:
            fields['department_id'] = str(match[0].id)
        else:
            data['notes'].append(f'The document names the department "{fields["department"]}", which AviaS does '
                                 'not have. Choose the department.')
    ref = fields.get('control_number')
    if ref and RiskAssessment.query.filter_by(control_number=ref).first():
        data['notes'].append(f'Reference {ref} already exists in AviaS. Leave it empty to get a new number, '
                             'or check that this document was not imported before.')
    return render_template('risk/ra_import.html', token=token, file=rec, data=data, fields=fields,
                           departments=departments, errors=errors, labels=ra_extract.FIELD_LABELS,
                           hazards=Hazard.query.order_by(Hazard.id.desc()).limit(200).all())


def upload():
    if request.method == 'GET':
        return render_template('risk/ra_import.html', token=None)
    f = request.files.get('document')
    if not f or not f.filename:
        flash('Choose a PDF or Word file first.', 'error')
        return redirect(url_for('ra_import'))
    name = f.filename.replace('\\', '/').split('/')[-1][:180]
    raw = f.read(ra_extract.MAX_BYTES + 1)
    try:
        data = ra_extract.extract(name, raw, _tolerance)
    except ra_extract.Rejected as e:
        flash(str(e), 'error')
        return redirect(url_for('ra_import'))
    except Exception:
        current_app.logger.exception('risk assessment import failed')
        flash('The document could not be processed. Nothing was saved.', 'error')
        return redirect(url_for('ra_import'))
    token = uuid.uuid4().hex
    storage.keep(raw, f'{token}_{name}', entity=PENDING, entity_id=token, uploaded_by=_uploader(),
                 content_type='application/pdf' if data['kind'] == 'pdf' else
                 'application/vnd.openxmlformats-officedocument.wordprocessingml.document')
    db.session.commit()
    return review(token)


def review(token):
    rec = _pending(token)
    try:
        data = ra_extract.extract(rec.filename, storage.content(rec), _tolerance)
    except (ra_extract.Rejected, storage.Unavailable) as e:
        flash(str(e), 'error')
        return redirect(url_for('ra_import'))
    return _page(token, rec, data)


def confirm(token):
    rec = _pending(token)
    f = request.form
    errors = [f'{label} is needed.' for name, label in REQUIRED if not f.get(name, '').strip()]
    rows, n = [], 1
    while f'activity_{n}' in f:
        row = {key: f.get(f'{field}_{n}', '') for key, field in ROW_NAMES}
        row['comments'], row['notes'] = '', []
        rows.append(row)
        n += 1
    for n, row in enumerate(rows, 1):
        if not row['activity'].strip():
            errors.append(f'Row {n}: the activity is needed.')
        if row['lik_i'] not in ('1', '2', '3', '4', '5') or row['sev_i'] not in ('A', 'B', 'C', 'D', 'E'):
            errors.append(f'Row {n}: choose the initial likelihood and severity.')
        if bool(row['lik_r']) != bool(row['sev_r']):
            errors.append(f'Row {n}: give both residual likelihood and severity, or neither.')
    if not rows:
        errors.append('Add at least one hazard row.')
    if errors:
        data = dict(kind='', fields=dict(f.items()), rows=rows, notes=[], unused=[], scanned=False)
        return _page(token, rec, data, errors)
    # the existing new-assessment view reads this request and does the saving
    response = current_app.view_functions['new_ra']()
    target = getattr(response, 'location', '') or ''
    found = re.search(r'/risk-assessments/([^/?#]+)', target)
    ra = db.session.get(RiskAssessment, found.group(1)) if found else None
    if ra:
        rec.entity, rec.entity_id = SOURCE, ra.id
        db.session.commit()
        flash(f'The uploaded document is attached to {ra.control_number} as its source.', 'success')
    return response


def cancel(token):
    rec = _pending(token)
    db.session.delete(rec)
    db.session.commit()
    flash('Import cancelled. Nothing was created.', 'success')
    return redirect(url_for('ra_import'))


def _send(rec):
    inline = request.args.get('view') and rec.content_type == 'application/pdf'
    try:
        data = storage.content(rec)
    except storage.Unavailable:
        abort(404)
    resp = send_file(io.BytesIO(data), mimetype=rec.content_type, as_attachment=not inline,
                     download_name=rec.filename)
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    return resp


def pending_file(token):
    return _send(_pending(token))


def source_file(ra_id, fid):
    rec = AuditFile.query.filter_by(id=fid, entity=SOURCE, entity_id=ra_id).first() or abort(404)
    return _send(rec)


def sources(ra):
    return AuditFile.query.filter_by(entity=SOURCE, entity_id=ra.id).order_by(AuditFile.id).all()


def init_app(app, require_login, get_tolerance):
    global _tolerance
    _tolerance = get_tolerance
    add = app.add_url_rule
    add('/risk-assessments/import', 'ra_import', require_login(upload), methods=['GET', 'POST'])
    add('/risk-assessments/import/<token>', 'ra_import_confirm', require_login(confirm), methods=['POST'])
    add('/risk-assessments/import/<token>/cancel', 'ra_import_cancel', require_login(cancel), methods=['POST'])
    add('/risk-assessments/import/<token>/file', 'ra_import_file', require_login(pending_file))
    add('/risk-assessments/<ra_id>/source/<int:fid>', 'ra_source_file', require_login(source_file))
    app.jinja_env.globals.update(ra_sources=sources, today_iso=lambda: date.today().isoformat())
