"""Roles, permissions and department scope.

One place decides what a signed-in web account may do:
  effective(user)   -> the set of permission keys
  has(key)          -> does the current user hold it
  guard()           -> runs before every request and refuses anything not allowed

Accounts that have not been given a role here keep the access they already had
(see legacy_permissions), so an upgrade changes nobody by surprise.
"""
import json
import posixpath
import re

from flask import abort, flash, g, has_request_context, jsonify, redirect, request, session, url_for

from models import (db, User, Department, RbacRole, RbacUserRole, RbacOverride,
                    RbacProfile, RbacDepartment, Action, SafetyNewsletter, SafetySurvey, SafetyCampaign,
                    LessonLearned, SafetyBulletin)

# ── Permission catalogue: (category, [(key, label, description)]) ────────────
CATALOGUE = [
    ('Dashboard and data scope', [
        ('dashboard.view', 'Personal dashboard', 'Own dashboard, tasks and notifications'),
        ('dashboard.organisation', 'Organisation dashboard', 'Company-wide safety dashboard'),
        ('records.all_departments', 'All departments', 'See records of every department, not only their own'),
        ('data.export', 'Export', 'Download Excel exports')]),
    ('Safety reports', [
        ('reports.hazard.view', 'Hazard reports', 'View hazard reports'),
        ('reports.asr.view', 'ASR reports', 'View air safety reports'),
        ('reports.voluntary.view', 'Voluntary reports', 'View voluntary reports'),
        ('reports.inbox', 'Reports inbox', 'All submitted reports, including confidential ones'),
        ('reports.manage', 'Process reports', 'Review reports and update their status'),
        ('reports.delete', 'Delete reports', 'Delete safety reports')]),
    ('Hazards and risk', [
        ('hazard.view', 'View hazard log', 'Open the hazard log'),
        ('hazard.edit', 'Edit hazards', 'Add risks, controls and occurrences'),
        ('hazard.assign', 'Assign and accept hazards', 'Assign hazards, change status, accept residual risk'),
        ('hazard.delete', 'Delete hazards', 'Delete hazard records'),
        ('risk.view', 'View risk', 'Risk register and risk assessments'),
        ('risk.create', 'Create risk assessments', 'Start a risk assessment'),
        ('risk.edit', 'Edit risk', 'Edit assessments, risks and controls'),
        ('risk.approve', 'Close risk assessments', 'Close a risk assessment'),
        ('risk.delete', 'Delete risk', 'Delete risks and assessments')]),
    ('Corrective actions', [
        ('actions.view_own', 'Own actions', 'Open and update actions assigned to them'),
        ('actions.view_department', 'Department actions', 'All actions of their department'),
        ('actions.create', 'Create actions', 'Raise a new action'),
        ('actions.edit', 'Edit actions', 'Update actions'),
        ('actions.verify', 'Verify and close actions', 'Close or return an action'),
        ('actions.delete', 'Delete actions', 'Delete actions')]),
    ('Audit', [
        ('audit.finding.view', 'Findings', 'Audit findings assigned or shared to them'),
        ('audit.view_all', 'All audits', 'Open every audit and finding'),
        ('audit.manage', 'Manage audits', 'Plan, schedule, checklists and settings'),
        ('audit.approve_plan', 'Approve audit plan', 'Approve the annual plan'),
        ('audit.finding.review', 'Review findings', 'Assign, review, verify and close findings'),
        ('audit.delete', 'Delete audit records', 'Delete audits and findings'),
        ('audit.records', 'Audit criteria and earlier records', 'Criteria library and the earlier audit pages')]),
    ('Investigations', [
        ('investigation.view', 'View investigations', 'Open investigations'),
        ('investigation.create', 'Create investigations', 'Start an investigation'),
        ('investigation.edit', 'Edit investigations', 'Edit and advance investigations'),
        ('investigation.close', 'Close investigations', 'Close an investigation'),
        ('investigation.delete', 'Delete investigations', 'Delete investigations')]),
    ('Management of change', [
        ('moc.view', 'View MOC', 'Open the MOC register'),
        ('moc.create', 'Create MOC', 'Raise a change'),
        ('moc.edit', 'Edit MOC', 'Update a change, milestones and stakeholders'),
        ('moc.approve_dept', 'Department approval', 'Approve a change for the department'),
        ('moc.approve', 'Safety and executive approval', 'Safety and executive approval steps'),
        ('moc.close', 'Close MOC', 'Close a change'),
        ('moc.delete', 'Delete MOC', 'Delete a change')]),
    ('Documents, promotion and training', [
        ('documents.view', 'View controlled documents', 'Read controlled documents'),
        ('documents.manage', 'Manage controlled documents', 'Create, revise, approve, distribute'),
        ('library.view', 'View document library', 'Read the library'),
        ('library.manage', 'Manage document library', 'Upload, move and delete files'),
        ('promotion.view', 'Safety promotion', 'Read bulletins, newsletters, lessons; answer surveys'),
        ('promotion.manage', 'Manage safety promotion', 'Write, send and delete promotion content'),
        ('training.view', 'My training', 'Own training records'),
        ('training.manage', 'Manage training', 'Everyone\'s training records')]),
    ('Assurance and governance', [
        ('compliance.view', 'View compliance', 'Compliance obligations'),
        ('compliance.manage', 'Manage compliance', 'Create and update obligations'),
        ('spi.view', 'View SPI', 'Safety performance indicators'),
        ('spi.manage', 'Manage SPI', 'Indicators and data'),
        ('policy.view', 'View policy and roles', 'Safety policy, safety roles and personnel'),
        ('policy.manage', 'Manage policy and roles', 'Edit safety policy, roles and personnel'),
        ('erp.view', 'View ERP', 'Emergency response plans'),
        ('erp.manage', 'Manage ERP', 'Edit emergency response plans'),
        ('governance.view', 'View governance', 'Executive, review board, governance log'),
        ('governance.manage', 'Manage governance', 'Review board, risk acceptance review')]),
    ('Assignments', [
        ('tasks.view_own', 'Own assignments', 'See own tasks'),
        ('tasks.submit', 'Work on own tasks', 'Update, attach evidence and submit own tasks'),
        ('tasks.view_department', 'Department assignments', 'Tasks and performance of their team'),
        ('tasks.view_all', 'All assignments', 'Tasks of every department'),
        ('tasks.assign', 'Create assignments', 'Assign a task from a record page'),
        ('tasks.reassign', 'Reassign', 'Move a task to someone else'),
        ('tasks.review', 'Review submissions', 'Accept (approve) or return submitted tasks')]),
    ('Administration', [
        ('employees.view', 'View mobile employees', 'See mobile app employee accounts'),
        ('employees.manage', 'Manage mobile employees', 'Create and edit mobile app employee accounts'),
        ('users.manage', 'Manage users', 'Create and edit user accounts'),
        ('roles.manage', 'Manage roles and permissions', 'Create and edit roles, set user overrides'),
        ('departments.manage', 'Manage departments', 'Departments, hierarchy and managers'),
        ('logs.view', 'View access log', 'Security and administration trail'),
        ('system.settings', 'System settings', 'Demo requests and notification monitor')]),
]
ALL = [k for _, items in CATALOGUE for k, _, _ in items]
LABELS = {k: label for _, items in CATALOGUE for k, label, _ in items}

