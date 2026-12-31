"""One workflow for every safety report (Hazard, ASR, Voluntary, Confidential).

Every report has one record in hazard_reports; the workflow lives there. The original
ASR / Voluntary / Confidential record keeps what the reporter wrote.

    Submitted -> Safety decision -> (risk assessment) -> actions -> Safety closes
                              \-> Rejected

Reading a state never writes. Status is stored only from an explicit workflow action
(refresh), and nothing here ever changes an action.
"""
from datetime import date, datetime

from flask import abort, flash, redirect, request, session, url_for

import rbac
from models import (db, Action, ASRReport, ConfidentialReport, Hazard, HazardReport, Investigation,
                    RAMitigation, ReportReview, Risk, RiskAssessment, VoluntaryReport)

CLOSED = ('Closed', 'Safety Closure')
FINISHED = CLOSED + ('Rejected',)
WAITING_VERIFY = ('Mitigation Implemented', 'Under Safety Review', 'Effectiveness Verification')
RA_COMPLETE = ('Approved', 'Closed')
ORIGINALS = {'Voluntary': VoluntaryReport, 'Confidential': ConfidentialReport}

# stored status -> (what the screen says, colour)
LABELS = {
    'Submitted':              ('Awaiting Safety review', 'b-yellow'),
    'Under Review':           ('Under Safety review', 'b-yellow'),
    'Risk Assessment Open':   ('Risk assessment', 'b-blue'),
    'Investigation Open':     ('Investigation', 'b-blue'),
    'Assigned':               ('Action in progress', 'b-blue'),
    'Mitigation In Progress': ('Waiting for verification', 'b-purple'),
    'Awaiting Closure':       ('Ready to close', 'b-purple'),
    'Closed':                 ('Closed', 'b-green'),
    'Safety Closure':         ('Closed', 'b-green'),
    'Rejected':               ('Rejected', 'b-gray'),
}


def label(status, reporter=False):
    """The words shown for a stored status. The reporter sees 'Submitted', Safety sees the task."""
    if reporter and status == 'Submitted':
        return 'Submitted'
    return LABELS.get(status, (status or 'Submitted', 'b-gray'))[0]


def badge(status):
    return LABELS.get(status, ('', 'b-gray'))[1]


def is_safety():
    """May review, decide, reject and close reports."""
    return rbac.has('reports.manage') and rbac.has('tasks.view_all')


def actor():
    return session.get('admin_name') or session.get('admin_user') or 'Safety'


# -- what is linked ------------------------------------------------------------

def hazard_of(r):
    return db.session.get(Hazard, r.hazard_id) if r.hazard_id else None


def review(r):
    """Safety's latest accept / reject decision, or None."""
    return ReportReview.query.filter(
        ReportReview.report_ref == r.id, ReportReview.decision.in_(('accepted', 'rejected')),
        # record numbers can be reused after a deletion: ignore rows older than this report
        ReportReview.decided_at >= (r.created_at or datetime.min)).order_by(ReportReview.id.desc()).first()


def history(r):
    return ReportReview.query.filter(
        ReportReview.report_ref == r.id,
        ReportReview.decided_at >= (r.created_at or datetime.min)).order_by(ReportReview.id).all()


def assessment(r):
    if not r.hazard_id:
        return None
    return RiskAssessment.query.filter(RiskAssessment.hazard_id == r.hazard_id,
                                       RiskAssessment.status != 'Archived') \
        .order_by(RiskAssessment.id.desc()).first()


def original(r):
    """The ASR / Voluntary / Confidential record this report came from, or None."""
    if r.report_type == 'ASR':
        return ASRReport.query.filter_by(hazard_id=r.hazard_id).first() if r.hazard_id else None
    model, h = ORIGINALS.get(r.report_type), hazard_of(r)
    if not model or not h or not h.linked_report_id:
        return None
    return model.query.filter_by(ref_number=h.linked_report_id).order_by(model.id.desc()).first()


