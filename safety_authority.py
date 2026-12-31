"""Who may approve, verify or close a Safety record, or change an official one.

Code only: no tables, no stored permission is changed. One rule set serves both
the server check (before every change) and the buttons (``allowed_to``).

* Safety Manager role: full Safety authority.
* System Administrator: technical rights stay; no Safety approval, verification
  or closure unless the account also holds the Safety Manager role.
* Quality Manager: keeps quality work; does not decide Safety records.
* Department Manager: may prepare a Draft risk assessment of their own department
  and submit it; may not approve, verify, close, or edit official records.
"""
import re

from flask import flash, g, redirect, request, session, url_for

import rbac
from models import (AccountableExecutive, Action, Control, Hazard, Investigation, MOC, RiskAction,
                    RiskAssessment)

APPROVED_STATES = {'Approved', 'Closed', 'Archived'}
VERIFIED_STATES = {'Effectiveness Verification', 'Closed'}
SAFETY_SOURCES = {'Hazard Report', 'ASR', 'ASR (Mobile)', 'Risk Assessment', 'Investigation',
                  'SRB Decision', 'Mobile Report', 'Flutter App'}
ACTION_STATES = {'Open', 'Assigned', 'In Progress', 'Mitigation Implemented', 'Under Safety Review',
                 'Effectiveness Verification', 'Returned', 'Closed', 'Overdue'}
ACCEPTANCES = {'Accepted', 'Conditional'}

# Account types that hold Safety authority only together with the Safety Manager role.
ADMIN = {'admin', 'system_admin'}
NOT_SAFETY = ADMIN | {'dept_manager', 'quality_manager', 'compliance_quality', 'auditor', 'read_only'}

_next_stage = None


# ── Who the person is ────────────────────────────────────────────────────────

def _roles(u):
    keys = {u.role or ''}
    for role, _ in rbac.user_roles(u):
        keys.update((role.key, role.base_type))
    return keys


def _holds(u, permission, barred):
    u = u or rbac.current_user()
    if u is None or not u.is_active:
        return False
    keys = _roles(u)
    if 'safety_manager' not in keys and keys & barred:
        return False
    return permission in rbac.effective(u)


def safety(permission, u=None):
    """Authority over a Safety record."""
    return _holds(u, permission, NOT_SAFETY)


def is_department_manager(u=None):
    u = u or rbac.current_user()
    if u is None:
        return False
    keys = _roles(u)
    return 'dept_manager' in keys and 'safety_manager' not in keys


def _admin_only(u):
    keys = _roles(u)
    return bool(keys & ADMIN) and 'safety_manager' not in keys


def _is_own(action, u):
    names = {(u.username or '').strip().lower(), (u.full_name or '').strip().lower()} - {''}
    return any((getattr(action, f) or '').strip().lower() in names for f in ('owner', 'sag_member'))


def safety_controlled(action):
    return bool(action.hazard_id or action.linked_ra_id or (action.source or '') in SAFETY_SOURCES)


def is_verifier(action=None, u=None):
    """Holds the right to decide on this action (their own work is checked separately)."""
    if action is not None and safety_controlled(action):
        return safety('actions.verify', u)
    # actions outside Safety control (quality and general work) keep their verifiers
    return _holds(u, 'actions.verify', ADMIN | {'dept_manager'})


def may_verify(action=None, u=None):
    u = u or rbac.current_user()
    return is_verifier(action, u) and (action is None or not _is_own(action, u))


def may_approve_risk(u=None):
    return safety('risk.approve', u)


def may_review_task(task):
    """Accepting or returning these tasks is a Safety verification."""
    if task.source_type == 'ra':
        return safety('actions.verify')
    if task.source_type == 'action':
        action = rbac.db.session.get(Action, task.source_id)
        if action is not None and safety_controlled(action):
            return may_verify(action)
    return True


# ── Department ownership ─────────────────────────────────────────────────────

def _own_department(u, department_id):
    return bool(department_id) and department_id in rbac.managed_departments(u)


def _may_prepare(u, ra):
    """A Department Manager's assessment: their own department's only."""
    department = ra.department_id or (ra.hazard.department_id if ra.hazard else None)
    return _own_department(u, department)


# ── Rules ────────────────────────────────────────────────────────────────────

_RA = re.compile(r'^/risk-assessments/([^/]+)/(.+)$')
_WIZARD = re.compile(r'^/ra-wizard/([^/]+)(?:/.*)?$')
_OFFICIAL = re.compile(r'^/(risk/[^/]+/(update|add-action|add-control)|risk-action/[^/]+/update'
                       r'|control/[^/]+/(update|delete)|hazard-log/[^/]+/(add-risk|occurrence|update|assign|accept-risk)'
                       r'|risk-register/[^/]+/(assign|close|reopen))$')

NOT_APPROVER = 'Only the Safety Manager can approve this.'
NOT_CLOSER = 'Only the Safety Department can approve, verify or close a Safety record.'
NOT_EDITOR = ('This is an official safety record. A Department Manager cannot change it: '
              'send your input to the Safety Department.')