BASE_TYPES = [
    ('employee', 'Employee'), ('flight_crew', 'Flight crew'), ('dept_manager', 'Department manager'),
    ('safety_officer', 'Safety officer'), ('safety_manager', 'Safety staff'),
    ('compliance_quality', 'Quality staff'), ('auditor', 'Auditor'),
    ('accountable_executive', 'Accountable executive'), ('read_only', 'Read only'),
]

# Old module checkbox -> permission
LEGACY_KEYS = {
    'hazard_reports': 'reports.hazard.view', 'asr': 'reports.asr.view',
    'voluntary': 'reports.voluntary.view', 'hazard_log': 'hazard.view', 'risk_view': 'risk.view',
    'risk_create': 'risk.create', 'my_actions': 'actions.view_own',
    'dept_actions': 'actions.view_department', 'audit_findings': 'audit.finding.view',
    'investigations': 'investigation.view', 'moc_view': 'moc.view', 'moc_create': 'moc.create',
    'library': 'library.view', 'documents': 'documents.view', 'promotion': 'promotion.view',
    'training': 'training.view', 'spi': 'spi.view',
}
_FALLBACK = {'library': 'documents', 'promotion': 'training'}

_PERSONAL = {'dashboard.view', 'tasks.view_own', 'tasks.submit'}
_EMPLOYEE = _PERSONAL | {'reports.hazard.view', 'reports.asr.view', 'reports.voluntary.view',
                         'promotion.view', 'library.view', 'documents.view', 'policy.view', 'erp.view'}