def copy_of(rec):
    """The workflow record of an original ASR / Voluntary / Confidential report, or None."""
    if isinstance(rec, ASRReport):
        if not rec.hazard_id:
            return None
        return HazardReport.query.filter_by(hazard_id=rec.hazard_id).first()
    kind = 'Voluntary' if isinstance(rec, VoluntaryReport) else 'Confidential'
    if not rec.ref_number:
        return None
    return HazardReport.query.join(Hazard, Hazard.id == HazardReport.hazard_id) \
        .filter(Hazard.linked_report_id == rec.ref_number, HazardReport.report_type == kind).first()


def actions(r):
    """Every action tied to the report: by hazard, by report number, or by its risk assessment."""
    found = {}
    if r.hazard_id:
        for a in Action.query.filter_by(hazard_id=r.hazard_id).all():
            found[a.id] = a
    orig = original(r)
    refs = [r.id] + [x for x in (getattr(orig, 'ref_number', None), getattr(orig, 'id', None)) if isinstance(x, str)]
    for a in Action.query.filter(Action.linked_ref_id.in_(refs)).all():
        found[a.id] = a
    ra = assessment(r)
    if ra:
        for m in RAMitigation.query.filter_by(assessment_id=ra.id).all():
            a = db.session.get(Action, m.action_id) if m.action_id else None
            if a:
                found[a.id] = a
    return sorted(found.values(), key=lambda a: a.id)


def open_investigations(r):
    if not r.hazard_id:
        return []
    return [i for i in Investigation.query.filter_by(hazard_id=r.hazard_id).all()
            if i.status not in ('Closed', 'Completed')]


def ra_required(r):
    """True / False once Safety has decided; True for older reports that already have an assessment."""
    d = review(r)
    if d and d.decision == 'accepted':
        return bool(d.ra_required)
    return True if assessment(r) else None


def ra_not_needed(hazard_id):
    """True when every report on this hazard was rejected or accepted without an assessment."""
    reports = HazardReport.query.filter_by(hazard_id=hazard_id).all()
    decisions = [review(r) for r in reports]
    return bool(reports) and all(d and (d.decision == 'rejected' or d.ra_required is False) for d in decisions)


def undecided(hazard_id):
    """Open reports on this hazard that still have no Safety decision."""
    return [r for r in HazardReport.query.filter_by(hazard_id=hazard_id).all()
            if r.status not in FINISHED and not review(r) and not assessment(r)]


# -- closing -------------------------------------------------------------------

def blockers(r):
    """Everything that still stops this report from being closed, in plain words."""
    out = []
    d, ra = review(r), assessment(r)
    required = ra_required(r)
    if not d:
        out.append('Record the Safety decision: is a risk assessment required?')
    for i in open_investigations(r):
        out.append(f'Investigation {i.id} is still open.')
    for a in actions(r):
        who = a.sag_member or a.owner or 'nobody'
        if a.status != 'Closed':
            out.append(f'Action {a.id} is still "{a.status}" (assigned to {who}).')
        elif not (a.verified_by or '').strip():
            out.append(f'Action {a.id} was closed without a recorded verification.')
        elif a.effectiveness == 'Ineffective':
            out.append(f'Action {a.id} was verified as ineffective.')
    if required:
        if not ra:
            out.append('A risk assessment is required and has not been created.')
        elif ra.status not in RA_COMPLETE:
            out.append(f'Risk assessment {ra.control_number or ra.id} is "{ra.status}". It must be closed first.')
        risks = Risk.query.filter_by(hazard_id=r.hazard_id).all() if r.hazard_id else []
        if ra:
            if not any(x.initial_risk_index for x in risks):
                out.append('The initial risk rating is missing.')
            elif not any(x.residual_risk_index for x in risks):
                out.append('The residual risk after mitigation is missing.')
            elif any((x.residual_tolerance or '').upper() == 'INTOLERABLE' for x in risks):
                out.append('The residual risk is still intolerable. Add controls.')
    return out


# -- the current state (read only) ---------------------------------------------

