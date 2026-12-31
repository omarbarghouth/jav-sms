"""Investigation module, Part 1: who may change what, cancellation, closure
checks, the audit trail and the upload limit.

One set of rules, checked on the server before every request, whichever page or
form the request comes from. Actions, tasks and risk assessments are the existing
ones; this file only decides who may act on those that belong to an investigation.

Safety authority: the built-in `admin` account and holders of the Safety Manager role.
"""
import json
import re
from datetime import date, datetime

from flask import flash, jsonify, redirect, request, session, url_for
from sqlalchemy import event, inspect

import investigation_models as IM
import rbac
from models import (Action, ASRReport, GovernanceAuditLog, Hazard, HazardReport, Investigation,
                    InvestigationEvent, RiskAssessment, TaskAssignment, User, db)

MAX_FILE_MB = 50
ALLOWED_EXT = {'pdf', 'docx', 'xlsx', 'png', 'jpg', 'jpeg', 'gif', 'mp4', 'mov'}
WORKING = {'Open', 'Assigned', 'In Progress', 'Returned', 'Overdue'}       # still with the implementer
SUBMITTED = {'Mitigation Implemented', 'Under Safety Review'}
DECIDED = {'Effectiveness Verification', 'Closed'}
RA_OFFICIAL = {'Active', 'Approved', 'Closed', 'Archived'}


# ── Who the person is ────────────────────────────────────────────────────────

def is_safety(u=None):
    u = u or rbac.current_user()
    if u is None or not u.is_active:
        return False
    if (u.username == 'admin' and u.role == 'admin') or u.role == 'safety_manager':
        return True
    return any('safety_manager' in (r.key, r.base_type) for r, _ in rbac.user_roles(u))


def _names(u):
    return {(u.username or '').strip().lower(), (u.full_name or '').strip().lower()} - {''}


def is_member(inv, u=None):
    """Named lead investigator or supporting investigator."""
    u = u or rbac.current_user()
    if u is None or not u.is_active or inv is None:
        return False
    if (inv.investigator or '').strip().lower() in _names(u):
        return True
    if IM.InvestigationTeam.query.filter_by(investigation_id=inv.id, user_id=u.id).first():
        return True
    d = IM.InvestigationDetail.query.filter_by(investigation_id=inv.id).first()
    return bool(d and d.lead_user_id == u.id)


def can_access(inv, u=None):
    u = u or rbac.current_user()
    return is_safety(u) or is_member(inv, u)


def is_own(action, u):
    return any((getattr(action, f) or '').strip().lower() in _names(u) for f in ('owner', 'sag_member'))


def investigation_of(action):
    """The investigation an action belongs to, or None."""
    if action is None or not action.linked_ref_id:
        return None
    return db.session.get(Investigation, action.linked_ref_id)


def is_investigation_action(action):
    return action is not None and ((action.source or '') == 'Investigation' or investigation_of(action) is not None)


def may_decide(action):
    """May this person verify, return or close this action? (template and server)"""
    u = rbac.current_user()
    if u is None:
        return False
    if is_investigation_action(action):
        return is_safety(u) and not is_own(action, u)
    return rbac.has('actions.verify')


def _investigation_hazard(hazard_id):
    return bool(hazard_id) and Investigation.query.filter(
        Investigation.hazard_id == hazard_id, Investigation.status != 'Cancelled').first() is not None


# ── Tasks (called by tasks.py so the buttons and the server agree) ───────────

def task_allowed(task, what):
    """what: 'review' or 'reassign'. True for every task that is not an investigation's."""
    u = rbac.current_user()
    if task.source_type == 'investigation' or task.record_type == 'investigation' and task.source_type == 'manual':
        return is_safety(u)
    if task.source_type == 'action':
        action = db.session.get(Action, task.source_id)
        if is_investigation_action(action):
            if what == 'review':
                return is_safety(u)
            # the responsible department's manager may pass the work to one of their people
            return is_safety(u) or action.department_id in rbac.managed_departments(u)
    return True


