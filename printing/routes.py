"""Addresses of the new reports. The pages that existed keep their old addresses."""
import io

from flask import abort, flash, redirect, request, send_file, session, url_for

from models import db, Action, ASRReport, Hazard, HazardReport, Investigation, RiskAssessment
from . import layouts, records

KINDS = {'hazard-report': HazardReport, 'asr': ASRReport, 'hazard': Hazard, 'risk-assessment': RiskAssessment,
         'action': Action, 'investigation': Investigation}


def _user():
    return session.get('admin_name') or session.get('admin_user') or 'AviaS user'


def _send(data, name):
    safe = ''.join(ch if ch.isalnum() or ch in '-_.' else '-' for ch in name)
    resp = send_file(io.BytesIO(data), mimetype='application/pdf', download_name=f'{safe}.pdf',
                     as_attachment=request.args.get('view') != '1')
    resp.headers['Cache-Control'] = 'private, no-store'
    return resp


def _start(kind, rid):
    """The record a report starts from, only if this person may open it."""
    rec = db.session.get(KINDS[kind], rid) if kind in KINDS else None
    if rec is None:
        abort(404)
    if not records.may_open(rec):
        abort(403)
    return rec


def single(kind, rid):
    rec = _start(kind, rid)
    make = {'hazard-report': layouts.hazard_report, 'asr': layouts.air_safety_report,
            'investigation': layouts.investigation, 'risk-assessment': layouts.assessment,
            'action': layouts.corrective_action}[kind]
    ref = getattr(rec, 'control_number', None) or rec.id
    return _send(make(rec, _user()), str(ref))


def integrated(kind, rid):
    rec = _start(kind, rid)
    if kind in ('hazard-report', 'asr'):
        chain = records.chain(report=rec)
    elif kind == 'hazard':
        chain = records.chain(hazard=rec)
    elif kind == 'risk-assessment':
        chain = records.chain(assessment=rec)
    else:
        hazard = records.hazard_of_action(rec)
        chain = records.chain(hazard=hazard) if hazard is not None else records.Chain()
        if rec.id not in [a.id for a in chain.actions]:
            chain.actions.append(rec)
    ref = getattr(rec, 'control_number', None) or rec.id
    try:
        data = layouts.integrated(chain, str(ref), layouts.department(chain.hazard or rec) if kind != 'asr'
                                  else layouts.department(chain.hazard) if chain.hazard else 'Not recorded',
                                  _user(), with_evidence=request.args.get('evidence') != '0',
                                  with_history=request.args.get('history') != '0')
    except layouts.EvidencePageError as e:
        flash(f'⚠ {e}', 'error')
        return redirect(request.referrer or url_for('dashboard'))
    return _send(data, f'{ref}-full-record')


def init_app(app, require_login):
    app.add_url_rule('/pdf/integrated/<kind>/<rid>', 'pdf_integrated', require_login(integrated))