_MANAGER_EXTRA = {'tasks.view_department', 'tasks.assign', 'tasks.reassign', 'tasks.review',
                  'moc.approve_dept', 'reports.manage'}
_ADMIN_ONLY = {'users.manage', 'roles.manage', 'departments.manage', 'logs.view', 'employees.manage'}
_SAFETY = set(ALL) - _ADMIN_ONLY - {'system.settings', 'audit.manage', 'audit.approve_plan', 'audit.delete'}
_VIEWS = {k for k in ALL if k.endswith('.view') or k.endswith('.view_own')} - {'employees.view'} | _PERSONAL
_QUALITY = _VIEWS | {'records.all_departments', 'data.export', 'audit.view_all', 'audit.manage',
                     'audit.finding.review', 'compliance.manage', 'documents.manage',
                     'library.manage', 'tasks.review', 'tasks.reassign',
                     'tasks.assign', 'dashboard.view', 'actions.edit', 'actions.verify', 'actions.create'}
_READ_ALL = _VIEWS | {'records.all_departments', 'data.export', 'audit.view_all'}

# Role templates created on first start. Administrators can change them afterwards.
TEMPLATES = [
    ('system_admin', 'System Administrator', 'admin', 'Full control, including users and roles', set(ALL)),
    ('safety_manager', 'Safety Manager', 'safety_manager',
     'Safety oversight across departments; no user or system administration', _SAFETY),
    ('quality_manager', 'Quality Manager', 'compliance_quality',
     'Audit, compliance and corrective action oversight', _QUALITY),
    ('dept_manager', 'Department Manager', 'dept_manager',
     'Own tasks plus their department team', _EMPLOYEE | _MANAGER_EXTRA | {
         'hazard.view', 'hazard.edit', 'risk.view', 'risk.edit', 'risk.create', 'actions.view_own',
         'actions.view_department', 'actions.create', 'actions.edit', 'audit.finding.view',
         'investigation.view', 'moc.view', 'moc.create', 'moc.edit', 'training.view'}),
    ('employee', 'Employee', 'employee', 'Own tasks, reporting, documents and safety promotion',
     _EMPLOYEE | {'training.view'}),
    ('auditor', 'Auditor', 'auditor', 'Audits and read access', _PERSONAL | {
        'records.all_departments', 'audit.finding.view', 'audit.view_all', 'hazard.view', 'risk.view',
        'investigation.view', 'documents.view', 'library.view', 'promotion.view', 'compliance.view',
        'governance.view'}),
    ('investigator', 'Investigator', 'safety_officer', 'Carry out investigations', _EMPLOYEE | {
        'records.all_departments', 'hazard.view', 'risk.view', 'investigation.view',
        'investigation.create', 'investigation.edit', 'actions.view_own', 'actions.create'}),
    ('document_controller', 'Document Controller', 'safety_officer', 'Controlled documents and library',
     _EMPLOYEE | {'records.all_departments', 'documents.manage', 'library.manage'}),
    ('read_only', 'Read-Only User', 'read_only', 'View only', {
        'dashboard.view', 'tasks.view_own', 'reports.hazard.view', 'reports.asr.view',
        'reports.voluntary.view', 'hazard.view', 'risk.view', 'library.view', 'documents.view',
        'promotion.view', 'policy.view'}),
]


def seed_roles():
    """Create any missing role template. Never overwrites a role an administrator changed."""
    have = {r.key for r in RbacRole.query.all()}
    for key, name, base, desc, perms in TEMPLATES:
        if key not in have:
            db.session.add(RbacRole(key=key, name=name, base_type=base, description=desc, is_system=True,
                                    permissions=json.dumps(sorted(perms))))
    db.session.commit()