def state(r):
    """dict(status, next, who). Nothing is written."""
    def s(status, nxt, who='Safety Department'):
        return dict(status=status, next=nxt, who=who)

    if r.status in CLOSED:
        return s('Closed', 'No further action.')
    d = review(r)
    if r.status == 'Rejected' or (d and d.decision == 'rejected'):
        return s('Rejected', 'No further action.')
    h = hazard_of(r)
    if h and h.status == 'Closed':
        return s('Closed', 'No further action.')
    ra, open_acts = assessment(r), [a for a in actions(r) if a.status != 'Closed']
    if not d and not ra and not open_acts:
        return s('Submitted', 'Safety: review the report and decide.')
    if open_investigations(r):
        return s('Investigation Open', 'Complete the investigation.', 'Investigation team')
    if ra_required(r) and (not ra or ra.status not in RA_COMPLETE):
        return s('Risk Assessment Open', 'Complete and close the risk assessment.' if ra
                 else 'Create the risk assessment.')
    if open_acts:
        verify = [a for a in open_acts if a.status in WAITING_VERIFY]
        if verify:
            return s('Mitigation In Progress', f'Safety: verify action {verify[0].id}.')
        a = open_acts[0]
        who = a.sag_member or a.owner or 'Action owner'
        return s('Assigned', f'{who}: implement action {a.id}.', who)
    if not d:
        return s('Under Review', 'Safety: record the decision.')
    left = blockers(r)
    return s('Awaiting Closure', left[0] if left else 'Safety: close the report.')


def refresh(hazard_id):
    """Store the current state after an explicit workflow action. The caller commits."""
    if not hazard_id:
        return
    for r in HazardReport.query.filter_by(hazard_id=hazard_id).all():
        r.status = state(r)['status']
        _mirror(r)


def _mirror(r):
    """Keep the original Voluntary / Confidential record in step (its column holds 20 characters)."""
    if r.report_type not in ORIGINALS:
        return
    o = original(r)
    if o is not None:
        o.status = r.status if r.status in ('Submitted', 'Closed', 'Rejected') else 'Under Review'


# -- decisions -----------------------------------------------------------------

def _record(r, decision, required=None, reason=''):
    db.session.add(ReportReview(report_ref=r.id, hazard_id=r.hazard_id, decision=decision,
                                ra_required=required, reason=reason or None,
                                decided_by=actor(), decided_at=datetime.utcnow()))
    db.session.flush()


def decide(r, choice, reason):
    """choice: 'required', 'not_required' or 'reject'. Returns an error message, or None."""
    reason = (reason or '').strip()[:4000]
    if state(r)['status'] in ('Closed', 'Rejected'):
        return 'This report is already finished.'
    if choice not in ('required', 'not_required', 'reject'):
        return 'Choose whether a risk assessment is required.'
    if choice == 'not_required' and not reason:
        return 'Write why a risk assessment is not required.'
    if choice == 'reject' and not reason:
        return 'Write why the report is rejected.'
    if choice != 'required' and assessment(r):
        return 'This report already has a risk assessment.'
    if choice == 'reject' and any(a.status != 'Closed' for a in actions(r)):
        return 'This report has open actions, so it cannot be rejected.'
    h = hazard_of(r)
    if choice == 'reject':
        _record(r, 'rejected', None, reason)
        r.status = 'Rejected'
        if h:
            h.status = 'Closed'
        _mirror(r)
        return None
    _record(r, 'accepted', choice == 'required', reason)
    if h and h.status == 'Open':
        h.status = 'Under Assessment'
    db.session.flush()
    refresh(r.hazard_id) if r.hazard_id else setattr(r, 'status', state(r)['status'])
    return None