OTHER_DEPARTMENT = 'This risk assessment belongs to another department.'
SUBMITTED = 'This assessment has been submitted. A Department Manager cannot change it now.'

# Requests that are a Safety decision whatever they contain: pattern, permission.
_DECISIONS = (
    (r'/hazard-log/[^/]+/accept-risk', 'risk.approve'),
    (r'/hazard-report/[^/]+/safety-closure', 'risk.approve'),
    (r'/hazard-reports/[^/]+/decision', 'reports.manage'),
    (r'/risk-register/[^/]+/(close|reopen)', 'risk.approve'),
    (r'/governance/risk-acceptance/\d+/safety-review', 'risk.approve'),
    (r'/investigations/[^/]+/close', 'investigation.close'),
    (r'/moc/[^/]+/(approve-safety|approve-sm)', 'moc.approve'),
    (r'/moc/[^/]+/close', 'moc.close'),
    (r'/governance/srb/.+/approve-minutes', 'governance.manage'),
    (r'/governance/srb/decision/\d+/close', 'governance.manage'),
    (r'/enforcement/safety-recommendations/\d+/close', 'investigation.edit'),
)


def _get(model, key):
    return rbac.db.session.get(model, key)


def _number(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _changed(form, name, current):
    value = form.get(name)
    return value is not None and value.strip() != str(current or '').strip()


def _names_self(form, u):
    named = (form.get('approved_by_name') or '').strip().lower()
    return bool(named) and named in {(u.username or '').lower(), (u.full_name or '').lower()}


def _accepts(form, name, current=''):
    """The request records a management acceptance that was not there before."""
    return form.get(name) in ACCEPTANCES and form.get(name) != current


def _check_action(form, action, u):
    """/actions/<id>/update: who may record a verification or closure, or undo one."""
    new = form.get('status', action.status)
    if new not in ACTION_STATES:
        new = 'In Progress'
    moves = new != action.status
    decides = (moves and (new in VERIFIED_STATES | {'Returned'} or action.status in VERIFIED_STATES)) or any(
        _changed(form, f, getattr(action, f)) and form.get(f).strip()
        for f in ('verified_by', 'verified_date', 'effectiveness', 'closure_by', 'safety_review_notes',
                  'safety_reviewer'))
    if not decides:
        return None
    if not is_verifier(action, u):
        return 'Only the Safety Department can verify, return or close this action.'
    if new in VERIFIED_STATES and _is_own(action, u):
        return 'You cannot verify your own action. Another Safety user must do it.'
    return None


def _check_assessment(form, ra, what, u):
    manager = is_department_manager(u)
    if manager and not _may_prepare(u, ra):
        return OTHER_DEPARTMENT
    new_status = form.get('status') if what == 'update' else None
    if what == 'close' or (new_status in ('Approved', 'Closed') and new_status != ra.status):
        if not may_approve_risk(u):
            return NOT_APPROVER
    if what == 'update' and _accepts(form, 'management_acceptance', ra.management_acceptance) \
            and not may_approve_risk(u):
        return NOT_APPROVER
    if ra.status in APPROVED_STATES and not may_approve_risk(u):
        if what == 'update':
            return 'This assessment is approved. Only the Safety Manager can change it.'
        if what.startswith(('rows/', 'controls/')) or what in ('add-row', 'add-review',
                                                              'responsibilities/create-action'):
            return 'This assessment is approved. Its ratings can only be changed by the Safety Manager.'
    if not manager:
        return None
    if what == 'send-review' and ra.status in ('Active', 'Submitted'):
        return None
    if what in ('reactivate', 'reassess', 'add-review') or ra.status != 'Draft':
        return SUBMITTED
    if what == 'update':
        if new_status and new_status != ra.status:
            return 'Submit the assessment to the Safety Department to change its status.'
        if _changed(form, 'management_acceptance', ra.management_acceptance) \
                or _changed(form, 'acceptance_date', ra.acceptance_date):
            return NOT_APPROVER
        if form.get('department_id') and not _own_department(u, _number(form.get('department_id'))):
            return 'You can only keep an assessment in your own department.'
        if _names_self(form, u):
            return 'You cannot name yourself as the approver.'
    return None


def _check_new_assessment(form, u, hazard_id):
    """The new-assessment form and the import confirmation."""
    if _accepts(form, 'management_acceptance') and not may_approve_risk(u):
        return NOT_APPROVER
    if not is_department_manager(u):
        return None
    if _names_self(form, u):
        return 'You cannot name yourself as the approver.'
    department = _number(form.get('department_id'))
    if department and not _own_department(u, department):
        return 'You can only create a risk assessment for your own department.'
    hazard = _get(Hazard, hazard_id) if hazard_id else None
    if hazard is not None and not _own_department(u, hazard.department_id):
        return 'That hazard belongs to another department.'
    return None


def _check_wizard(form, method, hazard_id, u):
    if method == 'POST' and _accepts(form, 'acceptance') and not may_approve_risk(u):
        return NOT_APPROVER
    if not is_department_manager(u):
        return None
    ra = RiskAssessment.query.filter_by(hazard_id=hazard_id).first()
    if ra is None:
        hazard = _get(Hazard, hazard_id)
        if hazard is not None and not _own_department(u, hazard.department_id):
            return 'That hazard belongs to another department.'
    elif not _may_prepare(u, ra):
        return OTHER_DEPARTMENT
    if method == 'POST':
        if ra is not None and ra.status != 'Draft':
            return SUBMITTED
        if _names_self(form, u):
            return 'You cannot name yourself as the approver.'
    return None


def _value_decision(form, path):
    """Forms that are a Safety decision only for some values: the permission needed, or None."""
    found = re.match(r'^/hazard-log/([^/]+)/update$', path)
    if found:
        h = _get(Hazard, found.group(1))
        new = form.get('status', h.status) if h else None
        if h and new != h.status and {new, h.status} & {'Closed', 'Controlled'}:
            return 'hazard.assign'
    found = re.match(r'^/risk-action/([^/]+)/update$', path)
    if found:
        a = _get(RiskAction, found.group(1))
        if a and ((_changed(form, 'status', a.status) and 'Closed' in (form.get('status'), a.status))
                  or _changed(form, 'effectiveness', a.effectiveness)):
            return 'actions.verify'
    found = re.match(r'^/control/([^/]+)/update$', path)
    if found:
        c = _get(Control, found.group(1))
        if c and _changed(form, 'effectiveness', c.effectiveness):
            return 'actions.verify'
    found = re.match(r'^/investigations/([^/]+)/advance$', path)
    if found:
        inv = _get(Investigation, found.group(1))
        if inv and _next_stage and inv.lifecycle_stage != 'Closed' \
                and _next_stage(inv.lifecycle_stage or 'Notified') == 'Closed':
            return 'investigation.close'
    found = re.match(r'^/moc/(?:new|([^/]+)/(?:edit|update-ra-status))$', path)
    if found and form.get('ra_status') == 'Approved':
        m = _get(MOC, found.group(1)) if found.group(1) else None
        if m is None or m.ra_status != 'Approved':
            return 'moc.approve'
    if re.match(r'^/governance/srb/.+/update$', path) and form.get('status') == 'Completed':
        return 'governance.manage'
    return None


def refusal(path, form, u, method='POST'):
    """Why this person may not make this request, or None."""
    found = _WIZARD.match(path)
    if found:
        return _check_wizard(form, method, found.group(1), u)
    if method not in ('POST', 'PUT', 'PATCH', 'DELETE'):
        return None
    if path.startswith('/actions/') and path.endswith('/update'):
        action = _get(Action, path.split('/')[2])
        return _check_action(form, action, u) if action else None
    found = re.match(r'^/(?:enforcement/verify-action|safety-review)/([^/]+)$', path)
    if found:
        action = _get(Action, found.group(1))
        return None if may_verify(action, u) else 'Only a Safety user who does not own this work can decide it.'
    if re.match(r'^/governance/risk-acceptance/\d+/ae-decision$', path):
        if not _admin_only(u):
            return None          # the Accountable Executive rule of the page itself applies
        ae = AccountableExecutive.query.filter_by(is_current=True).first()
        return None if ae and ae.user_id == u.id else 'Only the Accountable Executive can decide this.'
    if re.match(r'^/moc/[^/]+/approve-ae$', path):
        return 'An administrator account cannot give the executive approval.' if _admin_only(u) else None
    for pattern, permission in _DECISIONS:
        if re.match('^' + pattern + '$', path) and not safety(permission, u):
            return NOT_CLOSER
    permission = _value_decision(form, path)
    if permission and not safety(permission, u):
        return NOT_CLOSER
    if is_department_manager(u) and _OFFICIAL.match(path):
        return NOT_EDITOR
    if path == '/risk-assessments/new' or re.match(r'^/risk-assessments/import/[^/]+$', path):
        return _check_new_assessment(form, u, form.get('hazard_id'))
    found = _RA.match(path)
    if found:
        ra = _get(RiskAssessment, found.group(1))
        return _check_assessment(form, ra, found.group(2), u) if ra else None
    return None


# ── For pages ────────────────────────────────────────────────────────────────

def allowed_to(path, **form):
    """Would the server accept this? Used to show or hide a button."""
    u = rbac.current_user()
    return u is not None and rbac.allowed(path, 'POST') and refusal(path, form, u) is None


def init_app(app, next_stage=None):
    global _next_stage
    _next_stage = next_stage
    app.jinja_env.globals.update(allowed_to=allowed_to, may_verify=may_verify, is_verifier=is_verifier,
                                 may_approve_risk=may_approve_risk)

    @app.before_request
    def enforce_safety_authority():
        if not session.get('admin_logged_in'):
            return None
        u = rbac.current_user()
        if u is None:
            return None
        why = refusal(request.path, request.form, u, request.method)
        if not why:
            return None
        g.safety_refused = True          # nothing else may act on a refused request
        flash(f'⛔ {why}', 'error')
        back = request.referrer
        if not back or not back.startswith(request.host_url):
            back = url_for('user_dashboard')
        return redirect(back)