def migrate(app):
    """Additive only: create the roles; add the one new column to the new task table if needed."""
    from sqlalchemy import inspect, text
    cols = {c['name'] for c in inspect(db.engine).get_columns('task_assignments')}
    if 'assignee_department_id' not in cols:
        db.session.execute(text('ALTER TABLE task_assignments ADD COLUMN assignee_department_id INTEGER'))
        db.session.commit()
    seed_roles()


# ── Effective permissions ────────────────────────────────────────────────────

def role_perms(role):
    if role.key == 'system_admin':
        return set(ALL)
    try:
        return set(json.loads(role.permissions or '[]')) & set(ALL)
    except ValueError:
        return set()


def user_roles(u):
    """[(RbacRole, is_primary)] — empty for an account that has not been given roles yet."""
    return db.session.query(RbacRole, RbacUserRole.is_primary).join(
        RbacUserRole, RbacUserRole.role_id == RbacRole.id).filter(
        RbacUserRole.user_id == u.id).order_by(RbacUserRole.is_primary.desc(), RbacRole.name).all()


def overrides(u):
    return {o.permission: o.allow for o in RbacOverride.query.filter_by(user_id=u.id).all()}


def legacy_permissions(u):
    """Access of an account set up before roles existed."""
    role = u.role or 'employee'
    if role == 'admin':
        return set(ALL)
    if role == 'safety_manager':
        return set(_SAFETY) | {'system.settings'}
    if role == 'compliance_quality':
        base = set(_QUALITY)
    elif role == 'accountable_executive':
        base = _READ_ALL - {'compliance.view'} | {'audit.approve_plan', 'dashboard.view'}
    elif role == 'auditor':
        base = _PERSONAL | {'records.all_departments', 'data.export', 'audit.view_all', 'policy.view',
                            'erp.view'}
    else:
        base = _PERSONAL | {'policy.view', 'erp.view'}
    try:
        boxes = json.loads(u.permissions) if u.permissions else None
    except ValueError:
        boxes = None
    on = set()
    for box, perm in LEGACY_KEYS.items():
        key = box if boxes is None or box in boxes else _FALLBACK.get(box, box)
        if boxes is None or boxes.get(key):
            on.add(perm)
    base |= on
    if role == 'compliance_quality':             # what this account type could already do
        base |= {'audit.delete', 'investigation.create', 'investigation.edit', 'reports.manage',
                 'promotion.manage', 'training.manage'}
    if role == 'auditor':
        base |= {'governance.view'}
    if role in ('dept_manager', 'safety_officer'):
        base |= {'audit.finding.view'}
        for view, extra in (('hazard.view', ['hazard.edit']), ('risk.view', ['risk.edit']),
                            ('investigation.view', ['investigation.create', 'investigation.edit']),
                            ('moc.view', ['moc.edit'])):
            if view in on:
                base |= set(extra)
        if on & {'actions.view_own', 'actions.view_department'}:
            base |= {'actions.create', 'actions.edit'}
    if role == 'dept_manager':
        base |= _MANAGER_EXTRA
    if role == 'safety_officer':
        base |= {'documents.manage', 'library.manage', 'promotion.manage', 'reports.manage'}
    return base


def effective(u):
    if u is None or not u.is_active:
        return set()
    if u.role == 'admin':                       # System Administrator cannot be locked out
        return set(ALL)
    roles = user_roles(u)
    if roles:
        perms = set().union(*[role_perms(r) for r, _ in roles])
    else:
        perms = legacy_permissions(u)
    for key, allow in overrides(u).items():
        if key in ALL:
            perms.add(key) if allow else perms.discard(key)
    return perms


def module_boxes(perms):
    """The old checkbox dictionary, derived from permissions, for code and menus that read it."""
    return {box: perm in perms for box, perm in LEGACY_KEYS.items()}


# ── Current user ─────────────────────────────────────────────────────────────

def current_user():
    if not has_request_context() or not session.get('admin_logged_in'):
        return None
    if 'rbac_user' not in g:
        g.rbac_user = User.query.filter_by(username=session.get('admin_user')).first()
    return g.rbac_user


def current_permissions():
    if 'rbac_perms' not in g:
        g.rbac_perms = effective(current_user())
    return g.rbac_perms