def close(r, notes, accept_risk):
    """Safety closes the report. Returns the list of blockers; empty means it was closed."""
    if state(r)['status'] in ('Closed', 'Rejected'):
        return ['This report is already finished.']
    left = blockers(r)
    h = hazard_of(r)
    required = ra_required(r)
    if not left and required and h and not h.risk_accepted_by and not accept_risk:
        left = ['Tick "I accept the residual risk" to close.']
    if left:
        return left
    if required and h and not h.risk_accepted_by:
        h.risk_accepted_by, h.risk_accepted_date = actor(), date.today().isoformat()
        h.acceptance_notes = notes or h.acceptance_notes
    _record(r, 'closed', required, notes)
    for rep in (HazardReport.query.filter_by(hazard_id=r.hazard_id).all() if r.hazard_id else [r]):
        rep.status = 'Closed'
        _mirror(rep)
    if h:
        h.status = 'Closed'
    return []


# -- Safety's queue ------------------------------------------------------------

def _open_reports():
    return HazardReport.query.filter(db.or_(HazardReport.status.is_(None),
                                            HazardReport.status.notin_(FINISHED))) \
        .order_by(HazardReport.created_at)


def _undecided_query():
    decided = db.session.query(ReportReview.report_ref)
    assessed = db.session.query(RiskAssessment.hazard_id).filter(RiskAssessment.hazard_id.isnot(None))
    return _open_reports().filter(HazardReport.id.notin_(decided),
                                  db.or_(HazardReport.hazard_id.is_(None),
                                         HazardReport.hazard_id.notin_(assessed)))


def unregistered():
    """Reports saved before every channel registered them: original exists, no workflow record."""
    linked = {(k, ref) for k, ref in db.session.query(HazardReport.report_type, Hazard.linked_report_id)
              .join(Hazard, Hazard.id == HazardReport.hazard_id)}
    with_asr = {hid for (hid,) in db.session.query(HazardReport.hazard_id).filter(HazardReport.hazard_id.isnot(None))}
    out = [('asr', a.id, a) for a in ASRReport.query.all() if not a.hazard_id or a.hazard_id not in with_asr]
    for kind, model in ORIGINALS.items():
        out += [(kind.lower(), o.ref_number, o) for o in model.query.filter(
            db.or_(model.status.is_(None), model.status != 'Closed')).all() if (kind, o.ref_number) not in linked]
    return out


def queue():
    """(waiting for a decision, ready to close, never registered) for the Safety Review page."""
    if not is_safety():
        return [], [], []
    waiting = [r for r in _undecided_query().all() if state(r)['status'] == 'Submitted']
    decided = db.session.query(ReportReview.report_ref).filter(ReportReview.decision == 'accepted')
    ready = [r for r in _open_reports().filter(HazardReport.id.in_(decided)).all()
             if state(r)['status'] == 'Awaiting Closure']
    return waiting, ready, unregistered()


def waiting_count():
    return _undecided_query().count() + len(unregistered()) if is_safety() else 0


# -- routes --------------------------------------------------------------------

def init_app(app, require_login, register_original, after_change):
    def _report(rid):
        if not is_safety():
            abort(403)
        return db.get_or_404(HazardReport, rid)

    def _back(rid):
        return redirect(url_for('hazard_report_detail', rid=rid))

    def decision(rid):
        r = _report(rid)
        choice = request.form.get('choice', '')
        error = decide(r, choice, request.form.get('reason', ''))
        if error:
            db.session.rollback()
            flash(error, 'error')
        else:
            db.session.commit()
            after_change(r, 'Rejected' if choice == 'reject' else 'Under Review')
            flash('Report rejected.' if choice == 'reject' else 'Decision recorded.', 'success')
        return _back(rid)

    def register(kind, ref):
        if not is_safety():
            abort(403)
        match = next((o for k, i, o in unregistered() if k == kind and i == ref), None)
        if match is None:
            abort(404)
        rid = register_original(match)
        flash('Report added to the workflow. Record your decision.', 'success')
        return _back(rid)

    app.add_url_rule('/hazard-reports/<rid>/decision', 'report_decision', require_login(decision), methods=['POST'])
    app.add_url_rule('/safety-review/register/<kind>/<ref>', 'report_register', require_login(register),
                     methods=['POST'])
    app.jinja_env.globals.update(report_queue=queue, report_waiting=waiting_count, report_state=state,
                                 report_label=label, report_badge=badge, report_copy=copy_of)
