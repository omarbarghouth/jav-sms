"""The "Implementation of Mitigations Responsibilities" table.

Built on every request from the assessment rows and their linked Action records. Manager, due date,
Action ID and status come from the Action only; nothing is typed or stored a second time.
"""
from flask import abort, flash, redirect, render_template, url_for

import risk_register
from models import db, Action, RARow, RiskAssessment


def linked_action(row):
    mit = risk_register.mitigation_for(row)
    act = db.session.get(Action, mit.action_id) if mit and mit.action_id else None
    if not act:                       # an action raised for this row without the back-reference
        ids = [a.id for a in risk_register._lineage(row.assessment)]
        act = Action.query.filter(Action.source == 'Risk Assessment', Action.linked_ref_id.in_(ids),
                                  Action.description.like(f'%] Seq {row.seq_num}:%')) \
            .order_by(Action.created_at.desc()).first()
    return mit, act


def _line(seq, text, act, row_id):
    return dict(seq=seq, mitigation=text, row_id=row_id, action_id=act.id if act else '',
                manager=(act.sag_member or act.owner or '') if act else '',
                due=(act.due_date or '') if act else '', status=(act.status or 'Open') if act else '')


def responsibilities(ra):
    out, seen = [], set()
    for row in ra.rows:
        mit, act = linked_action(row)
        text = (row.further_mitigations or (mit.mitigation if mit else '') or '').strip()
        if text:
            out.append(_line(row.seq_num, text, act, row.id))
            seen.add(str(row.seq_num))
    for mit in ra.mitigations:        # recorded mitigations whose row text is gone
        if (mit.hazard_seq or '') not in seen:
            act = db.session.get(Action, mit.action_id) if mit.action_id else None
            out.append(_line(mit.hazard_seq, mit.mitigation or '', act, None))
    return out


def fragment(ra_id):
    ra = db.session.get(RiskAssessment, ra_id) or abort(404)
    resp = render_template('risk/_ra_responsibilities_table.html', ra=ra)
    return resp, 200, {'Cache-Control': 'no-store'}


def create_action(ra_id, row_id):
    row = db.session.get(RARow, row_id)
    if not row or row.assessment_id != ra_id:
        abort(404)
    text = (row.further_mitigations or '').strip()
    mit, act = linked_action(row)
    if act and mit and mit.action_id != act.id:
        mit.action_id = act.id        # link what exists; never a second action
    elif not act and text:
        risk_register.ensure_action(row, text, mit.responsible_manager if mit else '', mit.due_date if mit else '')
    db.session.commit()
    flash('Action linked.', 'success')
    return redirect(url_for('ra_detail', ra_id=ra_id) + '#responsibilities')


def init_app(app, require_login):
    app.add_url_rule('/risk-assessments/<ra_id>/responsibilities', 'ra_responsibilities_fragment',
                     require_login(fragment))
    app.add_url_rule('/risk-assessments/<ra_id>/rows/<int:row_id>/create-action', 'ra_create_action',
                     require_login(create_action), methods=['POST'])
    app.jinja_env.globals['ra_responsibilities'] = responsibilities