def has(key):
    """True when the signed-in user holds the permission ('a|b' = any of them)."""
    if not has_request_context() or not session.get('admin_logged_in'):
        return False
    mine = current_permissions()
    return any(k in mine for k in key.split('|'))


# ── Department structure ─────────────────────────────────────────────────────

def managed_departments(u):
    """Own department (with the team permission) plus departments they are named manager of,
    including the departments underneath."""
    if u is None:
        return set()
    info = RbacDepartment.query.all()
    ids = {d.department_id for d in info if d.manager_id == u.id}
    if u.department_id:
        ids.add(u.department_id)
    while True:
        below = {d.department_id for d in info if d.parent_id in ids} - ids
        if not below:
            return ids
        ids |= below


def team_member_ids(u):
    """People this user is responsible for: their departments and direct reports."""
    if u is None:
        return set()
    depts = managed_departments(u)
    ids = {p.user_id for p in RbacProfile.query.filter_by(manager_id=u.id).all()}
    if depts:
        ids |= {x.id for x in User.query.filter(User.department_id.in_(depts)).all()}
    ids.discard(u.id)
    return ids


def managers_of(user_id):
    """Active accounts that should hear about this person's team tasks."""
    u = User.query.get(user_id) if user_id else None
    if u is None:
        return []
    ids = set()
    profile = RbacProfile.query.get(u.id)
    if profile and profile.manager_id:
        ids.add(profile.manager_id)
    if u.department_id:
        meta = RbacDepartment.query.get(u.department_id)
        if meta and meta.manager_id:
            ids.add(meta.manager_id)
        ids |= {x.id for x in User.query.filter_by(department_id=u.department_id, role='dept_manager').all()}
    ids.discard(u.id)
    return [x.id for x in User.query.filter(User.id.in_(ids), User.is_active.is_(True)).all()
            if 'tasks.view_department' in effective(x)] if ids else []


# ── Route policy ─────────────────────────────────────────────────────────────
# First match wins. (path regex, methods or None, permission). '*' = any signed-in user,
# '!admin' = System Administrator only. A path that matches nothing is refused.
ID = r'[^/]+'
READ, WRITE = ('GET', 'HEAD'), ('POST', 'PUT', 'PATCH', 'DELETE')


def _r(pattern, perm, methods=None):
    return (re.compile('^' + pattern + '$'), methods, perm)


def _module(prefix, view, manage):
    """Reading needs view, changing needs manage."""
    return [_r(prefix + '(/.*)?', view + '|' + manage, READ), _r(prefix + '(/.*)?', manage, WRITE)]