def assign_allowed(kind, obj):
    if kind == 'investigation' or (kind == 'action' and is_investigation_action(obj)):
        return is_safety()
    return True


# ── Request rules ────────────────────────────────────────────────────────────

NOT_SAFETY = 'Only the Safety Department can do this.'
NOT_MEMBER = 'This investigation is open to the Safety Department and its investigation team only.'
OWN_WORK = 'You cannot verify your own action. Another Safety user must do it.'


def _changed(form, name, current):
    value = form.get(name)
    if value is None:
        return False
    return value.replace('\r\n', '\n').strip() != str(current if current is not None else '').replace('\r\n', '\n').strip()


def _investigation_rule(iid, what, u, method, form):
    inv = db.session.get(Investigation, iid)
    if inv is None:
        return None
    if method == 'POST' and inv.status == 'Cancelled':
        return 'This investigation is cancelled. Its records can be read but not changed.'
    if what in ('close', 'notify', 'assign-action', 'cancel'):
        return None if is_safety(u) else NOT_SAFETY
    if not can_access(inv, u):
        return NOT_MEMBER
    if what == 'edit' and method == 'POST' and not is_safety(u):
        if _changed(form, 'investigator', inv.investigator) or _changed(form, 'department_id', inv.department_id):
            return 'Only the Safety Department assigns investigators and the department.'
    return None


def _update_action_rule(action, u, form):
    new = form.get('status', action.status)
    moves = new != action.status
    if not is_investigation_action(action):
        # no skipping the review: verification needs the verify permission and a second person
        if moves and (new == 'Effectiveness Verification' or action.status in DECIDED):
            if not rbac.has('actions.verify'):
                return 'Only a reviewer can verify or reopen this action.'
            if new == 'Effectiveness Verification' and is_own(action, u):
                return 'You cannot verify your own action.'
        return None
    if is_safety(u):
        verifying = (moves and new in DECIDED | {'Returned'}) or any(
            _changed(form, f, getattr(action, f)) and form.get(f).strip()
            for f in ('verified_by', 'verified_date', 'effectiveness', 'closure_by'))
        return OWN_WORK if verifying and is_own(action, u) else None
    if not (is_own(action, u) or action.department_id in rbac.managed_departments(u)):
        return 'This action is not assigned to you or your department.'
    if action.status not in WORKING:
        return 'This action is with the Safety Department now.'
    if moves and new not in WORKING | SUBMITTED:
        return 'Submit the action for Safety review. Only Safety can verify or close it.'
    for field in ('owner', 'sag_member', 'department_id', 'due_date', 'priority', 'description',
                  'assigned_by', 'verified_by', 'verified_date', 'effectiveness', 'effectiveness_review',
                  'closure_by', 'safety_reviewer', 'safety_review_notes'):
        if _changed(form, field, getattr(action, field)) and form.get(field).strip():
            return 'You can report your implementation and evidence. Safety changes the assignment and review.'
    return None


def _removable(action):
    """An assignment made by mistake: nothing has been done on it."""
    return action.status in ('Open', 'Assigned') and not (
        action.evidence or action.evidence_filename or action.corrective_description)


def _linked_to_investigation(hazard_id, report_id):
    if Investigation.query.filter_by(linked_report_id=report_id).first() or _investigation_hazard(hazard_id):
        return True
    rows = Action.query.filter(db.or_(Action.linked_ref_id == report_id,
                                      Action.hazard_id == hazard_id if hazard_id else db.false())).all()
    return any(is_investigation_action(a) for a in rows)


def _assessment_rule(ra, what, u, form):
    if not _investigation_hazard(ra.hazard_id) or is_safety(u):
        return None
    official = 'This assessment belongs to an investigation. Only the Safety Department can approve or change its approval.'
    if what in ('submit', 'close', 'reactivate', 'reassess'):
        return official
    if ra.status in ('Approved', 'Closed', 'Archived'):
        return official
    if what == 'update':
        if (_changed(form, 'status', ra.status) and form.get('status') in RA_OFFICIAL) \
                or any(_changed(form, f, getattr(ra, f)) and form.get(f).strip()
                       for f in ('management_acceptance', 'acceptance_date', 'approved_by_name')):
            return official
    return None


