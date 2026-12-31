"""Who may approve a risk assessment, verify an action, or change an official safety record.

Code only: no tables, no stored permission is changed.

* Safety Manager role: full Safety authority.
* System Administrator: technical rights stay; no Safety approval or verification
  unless the account also holds the Safety Manager role.
* Department Manager: may prepare a Draft risk assessment and submit it; may not
  approve, verify, or edit official hazard and risk records.
"""
import re

from flask import flash, g, redirect, request, session, url_for

import rbac
from models import Action, RiskAssessment

APPROVED_STATES = {'Approved', 'Closed', 'Archived'}
VERIFIED_STATES = {'Effectiveness Verification', 'Closed'}
SAFETY_SOURCES = {'Hazard Report', 'ASR', 'ASR (Mobile)', 'Risk Assessment', 'Investigation',
                  'SRB Decision', 'Mobile Report', 'Flutter App'}
ACTION_STATES = {'Open', 'Assigned', 'In Progress', 'Mitigation Implemented', 'Under Safety Review',
                 'Effectiveness Verification', 'Returned', 'Closed', 'Overdue'}


# ── Who the person is ────────────────────────────────────────────────────────

def _roles(u):
    keys = {u.role or ''}
    for role, _ in rbac.user_roles(u):
        keys.update((role.key, role.base_type))
    return keys


def _is_safety_manager(u):
    return 'safety_manager' in _roles(u)


def _may(u, permission):
    u = u or rbac.current_user()
    if u is None or not u.is_active:
        return False
    keys = _roles(u)
    if 'safety_manager' in keys:
        return permission in rbac.effective(u)
    if keys & {'admin', 'system_admin', 'dept_manager'}:
        return False
    return permission in rbac.effective(u)


def is_department_manager(u=None):
    u = u or rbac.current_user()
    return u is not None and 'dept_manager' in _roles(u) and not _is_safety_manager(u)


def _is_own(action, u):
    names = {(u.username or '').strip().lower(), (u.full_name or '').strip().lower()} - {''}
    return any((getattr(action, f) or '').strip().lower() in names for f in ('owner', 'sag_member'))


def safety_controlled(action):
    return bool(action.hazard_id or action.linked_ra_id or (action.source or '') in SAFETY_SOURCES)


def may_verify(action=None, u=None):
    u = u or rbac.current_user()
    if not _may(u, 'actions.verify'):
        return False
    return action is None or not _is_own(action, u)


def may_approve_risk(u=None):
    return _may(u, 'risk.approve')


def may_review_task(task):
    """Accepting or returning these tasks is a Safety verification."""
    if task.source_type == 'ra':
        return _may(None, 'actions.verify')
    if task.source_type == 'action':
        action = rbac.db.session.get(Action, task.source_id)
        if action is not None and safety_controlled(action):
            return may_verify(action)
    return True


# ── Checks on each change ────────────────────────────────────────────────────

_RA = re.compile(r'^/risk-assessments/([^/]+)/(.+)$')
_WIZARD = re.compile(r'^/ra-wizard/([^/]+)/step/\d+$')
_OFFICIAL = re.compile(r'^/(risk/[^/]+/(update|add-action|add-control)|risk-action/[^/]+/update'
                       r'|control/[^/]+/(update|delete)|hazard-log/[^/]+/(add-risk|occurrence|update|assign|accept-risk)'
                       r'|risk-register/[^/]+/(assign|close|reopen))$')

NOT_APPROVER = 'Only the Safety Manager can approve this.'
NOT_EDITOR = ('This is an official safety record. A Department Manager cannot change it: '
              'send your input to the Safety Department.')


def _changed(name, current):
    value = request.form.get(name)
    return value is not None and value.strip() != str(current or '').strip()


def _names_self(u):
    named = (request.form.get('approved_by_name') or '').strip().lower()
    return bool(named) and named in {(u.username or '').lower(), (u.full_name or '').lower()}