POLICY = [
    # public pages and pages that check access themselves
    _r(r'/(static|portal|mobile|api/mobile|api/docs)(/.*)?', '*'),
    _r(r'/(|favicon\.ico|request-brochure|book-demo|sag-login|sag-logout|dashboard|user/dashboard)', '*'),
    _r(r'/sag(/.*)?', '*'),
    _r(r'/api/(login|logout|me|my_reports|report/detail/.*)', '*'),
    _r(r'/admin/(login|logout)', '*'),
    _r(r'/safety-promotion/survey/\d+/respond-public', '*'),
    _r(r'/(audit|tasks)(/.*)?', '*'),                      # per-record checks inside the module
    # exports
    _r(r'/employees/export-excel', 'employees.view|employees.manage'),
    _r(r'/.*/export-excel|/safety-promotion/training/export/xlsx', 'data.export'),
    # administration
    _r(r'/admin/users/generate-password', 'users.manage|employees.manage'),
    _r(r'/admin/users(/.*)?', 'users.manage'),
    _r(r'/admin/access/roles(/.*)?', 'roles.manage'),
    _r(r'/admin/access/departments(/.*)?', 'departments.manage'),
    _r(r'/admin/access/log', 'logs.view'),
    _r(r'/admin/access(/.*)?', 'users.manage'),
    _r(r'/(admin/employees|employee-management|api/admin/employees)(/.*)?', 'employees.view|employees.manage', READ),
    _r(r'/(admin/employees|employee-management|api/admin/employees)(/.*)?', 'employees.manage', WRITE),
    _r(r'/api/admin/notifications(/.*)?', 'system.settings'),
    _r(r'/admin/(demo-requests|notifications)(/.*)?', 'system.settings'),
    _r(r'/admin/(cleanup|cleanup-database)', '!admin'),
    _r(r'/admin/reports/.*/delete', 'reports.delete'),
    _r(r'/admin/reports/.*/review', 'reports.manage'),
    _r(r'/admin/(reports|safety-reports)(/.*)?', 'reports.inbox'),
    # deletes
    _r(r'/delete/(hazard-report|asr)/.*', 'reports.delete'),
    _r(r'/delete/hazard/.*', 'hazard.delete'),
    _r(r'/delete/action/.*', 'actions.delete'),
    _r(r'/delete/(risk-assessment|risk)/.*', 'risk.delete'),
    _r(r'/delete/(audit-schedule|audit-finding)/.*', 'audit.delete'),
    _r(r'/delete/investigation/.*', 'investigation.delete'),
    _r(r'/delete/(training)/.*', 'training.manage'),
    _r(r'/delete/(bulletin|newsletter|survey|campaign|lesson)/.*', 'promotion.manage'),
    _r(r'/delete/spi-data/.*', 'spi.manage'),
    _r(r'/delete/moc/.*', 'moc.delete'),
    # printable records
    # the report itself also checks the starting record and every linked record
    _r(r'/pdf/integrated/.*', 'reports.hazard.view|reports.asr.view|reports.inbox|hazard.view|risk.view|'
                             'actions.view_own|actions.view_department'),
    _r(r'/pdf/hazard-report/.*', 'reports.hazard.view|reports.inbox'),
    _r(r'/pdf/asr/.*', 'reports.asr.view|reports.inbox'),
    _r(r'/pdf/voluntary/.*', 'reports.voluntary.view|reports.inbox'),
    _r(r'/pdf/confidential/.*', 'reports.inbox'),
    _r(r'/pdf/investigation/.*', 'investigation.view'),
    _r(r'/pdf/risk-assessment/.*', 'risk.view'),
    _r(r'/pdf/action/.*', 'actions.view_own|actions.view_department'),
    _r(r'/pdf/moc/.*', 'moc.view'),
    _r(r'/pdf/(audit|audit-finding)/.*', 'audit.view_all'),
    _r(r'/pdf/erp/.*', 'erp.view'),
    _r(r'/pdf/training/.*', 'training.manage'),
    _r(r'/pdf/spi-summary', 'spi.view'),
    _r(r'/spi/evidence/.*', '*'),                          # checked per file
    # reporting
    _r(r'/hazard-report', '*'),
    _r(r'/hazard-report/' + ID + '/safety-closure', 'reports.manage'),
    _r(r'/hazard-reports/' + ID + '/update-status', 'reports.manage'),
    _r(r'/hazard-reports/' + ID + '/decision', 'reports.manage'),
    _r(r'/hazard-reports(/.*)?', 'reports.hazard.view|reports.inbox'),
    _r(r'/asr', '*', WRITE),
    _r(r'/asr(/.*)?', 'reports.asr.view|reports.inbox'),
    # hazards and risk
    _r(r'/hazard-log/' + ID + '/(assign|update|accept-risk)', 'hazard.assign'),
    _r(r'/hazard-log/' + ID + '/start-ra', 'risk.create|hazard.assign'),
    *_module('/hazard-log', 'hazard.view', 'hazard.edit'),
    _r(r'/risk-assessments/import(/.*)?', 'risk.create'),
    _r(r'/risk-assessments/new', 'risk.create'),
    _r(r'/risk-assessments/' + ID + '/close', 'risk.approve'),
    *_module('/risk-assessments', 'risk.view', 'risk.edit'),
    *_module('/ra-wizard', 'risk.create', 'risk.create'),
    _r(r'/(risk-matrix|risk-register|srm-dashboard)', 'risk.view|hazard.view'),
    _r(r'/risk-register/' + ID + r'/(close|reopen)', 'risk.approve'),
    _r(r'/risk-register/' + ID + '/assign', 'risk.edit'),
    _r(r'/risk-register/' + ID + r'(/file/\d+)?', 'risk.view|hazard.view', READ),
    _r(r'/risk/' + ID, 'risk.view|hazard.view', READ),
    _r(r'/(risk|risk-action|control)(/.*)?', 'risk.edit', WRITE),
    _r(r'/quick-link', 'documents.manage|hazard.edit|audit.manage'),
    # actions
    _r(r'/safety-review(/.*)?', 'tasks.view_all'),
    _r(r'/manager-portal', 'tasks.submit', READ),     # the page itself requires a managed department
    _r(r'/actions/new', 'actions.create'),
    _r(r'/actions/' + ID + '/update', 'actions.view_own|actions.view_department|actions.edit'),
    _r(r'/actions(/.*)?', 'actions.view_own|actions.view_department'),
    # investigations
    _r(r'/investigations/new', 'investigation.create'),
    _r(r'/investigations/' + ID + '/assign-action', 'actions.create'),
    _r(r'/investigations/' + ID + '/close', 'investigation.close'),
    *_module('/investigations', 'investigation.view', 'investigation.edit'),
    # change
    _r(r'/moc/new', 'moc.create'),
    _r(r'/moc/' + ID + '/approve-dept', 'moc.approve_dept|moc.approve'),
    _r(r'/moc/' + ID + '/(approve-safety|approve-sm|approve-ae)', 'moc.approve'),
    _r(r'/moc/' + ID + '/close', 'moc.close'),
    _r(r'/moc/milestone/\d+/update', 'moc.view'),
    _r(r'/moc(/.*)?', 'moc.view', READ),
    _r(r'/moc(/.*)?', 'moc.edit|moc.create', WRITE),
    # legacy audit pages
    _r(r'/audits/' + ID + '/add-finding', 'audit.records|audit.manage'),
    *_module(r'/(audits|audit-checklists|audit-findings-report|audit-schedule-calendar|audit-plans|'
             r'audit-criteria|audit-schedule|audit-findings|audit-actions|audit-assurance|audit-dashboard)',
             'audit.view_all', 'audit.records|audit.manage'),
    _r(r'/traceability', 'audit.view_all|documents.manage'),
    # documents
    *_module(r'/(documents|dms)', 'documents.view', 'documents.manage'),
    *_module('/docs-lib', 'library.view', 'library.manage'),
    # promotion and training
    # every account is targeted by publications, so every account may read and confirm;
    # the monitoring pages check the manager's department themselves
    _r(r'/safety-promotion', '*', READ),
    _r(r'/safety-promotion/(my|read/[^/]+/[^/]+|records(/export)?)', '*', READ),
    _r(r'/safety-promotion/confirm/[^/]+/[^/]+', '*', WRITE),
    _r(r'/safety-promotion/survey/\d+/respond', 'promotion.view'),
    _r(r'/safety-promotion/training(/.*)?', 'training.manage'),
    _r(r'/safety-promotion/(distribution|email-log)(/.*)?', 'promotion.manage'),
    _r(r'/safety-promotion/survey/\d+/(analytics|responses|response/\d+)', 'promotion.manage'),
    _r(r'/safety-promotion/.*/(new|edit)', 'promotion.manage'),
    *_module('/safety-promotion', 'promotion.view', 'promotion.manage'),
    # assurance and governance
    _r(r'/compliance/(new|\d+/edit)', 'compliance.manage'),
    *_module('/compliance', 'compliance.view', 'compliance.manage'),
    *_module('/spi', 'spi.view', 'spi.manage'),
    *_module(r'/(safety-policy|safety-roles|safety-personnel)', 'policy.view|promotion.view', 'policy.manage'),
    _r(r'/erp-dashboard', 'erp.manage'),
    *_module('/erp', 'erp.view', 'erp.manage'),
    _r(r'/governance/risk-acceptance/submit/.*', 'risk.view|risk.edit'),
    _r(r'/governance/risk-acceptance/\d+(/print)?', '*'),               # department check follows
    _r(r'/governance/risk-acceptance/\d+/ae-decision', '*'),            # Accountable Executive only, in route
    *_module('/governance', 'governance.view', 'governance.manage'),
    _r(r'/api/dashboard-widgets', 'governance.view'),
    _r(r'/enforcement/(verification-queue|verify-action/.*)', 'actions.verify'),
    _r(r'/enforcement/confidential-access-log', 'logs.view|reports.inbox'),
    _r(r'/enforcement/regulatory-notifications(/.*)?', 'reports.manage|reports.inbox'),
    *_module(r'/enforcement/(safety-recommendations|investigation-timelines)',
             'investigation.view', 'investigation.edit'),
    *_module(r'/enforcement/(just-culture|sod-violations)', 'governance.view', 'governance.manage'),
    # own portal pages
    _r(r'/user/(reports|my-reports)', 'reports.hazard.view|reports.asr.view|reports.voluntary.view'),
    _r(r'/user/hazard-reports', 'reports.hazard.view'),
    _r(r'/user/asr-reports', 'reports.asr.view'),
    _r(r'/user/voluntary-reports', 'reports.voluntary.view'),
    _r(r'/user/hazard-log', 'hazard.view'),
    _r(r'/user/risk-assessments', 'risk.view'),
    _r(r'/user/my-actions', 'actions.view_own'),
    _r(r'/user/dept-actions', 'actions.view_department'),
    _r(r'/user/audit-findings', 'audit.finding.view|audit.view_all'),
    _r(r'/user/investigations', 'investigation.view'),
    _r(r'/user/moc', 'moc.view'),
    _r(r'/user/my-training', 'training.view'),
]