def refusal(path, method, form, u):
    """Why this person may not make this request, or None."""
    write = method == 'POST'
    if path == '/investigations/new':
        return None if is_safety(u) else NOT_SAFETY
    m = re.match(r'^/investigations/(?!export-excel$)([^/]+)(?:/([a-z-]+))?$', path) \
        or re.match(r'^/pdf/(investigation)/([^/]+)$', path)
    if m:
        if m.group(1) == 'investigation' and path.startswith('/pdf/'):
            return _investigation_rule(m.group(2), 'print', u, method, form)
        return _investigation_rule(m.group(1), m.group(2) or 'view', u, method, form)
    m = re.match(r'^/enforcement/investigation-timelines/([^/]+)/', path)
    if m:
        return _investigation_rule(m.group(1), 'edit', u, method, {})
    if re.match(r'^/delete/investigation/', path):
        return None if is_safety(u) else NOT_SAFETY
    if not write:
        return None

    if path == '/actions/new':
        ref = (form.get('linked_ref_id') or form.get('ref') or '').strip()
        if form.get('source') == 'Investigation' or (ref and db.session.get(Investigation, ref)):
            if ref and db.session.get(Investigation, ref) and db.session.get(Investigation, ref).status == 'Cancelled':
                return 'This investigation is cancelled.'
            return None if is_safety(u) else 'Only the Safety Department creates investigation actions.'
        return None
    m = re.match(r'^/actions/([^/]+)/update$', path)
    if m:
        action = db.session.get(Action, m.group(1))
        return _update_action_rule(action, u, form) if action else None
    m = re.match(r'^/(?:enforcement/verify-action|safety-review)/([^/]+)$', path)
    if m:
        action = db.session.get(Action, m.group(1))
        if is_investigation_action(action):
            return NOT_SAFETY if not is_safety(u) else OWN_WORK if is_own(action, u) else None
        return OWN_WORK if action is not None and is_own(action, u) else None
    m = re.match(r'^/delete/action/([^/]+)$', path)
    if m:
        action = db.session.get(Action, m.group(1))
        if is_investigation_action(action):
            if not is_safety(u):
                return NOT_SAFETY
            if not _removable(action):
                return 'This investigation action has work on it and cannot be deleted.'
        return None

    m = re.match(r'^/delete/(hazard-report|asr)/([^/]+)$', path)
    if m:
        rec = db.session.get(HazardReport if m.group(1) == 'hazard-report' else ASRReport, m.group(2))
        if rec is not None and _linked_to_investigation(rec.hazard_id, rec.id):
            return f'{rec.id} is linked to an investigation and cannot be deleted.'
        return None

    m = re.match(r'^/risk-assessments/([^/]+)/(submit|close|reactivate|reassess|update)$', path)
    if m:
        ra = db.session.get(RiskAssessment, m.group(1))
        return _assessment_rule(ra, m.group(2), u, form) if ra else None
    m = re.match(r'^/ra-wizard/([^/]+)/step/\d+$', path)
    if m and form.get('acceptance') and _investigation_hazard(m.group(1)) and not is_safety(u):
        return 'Only the Safety Department can accept the risk of an investigation assessment.'
    if path == '/risk-assessments/new' and (form.get('management_acceptance') or '') in ('Accepted', 'Conditional'):
        if _investigation_hazard(form.get('hazard_id')) and not is_safety(u):
            return 'Only the Safety Department can accept the risk of an investigation assessment.'
    m = re.match(r'^/hazard-log/([^/]+)/accept-risk$', path) or re.match(r'^/risk-register/([^/]+)/(?:close|reopen)$', path)
    if m and _investigation_hazard(m.group(1)) and not is_safety(u):
        return 'This hazard has an investigation. Only the Safety Department can accept or close its risk.'
    return None