def _check_action(action, u):
    """/actions/<id>/update: who may record a verification or closure, or undo one."""
    new = request.form.get('status', action.status)
    if new not in ACTION_STATES:
        new = 'In Progress'
    moves = new != action.status
    decides = (moves and (new in VERIFIED_STATES | {'Returned'} or action.status in VERIFIED_STATES)) or any(
        _changed(f, getattr(action, f)) and request.form.get(f).strip()
        for f in ('verified_by', 'verified_date', 'effectiveness', 'closure_by', 'safety_review_notes',
                  'safety_reviewer'))
    if not decides:
        return None
    if not may_verify(u=u):
        return 'Only the Safety Department can verify, return or close an action.'
    if new in VERIFIED_STATES and _is_own(action, u):
        return 'You cannot verify your own action. Another Safety user must do it.'
    return None


def _check_assessment(ra, what, u):
    manager = is_department_manager(u)
    new_status = request.form.get('status') if what == 'update' else None
    if what == 'close' or (new_status in ('Approved', 'Closed') and new_status != ra.status):
        if not may_approve_risk(u):
            return NOT_APPROVER
    if what == 'update' and ra.status in APPROVED_STATES and not may_approve_risk(u):
        return 'This assessment is approved. Only the Safety Manager can change it.'
    if (what.startswith(('rows/', 'controls/')) or what in ('add-row', 'add-review', 'responsibilities/create-action')) \
            and ra.status in APPROVED_STATES and not may_approve_risk(u):
        return 'This assessment is approved. Its ratings can only be changed by the Safety Manager.'
    if not manager:
        return None
    if what == 'send-review' and ra.status in ('Active', 'Submitted'):
        return None
    if what in ('reactivate', 'reassess', 'add-review') or ra.status != 'Draft':
        return 'This assessment has been submitted. A Department Manager cannot change it now.'
    if what == 'update':
        if new_status and new_status != ra.status:
            return 'Submit the assessment to the Safety Department to change its status.'
        if _changed('management_acceptance', ra.management_acceptance) or _changed('acceptance_date', ra.acceptance_date):
            return NOT_APPROVER
        if _names_self(u):
            return 'You cannot name yourself as the approver.'
    return None


def _check(path, u):
    if path.startswith('/actions/') and path.endswith('/update'):
        action = rbac.db.session.get(Action, path.split('/')[2])
        return _check_action(action, u) if action else None
    if path.startswith('/enforcement/verify-action/'):
        action = rbac.db.session.get(Action, path.rsplit('/', 1)[1])
        return None if may_verify(action, u) else 'Only a Safety user who does not own this action can verify it.'
    found = re.match(r'^/safety-review/([^/]+)$', path)
    if found:
        action = rbac.db.session.get(Action, found.group(1))
        return None if may_verify(action, u) else 'Only a Safety user who does not own this work can decide it.'
    if re.match(r'^/governance/risk-acceptance/\d+/safety-review$', path):
        return None if may_approve_risk(u) else NOT_APPROVER
    if re.match(r'^/hazard-report/[^/]+/safety-closure$', path) and not may_approve_risk(u):
        return 'Only the Safety Manager can approve closure.'
    if path.startswith('/hazard-log/') and path.endswith('/accept-risk') and not may_approve_risk(u):
        return NOT_APPROVER
    manager = is_department_manager(u)
    if manager and _OFFICIAL.match(path):
        return NOT_EDITOR
    if manager and path == '/risk-assessments/new' and _names_self(u):
        return 'You cannot name yourself as the approver.'
    found = _RA.match(path)
    if found:
        ra = rbac.db.session.get(RiskAssessment, found.group(1))
        return _check_assessment(ra, found.group(2), u) if ra else None
    found = _WIZARD.match(path)
    if found and manager:
        ra = RiskAssessment.query.filter_by(hazard_id=found.group(1)).first()
        if ra and ra.status != 'Draft':
            return 'This assessment has been submitted. A Department Manager cannot change it now.'
        if _names_self(u):
            return 'You cannot name yourself as the approver.'
    return None


def init_app(app):
    app.jinja_env.globals.update(may_verify=may_verify)

    @app.before_request
    def enforce_safety_authority():
        if request.method not in ('POST', 'PUT', 'PATCH', 'DELETE') or not session.get('admin_logged_in'):
            return None
        u = rbac.current_user()
        if u is None:
            return None
        refusal = _check(request.path, u)
        if not refusal:
            return None
        g.safety_refused = True          # nothing else may act on a refused request
        flash(f'⛔ {refusal}', 'error')
        back = request.referrer
        if not back or not back.startswith(request.host_url):
            back = url_for('user_dashboard')
        return redirect(back)