def rule_for(path, method):
    method = 'GET' if method in ('HEAD', 'OPTIONS') else method
    for pattern, methods, perm in POLICY:
        if (methods is None or method in methods) and pattern.match(path):
            return perm
    return None


def allowed(path, method='GET'):
    perm = rule_for(path, method)
    if session.get('admin_role') == 'admin' or perm == '*':
        return True
    return bool(perm) and perm != '!admin' and has(perm)


def can_open(href):
    """For menus: would this link be allowed?"""
    return allowed(href.split('?')[0], 'GET')


def refresh_session():
    """Apply account changes at once: disabled accounts are signed out, roles take effect."""
    u = current_user()
    if u is None or not u.is_active:
        session.clear()
        return False
    session['admin_role'] = u.role
    session['admin_name'] = u.full_name or u.username
    session['user_permissions'] = '' if u.role == 'admin' else json.dumps(module_boxes(current_permissions()))
    return True


def file_allowed(name):
    """Uploaded files follow the record they belong to."""
    for model, published in ((SafetyBulletin, ('Active', 'Archived')),
                             (SafetyNewsletter, ('Published', 'Archived')),
                             (SafetySurvey, ('Active', 'Closed'))):
        rec = model.query.filter_by(attachment=name).first()
        if rec is not None:                     # published to everyone; drafts to editors only
            return rec.status in published or has('promotion.manage')
    for model in (SafetyCampaign, LessonLearned):
        if model.query.filter_by(attachment=name).first():
            return has('promotion.view')
    action = Action.query.filter_by(evidence_filename=name).first()
    if action is not None:
        u = current_user()
        names = {n for n in (u.username, u.full_name) if n}
        return (action.owner in names or action.sag_member in names
                or has('records.all_departments|actions.verify')
                or (has('actions.view_department') and action.department_id in managed_departments(u)))
    return has('spi.view|audit.view_all|records.all_departments')