def _sag_refusal(path):
    """The SAG portal has its own sign-in."""
    m = re.match(r'^/sag/(assign|action)/([^/]+)$', path)
    if not m or request.method != 'POST':
        return None
    action = db.session.get(Action, m.group(2))
    if not is_investigation_action(action):
        return None
    if m.group(1) == 'assign':
        return 'Investigation actions are assigned by the Safety Department.'
    return 'This action has already been reviewed by the Safety Department.' if action.status in DECIDED else None


def _file_problem():
    """50 MB a file everywhere; on actions also the file type."""
    if request.method != 'POST' or not request.files:
        return None
    for _, f in request.files.items(multi=True):
        if not f or not f.filename:
            continue
        f.stream.seek(0, 2)
        size = f.stream.tell()
        f.stream.seek(0)
        if size > MAX_FILE_MB * 1024 * 1024:
            return f'{f.filename} is larger than {MAX_FILE_MB} MB. Nothing was saved.'
        if request.path.startswith(('/actions/', '/investigations/')) \
                and f.filename.rsplit('.', 1)[-1].lower() not in ALLOWED_EXT:
            return f'{f.filename}: this file type is not allowed. Nothing was saved.'
    return None


def guard():
    path = request.path.rstrip('/') or '/'
    why = _file_problem() if session.get('admin_logged_in') or session.get('sag_user') else None
    if why is None and path.startswith('/sag/'):
        why = _sag_refusal(path)
    elif why is None and session.get('admin_logged_in'):
        u = rbac.current_user()
        if u is not None:
            why = refusal(path, request.method, request.form, u)
    if why is None:
        return None
    if path.startswith('/api/'):
        return jsonify(status='error', message=why), 403
    flash(f'⚠ {why}', 'error')
    if request.method == 'POST' and request.referrer:
        return redirect(request.referrer)
    return redirect(url_for('investigations') if session.get('admin_logged_in') else url_for('sag_login'))


# ── Closure, cancellation, deletion ──────────────────────────────────────────

def linked_actions(inv):
    return Action.query.filter_by(linked_ref_id=inv.id).order_by(Action.id).all()


def closure_blockers(inv):
    """What still stands between this investigation and closure (actions; more checks in Part 6)."""
    out = []
    for a in linked_actions(inv):
        if a.status != 'Closed':
            out.append(f'{a.id} is not finished (status: {a.status})')
            continue
        if not (a.verified_by or '').strip():
            out.append(f'{a.id} has no implementation verification')
        if (a.effectiveness or '').strip() in ('', 'Ineffective'):
            out.append(f'{a.id} has no satisfactory effectiveness result')
    return out


def is_empty(inv):
    """Only a record opened by mistake may be deleted."""
    if inv.status in ('Closed', 'Cancelled') or (inv.lifecycle_stage or 'Notified') != 'Notified':
        return False
    if any((inv.root_cause, inv.findings, inv.final_findings, inv.recommendations, inv.why1)):
        return False
    if linked_actions(inv) or InvestigationEvent.query.filter_by(investigation_id=inv.id).count() > 1:
        return False
    if TaskAssignment.query.filter(TaskAssignment.record_type == 'investigation', TaskAssignment.record_id == inv.id,
                                   TaskAssignment.work_text.isnot(None), TaskAssignment.work_text != '').first():
        return False
    return not any(model.query.filter_by(investigation_id=inv.id).first() for model in (
        IM.InvestigationDetail, IM.InvestigationTeam, IM.InvestigationEvidence, IM.InvestigationLogEntry,
        IM.InvestigationFinding, IM.InvestigationCause, IM.InvestigationLink, IM.InvestigationActionDetail))