def _uploaded_file():
    """Name of the uploaded file being asked for, or None."""
    if request.path.startswith('/spi/evidence/'):
        return request.path[len('/spi/evidence/'):]
    if request.endpoint == 'static':
        name = posixpath.normpath((request.view_args or {}).get('filename', '')).lower()
        if name.startswith('evidence/'):
            return (request.view_args or {})['filename'].split('/')[-1]
    return None


def guard():
    """Return a response when the request must be refused, else None."""
    name = _uploaded_file()
    if name is not None:
        if not session.get('admin_logged_in') or not refresh_session() or not file_allowed(name):
            abort(403)
        return None
    if not session.get('admin_logged_in') or request.path.startswith('/static'):
        return None
    is_api = request.path.startswith('/api/')
    if not refresh_session():
        if is_api:
            return jsonify(status='error', message='Account is not active.'), 401
        flash('Your account is not active. Please contact the administrator.', 'error')
        return redirect(url_for('admin_login'))
    if allowed(request.path, request.method):
        return None
    if is_api:
        return jsonify(status='error', message='You do not have permission.'), 403
    flash('⚠ You do not have permission to open that page.', 'error')
    return redirect(url_for('user_dashboard'))


def init_app(app):
    app.jinja_env.globals.update(may=has, can_open=can_open)