def cancel(iid):
    if not session.get('admin_logged_in'):
        return redirect(url_for('admin_login'))
    inv = db.get_or_404(Investigation, iid)
    back = redirect(url_for('investigation_detail', iid=iid))
    if not is_safety():
        flash(f'⚠ {NOT_SAFETY}', 'error')
        return back
    reason = request.form.get('reason', '').strip()
    if inv.status in ('Closed', 'Cancelled'):
        flash(f'This investigation is already {inv.status.lower()}.', 'error')
        return back
    if len(reason) < 5:
        flash('Write why the investigation is cancelled.', 'error')
        return back
    d = IM.InvestigationDetail.query.filter_by(investigation_id=iid).first()
    if d is None:
        d = IM.InvestigationDetail(investigation_id=iid)
        db.session.add(d)
    d.cancel_reason, d.cancelled_by, d.cancelled_at = reason, session.get('admin_user'), datetime.utcnow()
    inv.status = 'Cancelled'
    db.session.add(InvestigationEvent(
        investigation_id=iid, event_type='cancellation', from_stage=inv.lifecycle_stage,
        to_stage=inv.lifecycle_stage, note=reason, performed_by=session.get('admin_user', 'system')))
    db.session.commit()
    still = [a.id for a in linked_actions(inv) if a.status != 'Closed']
    flash(f'✓ Investigation {iid} cancelled. All records are kept.'
          + (f' These actions stay open: {", ".join(still)}.' if still else ''), 'success')
    return back


def cancellation(inv):
    return IM.InvestigationDetail.query.filter_by(investigation_id=inv.id).first() if inv.status == 'Cancelled' else None


# ── Audit trail ──────────────────────────────────────────────────────────────

_SKIP = {'updated_at', 'created_at'}
_OURS = {m.__tablename__ for m in (
    IM.InvestigationDetail, IM.InvestigationTeam, IM.InvestigationEvidence, IM.InvestigationLogEntry,
    IM.InvestigationFinding, IM.InvestigationCause, IM.InvestigationLink, IM.InvestigationActionDetail,
    IM.ActionVerification)}


def _who():
    try:
        return session.get('admin_user') or session.get('sag_user') or 'system'
    except RuntimeError:
        return 'system'


def _entry(obj, verb):
    """(entity type, id, {field: [old, new]}) for a record we keep a history of, else None."""
    if isinstance(obj, Investigation):
        kind, key = 'Investigation', obj.id
    elif isinstance(obj, Action):
        if not is_investigation_action(obj):
            return None
        kind, key = 'InvestigationAction', obj.id
    elif getattr(obj, '__tablename__', '') in _OURS:
        kind, key = type(obj).__name__, getattr(obj, 'investigation_id', None) or getattr(obj, 'action_id', '')
    else:
        return None
    state, changes = inspect(obj), {}
    for attr in state.mapper.column_attrs:
        if attr.key in _SKIP:
            continue
        if verb == 'Updated':
            history = state.attrs[attr.key].history
            if not history.has_changes():
                continue
            old = history.deleted[0] if history.deleted else None
            new = history.added[0] if history.added else None
            if (old or '') == (new or ''):
                continue
        else:
            value = getattr(obj, attr.key)
            if value in (None, ''):
                continue
            old, new = (None, value) if verb == 'Created' else (value, None)
        changes[attr.key] = [None if old is None else str(old)[:2000], None if new is None else str(new)[:2000]]
    return (kind, str(key), changes) if changes else None


def _record(db_session, flush_context, instances):
    with db_session.no_autoflush:
        rows = []
        for verb, objects in (('Created', db_session.new), ('Updated', db_session.dirty), ('Deleted', db_session.deleted)):
            for obj in list(objects):
                found = _entry(obj, verb)
                if found:
                    rows.append(GovernanceAuditLog(
                        entity_type=found[0], entity_id=found[1], action=verb, performed_by=_who(),
                        detail=json.dumps(found[2], ensure_ascii=False)))
        db_session.add_all(rows)


def init_app(app):
    app.before_request(guard)
    app.add_url_rule('/investigations/<iid>/cancel', 'investigation_cancel', cancel, methods=['POST'])
    event.listen(db.session, 'before_flush', _record)
    app.jinja_env.globals.update(inv_safety=is_safety, inv_access=can_access, may_decide=may_decide,
                                 inv_cancellation=cancellation)
