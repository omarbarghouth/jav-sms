"""
audit_module.py — Audit module
==============================
Annual plan -> notification -> schedule -> checklist -> findings ->
corrective actions -> report -> closure.

Uses the existing app database, users, login and design. URL prefix: /audit
"""
import calendar
import functools
import io
import re
from datetime import date, datetime, timedelta

from flask import (Blueprint, abort, flash, g, redirect, render_template,
                   request, send_file, session, url_for)
from sqlalchemy import event, inspect as sa_inspect, text

from models import (db, Action, ActionHistory, AuditChecklist, AuditFile, AuditFinding, AuditHistory,
                    AuditNotification, AuditPlan, AuditQuestion, AuditSchedule,
                    AuditSetting, Department, User)

audit = Blueprint('audit', __name__, url_prefix='/audit')

# supplied by app.py through configure()
_send_email = None
_new_id = None

ROLE_ADMIN = 'admin'
ROLE_AM = 'accountable_executive'     # Accountable Manager
ROLE_QM = 'compliance_quality'        # Quality Manager
ROLE_AUDITOR = 'auditor'
ROLE_RM = 'dept_manager'            # the SAG Member is the department's Responsible Manager
ROLE_LABELS = {ROLE_ADMIN: 'Admin', ROLE_AM: 'Accountable Manager', ROLE_QM: 'Quality Manager',
               ROLE_AUDITOR: 'Auditor', ROLE_RM: 'Manager', 'safety_manager': 'Safety Manager'}

AUDIT_TYPES = ['Internal', 'Compliance', 'External', 'Supplier / Contractor', 'Follow-up', 'Unannounced']
STANDARDS = ['San Marino CAA', 'ICAO Annexes', 'IS-BAO', 'IOSA', 'Company manuals']
STATUS_FLOW = ['Planned', 'Notified', 'Scheduled', 'In Progress', 'Report Issued', 'Closed']
RESULTS = ['Compliant', 'Non-compliant', 'Observation', 'Not Applicable']
LEVELS = ['Level 1', 'Level 2', 'Observation']
MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July',
          'August', 'September', 'October', 'November', 'December']
SETTING_DEFAULTS = {
    'notify_days_before': ('30', 'Notify this many days before the planned month starts'),
    'reminder_days_before': ('7', 'Send a reminder this many days before the audit'),
    'due_days_level1': ('14', 'Default due days for a Level 1 finding'),
    'due_days_level2': ('60', 'Default due days for a Level 2 finding'),
    'due_days_observation': ('90', 'Default due days for an observation'),
    'finding_reminder_days': ('7', 'Remind the responsible manager this many days before the due date'),
}
MAX_FILE_BYTES = 5 * 1024 * 1024


def configure(send_email, new_id):
    global _send_email, _new_id
    _send_email, _new_id = send_email, new_id


def migrate(app):
    """Additive migration: new columns on the existing audit tables."""
    wanted = {
        'audit_plans': [('standard', 'VARCHAR(60)'), ('responsible_id', 'INTEGER')],
        'audit_schedules': [
            ('number', 'VARCHAR(20)'), ('standard', 'VARCHAR(60)'), ('lead_auditor_id', 'INTEGER'),
            ('auditor_ids', 'VARCHAR(200)'), ('responsible_id', 'INTEGER'), ('audit_time', 'VARCHAR(10)'),
            ('location', 'VARCHAR(150)'), ('report_issued_by', 'VARCHAR(100)'), ('report_issued_date', 'VARCHAR(20)')],
        'audit_checklists': [
            ('reference', 'VARCHAR(200)'), ('official_text', 'TEXT'), ('standard', 'VARCHAR(60)'),
            ('result', 'VARCHAR(20)'), ('question_id', 'INTEGER')],
        'audit_findings': [
            ('record_type', 'VARCHAR(15)'), ('checklist_id', 'INTEGER'), ('question_ref', 'VARCHAR(200)'),
            ('question_text', 'TEXT'), ('official_text', 'TEXT'), ('auditor_comment', 'TEXT'),
            ('responsible_id', 'INTEGER'), ('corrective_action', 'TEXT'), ('preventive_action', 'TEXT')],
    }
    for table, cols in wanted.items():
        try:
            have = {c['name'] for c in sa_inspect(db.engine).get_columns(table)}
        except Exception as e:
            app.logger.warning(f'audit migrate {table}: {e}')
            continue
        for col, typedef in cols:
            if col not in have:
                try:
                    with db.engine.begin() as conn:
                        conn.execute(text(f'ALTER TABLE {table} ADD COLUMN {col} {typedef}'))
                except Exception as e:
                    app.logger.warning(f'audit migrate {table}.{col}: {e}')

    # the separate "Responsible Manager" account type was merged into SAG Member
    try:
        for u in User.query.filter_by(role='responsible_manager').all():
            u.role = 'dept_manager'
        db.session.commit()
    except Exception:
        db.session.rollback()


def number_existing_audits():
    """Give older audits an AUD-YYYY-NNN number (runs once per record)."""
    try:
        rows = AuditSchedule.query.filter(AuditSchedule.number.is_(None)).order_by(AuditSchedule.created_at).all()
        for s in rows:
            year = (s.plan.year if s.plan else (s.created_at or datetime.utcnow()).year)
            s.number = next_number('AUD', year)
            db.session.flush()
        if rows:
            db.session.commit()
    except Exception:
        db.session.rollback()


def next_number(prefix, year):
    head = f'{prefix}-{year}-'
    col = AuditSchedule.number if prefix == 'AUD' else AuditFinding.finding_ref
    top = 0
    for (val,) in db.session.query(col).filter(col.like(head + '%')).all():
        tail = val[len(head):]
        if tail.isdigit():
            top = max(top, int(tail))
    return f'{head}{top + 1:03d}'


# ── Change history: every insert / update / delete on audit records ──────────
_TRACKED = (AuditPlan, AuditSchedule, AuditChecklist, AuditFinding, AuditQuestion, AuditSetting, AuditFile)
_SKIP_FIELDS = {'created_at', 'cap_completion_pct'}

for _model in _TRACKED:                     # make old values available on change
    for _attr in _model.__mapper__.column_attrs:
        event.listen(getattr(_model, _attr.key), 'set', lambda *a: None, active_history=True)


def _actor():
    try:
        return session.get('admin_name') or session.get('admin_user') or 'System'
    except RuntimeError:
        return 'System'


def _ids_for(obj):
    """(audit_id, plan_id) a record belongs to."""
    if isinstance(obj, AuditSchedule):
        return obj.id, obj.plan_id
    if isinstance(obj, (AuditChecklist, AuditFinding)):
        return obj.schedule_id, None
    if isinstance(obj, AuditFile):
        return obj.audit_id, None
    if isinstance(obj, AuditPlan):
        return None, obj.id
    return None, None


def _record_history(sess, flush_ctx):
    rows = []
    who, now = _actor(), datetime.utcnow()
    for action, objs in (('created', sess.new), ('changed', sess.dirty), ('deleted', sess.deleted)):
        for obj in objs:
            if not isinstance(obj, _TRACKED):
                continue
            state = sa_inspect(obj)
            ident = getattr(obj, 'id', None) or getattr(obj, 'key', None)
            aid, pid = _ids_for(obj)
            base = dict(audit_id=aid, plan_id=pid, entity=type(obj).__name__.replace('Audit', ''),
                        entity_id=str(ident), action=action, username=who, at=now,
                        field=None, old_value=None, new_value=None)
            if action != 'changed':
                rows.append(base)
                continue
            for attr in state.mapper.column_attrs:
                if attr.key in _SKIP_FIELDS:
                    continue
                hist = state.attrs[attr.key].history
                if not hist.has_changes():
                    continue
                old = hist.deleted[0] if hist.deleted else None
                new = hist.added[0] if hist.added else None
                if (old or '') == (new or ''):
                    continue
                rows.append(dict(base, field=attr.key,
                                 old_value=None if old is None else str(old),
                                 new_value=None if new is None else str(new)))
    if rows:
        sess.connection().execute(AuditHistory.__table__.insert(), rows)


event.listen(db.session, 'after_flush', _record_history)


# ── Users, roles and access ──────────────────────────────────────────────────
def me():
    if 'audit_me' not in g:
        g.audit_me = User.query.filter_by(username=session.get('admin_user')).first()
    return g.audit_me


def role():
    return session.get('admin_role', '')


def is_admin():
    return role() == ROLE_ADMIN


def can_manage():                 # plan entries, scheduling, library, settings
    return role() in (ROLE_ADMIN, ROLE_QM)


def can_approve_plan():
    return role() in (ROLE_ADMIN, ROLE_AM)


def view_all():
    return role() in (ROLE_ADMIN, ROLE_QM, ROLE_AM, 'safety_manager')


def team_ids(s):
    ids = [int(x) for x in (s.auditor_ids or '').split(',') if x.strip().isdigit()]
    if s.lead_auditor_id:
        ids.insert(0, s.lead_auditor_id)
    return list(dict.fromkeys(ids))


def my_id():
    u = me()
    return u.id if u else None


def is_team(s):
    return my_id() in team_ids(s)


def can_audit(s):                 # fill in the checklist, start the audit
    return is_admin() or role() == ROLE_QM or is_team(s)


def is_lead(s):
    return is_admin() or (s.lead_auditor_id is not None and s.lead_auditor_id == my_id())


def can_view(s):
    if view_all() or is_team(s) or (s.responsible_id and s.responsible_id == my_id()):
        return True
    return any(f.responsible_id == my_id() for f in s.findings)


def visible_audits():
    rows = AuditSchedule.query.all()
    return rows if view_all() else [s for s in rows if can_view(s)]


def get_audit(sid):
    s = AuditSchedule.query.get_or_404(sid)
    if not can_view(s):
        abort(403)
    return s


def deny(msg, fallback='audit.dashboard'):
    flash(msg, 'error')
    return redirect(request.referrer or url_for(fallback))


def login_required(f):
    @functools.wraps(f)
    def wrapper(*a, **kw):
        if not session.get('admin_logged_in'):
            return redirect(url_for('admin_login', next=request.path))
        return f(*a, **kw)
    return wrapper


def user_name(uid):
    if not uid:
        return '—'
    u = User.query.get(uid)
    return (u.full_name or u.username) if u else '—'


def active_users():
    return User.query.filter_by(is_active=True).order_by(User.full_name).all()


# ── Settings ─────────────────────────────────────────────────────────────────
def setting(key):
    row = AuditSetting.query.get(key)
    return row.value if row else SETTING_DEFAULTS.get(key, ('', ''))[0]


def setting_int(key):
    try:
        return max(0, int(setting(key)))
    except (TypeError, ValueError):
        return int(SETTING_DEFAULTS[key][0])


def display_status(s):
    """Map statuses written by the previous audit screens onto the new flow."""
    return {'Completed': 'Closed'}.get(s.status, s.status or 'Planned')


def month_start(s):
    if s.plan and s.plan.year and s.plan.month:
        return date(s.plan.year, s.plan.month, 1)
    return None


def audit_date(s):
    try:
        return datetime.strptime(s.scheduled_date or '', '%Y-%m-%d').date()
    except ValueError:
        return None


def area_name(s):
    return s.department.name if s.department else '—'


# ── Who answers for an area ─────────────────────────────────────────────────
def area_manager_id(department_id):
    """The SAG Member of a department is its Responsible Manager."""
    if not department_id:
        return None
    u = User.query.filter_by(role=ROLE_RM, department_id=department_id, is_active=True).order_by(User.id).first()
    return u.id if u else None


def responsible_for(s):
    """Who receives this audit's findings."""
    chosen = User.query.get(s.responsible_id) if s.responsible_id else None
    if chosen and chosen.is_active and chosen.role == ROLE_RM:
        return chosen.id
    return area_manager_id(s.department_id) or (chosen.id if chosen and chosen.is_active else None)


def send_findings(s):
    """Give every open finding to its responsible manager and tell them."""
    default = responsible_for(s)
    sent = 0
    for f in s.findings:
        if is_obs(f) or f.status not in ('Open',):
            continue
        uid = f.responsible_id or default
        if not uid:
            continue
        if not f.severity:
            f.severity = 'Level 2'
        f.record_type = 'Finding'
        f.responsible_id = uid
        f.assigned_to = f.cap_responsible = user_name(uid)
        f.assigned_dept = area_name(s)[:100]
        f.assigned_date = date.today().isoformat()
        f.cap_due_date = f.cap_due_date or due_default(f.severity)
        f.status = 'Assigned'
        notify([uid], f'assign:{f.id}:{uid}', 'New finding for your area',
               f'{f.finding_ref} ({f.severity}) from audit {s.number}, {area_name(s)}. '
               f'{f.question_text or ""} — Auditor comment: {f.auditor_comment or "none"}. '
               f'Please send your corrective action by {f.cap_due_date}.', f'/audit/finding/{f.id}')
        sent += 1
    return sent


# ── Notifications (in the system + email) ────────────────────────────────────
def notify(user_ids, key, title, body, link):
    """Create one notification per user. `key` stops the same notice being sent twice."""
    for uid in dict.fromkeys(i for i in user_ids if i):
        u = User.query.get(uid)
        if not u or not u.is_active:
            continue
        if key and AuditNotification.query.filter_by(user_id=uid, dedupe_key=key).first():
            continue
        status = 'No email address on file'
        if u.email and _send_email:
            try:
                base = request.host_url.rstrip('/')
            except RuntimeError:
                base = ''
            html = (f'<p>Hello {u.first_name or u.full_name or u.username},</p><p>{body}</p>'
                    f'<p><a href="{base}{link}">Open in AviaS</a></p>')
            try:
                sent, err = _send_email([u.email], f'AviaS Audit: {title}', html)
                status = 'Sent' if sent else str(err)[:200]
            except Exception as e:
                status = str(e)[:200]
        db.session.add(AuditNotification(user_id=uid, dedupe_key=key, title=title[:200],
                                         body=body, link=link, email_status=status))
        db.session.flush()


def role_ids(*roles):
    ids = [u.id for u in User.query.filter(User.role.in_(roles), User.is_active.is_(True)).all()]
    # without a separate Quality / Accountable Manager account, the Admin receives these
    if not ids and set(roles) & {ROLE_QM, ROLE_AM}:
        return role_ids(ROLE_ADMIN)
    return ids


def send_waiting():
    """Issued reports whose findings are still without a manager."""
    for s in AuditSchedule.query.filter(AuditSchedule.status == 'Report Issued').all():
        send_findings(s)
    db.session.flush()


def run_reminders(today=None):
    """30-day notice, 7-day reminder, finding due reminders and overdue alerts."""
    today = today or date.today()
    before_month = setting_int('notify_days_before')
    before_audit = setting_int('reminder_days_before')
    quality = role_ids(ROLE_QM)

    for s in AuditSchedule.query.filter(AuditSchedule.status.in_(['Planned', 'Notified', 'Scheduled'])).all():
        link = f'/audit/a/{s.id}'
        start = month_start(s)
        if start:
            end = date(start.year, start.month, calendar.monthrange(start.year, start.month)[1])
            if start - timedelta(days=before_month) <= today <= end:
                notify(quality + [s.responsible_id], f'month:{s.id}:{start:%Y-%m}',
                       'You have an audit planned this month',
                       f'You have an audit planned this month. {s.number}: {area_name(s)}, '
                       f'{s.audit_type}, {MONTHS[start.month - 1]} {start.year}.', link)
                if s.status == 'Planned':
                    s.status = 'Notified'
        target = audit_date(s) or start
        if target and target - timedelta(days=before_audit) <= today <= target:
            notify(quality + [s.responsible_id] + team_ids(s), f'soon:{s.id}:{target.isoformat()}',
                   'Audit reminder',
                   f'Reminder: audit {s.number} ({area_name(s)}) is due on {target.isoformat()}.', link)

    send_waiting()
    remind = setting_int('finding_reminder_days')
    for f in AuditFinding.query.filter(AuditFinding.record_type == 'Finding',
                                       AuditFinding.status.in_(['Assigned', 'Returned'])).all():
        if not f.cap_due_date:
            continue
        link = f'/audit/finding/{f.id}'
        try:
            due = datetime.strptime(f.cap_due_date, '%Y-%m-%d').date()
        except ValueError:
            continue
        if today > due:
            notify([f.responsible_id] + quality, f'overdue:{f.id}:{f.cap_due_date}',
                   'Corrective action overdue', f'{f.finding_ref} was due on {f.cap_due_date} and is overdue.', link)
        elif due - timedelta(days=remind) <= today:
            notify([f.responsible_id], f'due:{f.id}:{f.cap_due_date}',
                   'Corrective action due soon', f'{f.finding_ref} is due on {f.cap_due_date}.', link)
    db.session.commit()


_last_run = {'day': None}


@audit.before_app_request
def daily_reminders():
    """Run the reminder check once a day, on the first signed-in request."""
    if _last_run['day'] == date.today() or not session.get('admin_logged_in') \
            or request.path.startswith('/static'):
        return
    _last_run['day'] = date.today()
    try:
        run_reminders()
    except Exception:
        db.session.rollback()


@audit.app_context_processor
def audit_context():
    unread, visible = 0, False
    if session.get('admin_logged_in'):
        try:
            u = me()
            visible = role() in (ROLE_ADMIN, ROLE_QM, ROLE_AM, ROLE_AUDITOR, ROLE_RM, 'safety_manager')
            if u:
                unread = AuditNotification.query.filter_by(user_id=u.id, is_read=False).count()
                if not visible:
                    visible = AuditFinding.query.filter_by(responsible_id=u.id).first() is not None \
                        or AuditSchedule.query.filter_by(responsible_id=u.id).first() is not None
        except Exception:
            db.session.rollback()
    pending = []
    if session.get('admin_logged_in') and request.path == '/user/dashboard':
        try:
            if me():
                pending = AuditFinding.query.filter(AuditFinding.responsible_id == me().id,
                                                    AuditFinding.status.in_(['Assigned', 'Returned'])).all()
        except Exception:
            db.session.rollback()
    return dict(audit_unread=unread, audit_menu_visible=visible, audit_pending=pending)


@audit.app_template_global()
def audit_user_name(uid):
    return user_name(uid)


@audit.app_template_global()
def audit_status(s):
    return display_status(s)


@audit.route('/notifications', methods=['GET', 'POST'])
@login_required
def notifications():
    u = me()
    q = AuditNotification.query.filter_by(user_id=u.id if u else -1)
    if request.method == 'POST':
        q.filter_by(is_read=False).update({'is_read': True})
        db.session.commit()
        return redirect(url_for('audit.notifications'))
    return render_template('auditm/notifications.html',
                           rows=q.order_by(AuditNotification.created_at.desc()).limit(100).all())


@audit.route('/notifications/<int:nid>/open')
@login_required
def open_notification(nid):
    n = AuditNotification.query.get_or_404(nid)
    if not me() or n.user_id != me().id:
        abort(403)
    n.is_read = True
    db.session.commit()
    return redirect(n.link if n.link.startswith('/audit/') else url_for('audit.notifications'))


@audit.route('/settings', methods=['GET', 'POST'])
@login_required
def settings():
    if not can_manage():
        return deny('Only an Admin can change audit settings.')
    if request.method == 'POST':
        if request.form.get('action') == 'run':
            run_reminders()
            flash('✓ Reminder check completed.', 'success')
        else:
            for key in SETTING_DEFAULTS:
                val = request.form.get(key, '').strip()
                if val.isdigit() and int(val) <= 730:
                    row = AuditSetting.query.get(key)
                    if not row:
                        db.session.add(AuditSetting(key=key, value=val))
                    elif row.value != val:
                        row.value = val
            db.session.commit()
            flash('✓ Settings saved.', 'success')
        return redirect(url_for('audit.settings'))
    history = AuditHistory.query.filter_by(entity='Setting').order_by(AuditHistory.at.desc()).limit(20).all()
    return render_template('auditm/settings.html', history=history,
                           items=[(k, setting(k), v[1]) for k, v in SETTING_DEFAULTS.items()])


# ═══ STEP 1 · ANNUAL AUDIT PLAN ═════════════════════════════════════════════
def _plan_from_form(p, f):
    p.year = int(f['year'])
    p.month = int(f['month'])
    p.department_id = int(f['department_id'])
    p.audit_type = f['audit_type'] if f['audit_type'] in AUDIT_TYPES else AUDIT_TYPES[0]
    p.responsible_id = f.get('responsible_id', type=int) or area_manager_id(p.department_id)
    p.responsible_manager = user_name(p.responsible_id) if p.responsible_id else ''
    p.scope = f.get('scope', '').strip()


def create_audit_for(p):
    """One audit record for one approved planned audit."""
    if AuditSchedule.query.filter_by(plan_id=p.id).first():
        return None
    s = AuditSchedule(id=_new_id('AUD'), number=next_number('AUD', p.year), plan_id=p.id,
                      department_id=p.department_id, audit_type=p.audit_type, standard=p.standard,
                      responsible_id=p.responsible_id, scope=p.scope, scheduled_date='', status='Planned')
    db.session.add(s)
    db.session.flush()
    return s


@audit.route('/plan', methods=['GET', 'POST'])
@login_required
def plan():
    year = request.args.get('year', date.today().year, type=int)
    if request.method == 'POST':
        if not can_manage():
            return deny('Only an Admin can add to the plan.')
        f = request.form
        if not all(f.get(k) for k in ('year', 'month', 'department_id', 'audit_type')):
            return deny('Please fill in area, audit type and month.')
        p = AuditPlan(id=_new_id('PLAN'), status='Planned', approval_status='Draft')
        _plan_from_form(p, f)
        db.session.add(p)
        db.session.commit()
        flash(f'✓ Added to the {p.year} plan. Approve the plan to create the audit.', 'success')
        return redirect(url_for('audit.plan', year=p.year))

    plans = AuditPlan.query.filter(AuditPlan.year == year, AuditPlan.status != 'Cancelled').all()
    if not view_all():
        mine = {s.plan_id for s in visible_audits()}
        plans = [p for p in plans if p.id in mine]
    departments = Department.query.order_by(Department.name).all()
    matrix = {d.id: {m: [] for m in range(1, 13)} for d in departments}
    for p in plans:
        if p.department_id in matrix and p.month:
            matrix[p.department_id][p.month].append(p)
    # waiting = not yet approved, or approved earlier but without an audit record
    drafts = [p for p in plans if p.approval_status != 'Approved'
              or (not p.schedules and p.status != 'Completed')]
    edit = AuditPlan.query.get(request.args.get('edit')) if request.args.get('edit') else None
    return render_template('auditm/plan.html', year=year, departments=departments, matrix=matrix,
                           plans=plans, drafts=drafts, edit=edit, months=MONTHS, types=AUDIT_TYPES,
                           standards=STANDARDS, users=active_users(), can_manage=can_manage(),
                           can_approve=can_approve_plan(),
                           years=range(date.today().year - 1, date.today().year + 3))


@audit.route('/plan/<pid>/edit', methods=['POST'])
@login_required
def plan_edit(pid):
    p = AuditPlan.query.get_or_404(pid)
    if not can_manage():
        return deny('Only an Admin can change the plan.')
    if p.approval_status == 'Approved':
        return deny('This entry is approved. Change the date on the audit itself.')
    _plan_from_form(p, request.form)
    db.session.commit()
    flash('✓ Plan entry updated.', 'success')
    return redirect(url_for('audit.plan', year=p.year))


@audit.route('/plan/<pid>/delete', methods=['POST'])
@login_required
def plan_delete(pid):
    p = AuditPlan.query.get_or_404(pid)
    if not can_manage():
        return deny('Only an Admin can delete plan entries.')
    if AuditSchedule.query.filter_by(plan_id=pid).first():
        return deny('This entry already has an audit. Delete the audit instead.')
    year = p.year
    db.session.delete(p)
    db.session.commit()
    flash('✓ Plan entry removed.', 'success')
    return redirect(url_for('audit.plan', year=year))


@audit.route('/plan/approve', methods=['POST'])
@login_required
def plan_approve():
    if not can_approve_plan():
        return deny('Only an Admin can approve the audit plan.')
    year = int(request.form['year'])
    who = session.get('admin_name') or session.get('admin_user')
    created, skipped = 0, 0
    for p in AuditPlan.query.filter(AuditPlan.year == year, AuditPlan.status != 'Cancelled').all():
        if p.approval_status != 'Approved':
            p.approval_status, p.approved_by = 'Approved', who
            p.approved_date = date.today().isoformat()
            if p.status == 'Planned':
                p.status = 'Approved'
        if p.status == 'Completed':
            continue
        if not p.department_id or not p.month:
            skipped += 1
            continue
        if create_audit_for(p):
            created += 1
    db.session.commit()
    run_reminders()
    flash(f'✓ {year} audit plan approved. {created} audit record(s) created.', 'success')
    if skipped:
        flash(f'⚠ {skipped} old entr(ies) without area or month were not turned into audits.', 'warning')
    return redirect(url_for('audit.plan', year=year))


# ═══ STEP 3 · AUDITORS, SCHEDULE, CALENDAR ══════════════════════════════════
TABS = [('details', 'Details'), ('team', 'Auditors & Schedule'), ('checklist', 'Checklist'),
        ('findings', 'Findings'), ('actions', 'Actions'), ('report', 'Report'), ('history', 'History')]
TAB_CONTEXT = {}                      # tab key -> function(audit) returning extra template values


def back_to(sid, tab):
    return redirect(url_for('audit.audit_page', sid=sid, tab=tab))


def auditor_pool():
    return User.query.filter(User.is_active.is_(True),
                             User.role.in_([ROLE_AUDITOR, ROLE_QM, ROLE_ADMIN])).order_by(User.full_name).all()


def next_step(s):
    """One plain sentence: what has to happen now, who does it, and where."""
    st = display_status(s)
    if st in ('Planned', 'Notified'):
        return ('Choose the auditors, date, time and place.', 'Admin', 'team', 'Schedule audit')
    if st == 'Scheduled':
        if not checklist_items(s):
            return ('Prepare the checklist.', 'Admin / lead auditor', 'checklist', 'Open checklist')
        return ('Do the audit and record a result for each question.', 'Admin / lead auditor', 'checklist', 'Open checklist')
    if st == 'In Progress':
        left = sum(1 for i in checklist_items(s) if not item_result(i))
        if left:
            return (f'{left} question(s) still need a result.', 'Admin / lead auditor', 'checklist', 'Open checklist')
        return ('All questions are answered. Issue the report.', 'Admin / lead auditor', 'report',
                'Issue report')
    if st == 'Report Issued':
        open_ = [f for f in s.findings if not is_obs(f) and f.status != 'Closed']
        if not open_:
            return ('All findings are closed. Close the audit.', 'Admin', 'report', 'Close audit')
        if any(f.status in ('Open', 'Assigned', 'Returned') for f in open_):
            return ('Waiting for root cause and corrective action.', 'Manager', 'findings', 'View findings')
        if any(f.status == 'Submitted' for f in open_):
            return ('Review the corrective action: accept or return.', 'Admin / auditor', 'findings', 'View findings')
        return ('Close the accepted finding(s).', 'Admin', 'findings', 'View findings')
    return None


@audit.route('/a/<sid>')
@login_required
def audit_page(sid):
    s = get_audit(sid)
    tab = request.args.get('tab', 'details')
    if tab not in dict(TABS):
        tab = 'details'
    ctx = dict(a=s, tab=tab, tabs=TABS, status=display_status(s), flow=STATUS_FLOW, area=area_name(s),
               months=MONTHS, team=[User.query.get(i) for i in team_ids(s)],
               can_manage=can_manage(), can_audit=can_audit(s), is_lead=is_lead(s), uid=my_id())
    ctx['next_step'] = next_step(s)
    ctx['manager_id'] = responsible_for(s)
    if tab in TAB_CONTEXT:
        ctx.update(TAB_CONTEXT[tab](s))
    return render_template('auditm/audit.html', **ctx)


TAB_CONTEXT['team'] = lambda s: dict(pool=auditor_pool(), users=active_users(),
                                     selected=team_ids(s))


@audit.route('/a/<sid>/team', methods=['POST'])
@login_required
def save_team(sid):
    s = get_audit(sid)
    if not can_manage():
        return deny('Only an Admin can assign auditors and schedule audits.')
    if display_status(s) in ('Report Issued', 'Closed'):
        return deny('The report has been issued. The schedule can no longer change.')
    f = request.form
    lead = f.get('lead_auditor_id', type=int)
    others = [int(x) for x in f.getlist('auditor_ids') if x.isdigit() and int(x) != lead]
    responsible = f.get('responsible_id', type=int)
    when, at, where = f.get('scheduled_date', ''), f.get('audit_time', ''), f.get('location', '').strip()[:150]
    try:
        datetime.strptime(when, '%Y-%m-%d')
    except ValueError:
        when = ''
    if not (lead and responsible and when and at and where):
        flash('Lead auditor, responsible manager, date, time and location are all required.', 'error')
        return back_to(sid, 'team')
    pool = {u.id: u for u in auditor_pool()}
    for uid in [lead] + others:
        u = pool.get(uid)
        if not u:
            flash('Select auditors from the list.', 'error')
            return back_to(sid, 'team')
        if u.department_id and u.department_id == s.department_id:
            flash(f'✗ {u.full_name or u.username} belongs to {area_name(s)} and cannot audit their own department.', 'error')
            return back_to(sid, 'team')
        if uid == responsible:
            flash(f'✗ {u.full_name or u.username} is the responsible manager and cannot also audit this area.', 'error')
            return back_to(sid, 'team')

    for other in AuditSchedule.query.filter(AuditSchedule.scheduled_date == when, AuditSchedule.id != s.id).all():
        clash = set(team_ids(other)) & set([lead] + others)
        for uid in clash:
            flash(f'⚠ {user_name(uid)} already has audit {other.number} on {when}.', 'warning')

    before = (s.lead_auditor_id, s.auditor_ids or '', s.responsible_id, s.scheduled_date or '',
              s.audit_time or '', s.location or '')
    old_team = team_ids(s)
    s.lead_auditor_id = lead
    s.auditor_ids = ','.join(str(i) for i in others)
    s.lead_auditor = user_name(lead)
    s.audit_team = ', '.join(user_name(i) for i in others)[:200]
    s.responsible_id = responsible
    s.scheduled_date, s.audit_time, s.location = when, at, where
    after = (s.lead_auditor_id, s.auditor_ids, s.responsible_id, when, at, where)
    changed = before != after
    was_scheduled = bool(before[3] and before[0])
    if display_status(s) in ('Planned', 'Notified'):
        s.status = 'Scheduled'
    if changed:
        word = 'changed' if was_scheduled else 'scheduled'
        stamp = datetime.utcnow().strftime('%Y%m%d%H%M%S%f')
        notify(team_ids(s) + old_team + [responsible], f'sched:{s.id}:{stamp}', f'Audit {word}',
               f'Audit {s.number} ({area_name(s)}) is {word}: {when} at {at}, {where}. '
               f'Lead auditor: {s.lead_auditor}.', f'/audit/a/{s.id}')
    db.session.commit()
    flash('✓ Schedule saved.' + (' Auditors and auditee notified.' if changed else ''), 'success')
    return back_to(sid, 'team')


@audit.route('/schedule')
@login_required
def schedule():
    today = date.today()
    year = request.args.get('year', today.year, type=int)
    month = min(12, max(1, request.args.get('month', today.month, type=int)))
    rows = visible_audits()
    by_day, month_list = {}, []
    for s in rows:
        d = audit_date(s)
        if d and d.year == year and d.month == month:
            by_day.setdefault(d.day, []).append(s)
            month_list.append(s)
    unscheduled = sorted((s for s in rows if not audit_date(s) and display_status(s) != 'Closed' and s.plan),
                         key=lambda s: (s.plan.year, s.plan.month or 0))
    prev = (year - 1, 12) if month == 1 else (year, month - 1)
    nxt = (year + 1, 1) if month == 12 else (year, month + 1)
    return render_template('auditm/schedule.html', year=year, month=month, month_name=MONTHS[month - 1],
                           weeks=calendar.monthcalendar(year, month), by_day=by_day, prev=prev, nxt=nxt,
                           month_list=sorted(month_list, key=lambda s: s.scheduled_date),
                           unscheduled=unscheduled, months=MONTHS, today=today)


# ═══ STEP 4 · QUESTION LIBRARY AND CHECKLIST ════════════════════════════════
def save_files(s, entity, entity_id, files):
    """Store uploaded evidence in the database."""
    for fl in files:
        if not fl or not fl.filename:
            continue
        data = fl.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            flash(f'⚠ {fl.filename} is larger than 5 MB and was not saved.', 'warning')
            continue
        name = re.sub(r'[\\/\r\n"]+', '_', fl.filename)[-200:]
        db.session.add(AuditFile(audit_id=s.id, entity=entity, entity_id=str(entity_id), filename=name,
                                 content_type=(fl.mimetype or 'application/octet-stream')[:100],
                                 data=data, uploaded_by=_actor()))


def files_by_entity(audit_id, entity):
    out = {}
    for f in AuditFile.query.filter_by(audit_id=audit_id, entity=entity).order_by(AuditFile.uploaded_at).all():
        out.setdefault(f.entity_id, []).append(f)
    return out


@audit.route('/file/<int:fid>')
@login_required
def download_file(fid):
    f = AuditFile.query.get_or_404(fid)
    get_audit(f.audit_id)                                   # access check
    return send_file(io.BytesIO(f.data), mimetype='application/octet-stream',
                     as_attachment=True, download_name=f.filename)


def _question_from_form(qn, f):
    dep = f.get('department_id', type=int)
    qn.department_id = dep or None
    qn.standard = ''
    qn.reference = f.get('reference', '').strip()[:200]
    qn.official_text = f.get('official_text', '').strip()
    qn.question = f.get('question', '').strip()


@audit.route('/checklists', methods=['GET', 'POST'])
@login_required
def checklists():
    if request.method == 'POST':
        if not can_manage():
            return deny('Only an Admin can change the question library.')
        action = request.form.get('action')
        if action == 'bulk':
            dep = request.form.get('department_id', type=int)
            if not dep or not Department.query.get(dep):
                return deny('Choose the department first.')
            have = {q.question for q in AuditQuestion.query.filter_by(department_id=dep)}
            lines = [x.strip() for x in request.form.get('questions', '').splitlines() if x.strip()]
            new = [x for x in dict.fromkeys(lines) if x not in have]
            for line in new:
                db.session.add(AuditQuestion(department_id=dep, standard='', reference='',
                                             official_text='', question=line))
            db.session.commit()
            flash(f'✓ {len(new)} question(s) saved to the checklist.', 'success')
            return redirect(url_for('audit.checklists', area=dep))
        if action == 'add':
            qn = AuditQuestion()
            _question_from_form(qn, request.form)
            if not qn.question:
                return deny('The question is required.')
            db.session.add(qn)
            flash('✓ Question added.', 'success')
        else:
            qn = AuditQuestion.query.get_or_404(request.form.get('id', type=int))
            if action == 'toggle':
                qn.is_active = not qn.is_active
            elif action == 'delete':
                db.session.delete(qn)
                flash('✓ Question removed. Existing audit checklists keep their copy.', 'success')
            elif action == 'edit':
                _question_from_form(qn, request.form)
                flash('✓ Question updated.', 'success')
        db.session.commit()
        return redirect(url_for('audit.checklists', area=request.args.get('area', '')))
    area = request.args.get('area', '')
    q = AuditQuestion.query
    if area.isdigit():
        q = q.filter(AuditQuestion.department_id == int(area))
    edit = AuditQuestion.query.get(request.args.get('edit', type=int) or 0)
    counts = {}
    for row in AuditQuestion.query.filter_by(is_active=True):
        counts[row.department_id] = counts.get(row.department_id, 0) + 1
    return render_template('auditm/checklists.html', counts=counts, rows=q.order_by(AuditQuestion.department_id, AuditQuestion.id).all(),
                           departments=Department.query.order_by(Department.name).all(),
                           area=area, edit=edit, can_manage=can_manage())


IMPORT_COLUMNS = ['Area', 'Reference', 'Official text', 'Question']


@audit.route('/checklists/template.xlsx')
@login_required
def import_template():
    import openpyxl
    from openpyxl.styles import Font
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Questions'
    ws.append(IMPORT_COLUMNS)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for col, width in zip('ABCD', (26, 22, 60, 60)):
        ws.column_dimensions[col].width = width
    info = wb.create_sheet('Instructions')
    info.append(['Area: department name or code. Leave empty for a question that applies to every area.'])
    info.append(['Reference and Official text: copy from the source. Leave empty if you do not have them.'])
    info.append(['Question: required.'])
    info.column_dimensions['A'].width = 110
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name='audit_questions_template.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@audit.route('/checklists/import', methods=['POST'])
@login_required
def import_questions():
    if not can_manage():
        return deny('Only an Admin can import questions.')
    fl = request.files.get('file')
    if not fl or not fl.filename.lower().endswith('.xlsx'):
        return deny('Choose an .xlsx file.')
    try:
        import openpyxl
        ws = openpyxl.load_workbook(io.BytesIO(fl.read()), read_only=True, data_only=True).worksheets[0]
        rows = list(ws.iter_rows(values_only=True))
    except Exception:
        return deny('That file could not be read as an Excel workbook.')
    cell = lambda v: '' if v is None else str(v).strip()
    header = [cell(v).lower() for v in (rows[0] if rows else [])]
    if 'question' not in header:
        return deny('The first row must have the column names. Download the template.')
    col = {name.lower(): header.index(name.lower()) for name in IMPORT_COLUMNS if name.lower() in header}
    areas = {}
    for d in Department.query.all():
        areas[d.name.lower()] = d.id
        areas[d.code.lower()] = d.id
    have = {(q.department_id, q.reference or '', q.question) for q in AuditQuestion.query.all()}
    added, skipped, errors = 0, 0, []
    for n, row in enumerate(rows[1:], start=2):
        get = lambda k: cell(row[col[k]]) if k in col and col[k] < len(row) else ''
        if not any(cell(v) for v in row):
            continue
        area = get('area').lower()
        if area and area != 'all' and area not in areas:
            errors.append(f'row {n}: unknown area "{get("area")}"')
            continue
        if not get('question'):
            errors.append(f'row {n}: no question')
            continue
        key = (areas.get(area), get('reference')[:200], get('question'))
        if key in have:
            skipped += 1
            continue
        have.add(key)
        db.session.add(AuditQuestion(department_id=key[0], standard='', reference=key[1],
                                     official_text=get('official text'), question=key[2]))
        added += 1
    db.session.commit()
    flash(f'✓ {added} question(s) imported. {skipped} duplicate(s) skipped.', 'success')
    if errors:
        flash('⚠ Not imported: ' + '; '.join(errors[:8]) + (f' (+{len(errors) - 8} more)' if len(errors) > 8 else ''),
              'warning')
    return redirect(url_for('audit.checklists'))


LEGACY_RESULT = {'Yes': 'Compliant', 'No': 'Non-compliant', 'N/A': 'Not Applicable'}
RESULT_TO_LEGACY = {'Compliant': 'Yes', 'Non-compliant': 'No', 'Observation': 'Yes', 'Not Applicable': 'N/A', '': None}


def item_result(item):
    return item.result or LEGACY_RESULT.get(item.response or '', '')


def checklist_items(s):
    return AuditChecklist.query.filter_by(schedule_id=s.id).order_by(AuditChecklist.sequence, AuditChecklist.id).all()


def locked(s):
    return display_status(s) in ('Report Issued', 'Closed')


TAB_CONTEXT['checklist'] = lambda s: dict(
    saved_count=AuditQuestion.query.filter(AuditQuestion.is_active.is_(True), db.or_(
        AuditQuestion.department_id == s.department_id, AuditQuestion.department_id.is_(None))).count(),
    can_keep=can_manage(),
    items=checklist_items(s), results=RESULTS, item_result=item_result,
    files=files_by_entity(s.id, 'checklist'),
    links={f.checklist_id: f for f in s.findings if f.checklist_id},
    editable=can_audit(s) and not locked(s),
    fill=can_audit(s) and not locked(s) and display_status(s) in ('Scheduled', 'In Progress'))


@audit.route('/a/<sid>/generate', methods=['POST'])
@login_required
def generate_checklist(sid):
    s = get_audit(sid)
    if not can_audit(s) or locked(s):
        return deny('You cannot change this checklist.')
    q = AuditQuestion.query.filter(AuditQuestion.is_active.is_(True),
                                   db.or_(AuditQuestion.department_id == s.department_id,
                                          AuditQuestion.department_id.is_(None)))
    have = {i.question_id for i in checklist_items(s)}
    seq = len(have)
    added = 0
    for qn in q.order_by(AuditQuestion.reference, AuditQuestion.id).all():
        if qn.id in have:
            continue
        db.session.add(AuditChecklist(
            schedule_id=s.id, category=area_name(s)[:100], question_id=qn.id,
            reference=qn.reference, item_ref=(qn.reference or '')[:30], official_text=qn.official_text,
            question=qn.question, sequence=seq + added))
        added += 1
    db.session.commit()
    if added:
        flash(f'✓ {added} question(s) added to the checklist.', 'success')
    else:
        flash(f'No new questions for {area_name(s)}. Type them below, or add them under Audit Checklists.',
              'warning')
    return back_to(sid, 'checklist')


@audit.route('/a/<sid>/question', methods=['POST'])
@login_required
def add_adhoc_question(sid):
    s = get_audit(sid)
    if not can_audit(s) or locked(s):
        return deny('You cannot change this checklist.')
    text_ = request.form.get('question', '').strip()
    if text_:
        ref = request.form.get('reference', '').strip()[:200]
        qid = None
        if request.form.get('keep') and can_manage():
            saved = AuditQuestion.query.filter_by(department_id=s.department_id, question=text_).first()
            if not saved:
                saved = AuditQuestion(department_id=s.department_id, standard='', reference=ref,
                                      official_text='', question=text_)
                db.session.add(saved)
                db.session.flush()
            qid = saved.id
        db.session.add(AuditChecklist(schedule_id=s.id, category=area_name(s)[:100], question_id=qid,
                                      question=text_, reference=ref, item_ref=ref[:30],
                                      sequence=len(checklist_items(s))))
        db.session.commit()
    return back_to(sid, 'checklist')


@audit.route('/a/<sid>/checklist', methods=['POST'])
@login_required
def save_checklist(sid):
    s = get_audit(sid)
    if not can_audit(s) or locked(s):
        return deny('You cannot change this checklist.')
    if display_status(s) not in ('Scheduled', 'In Progress'):
        flash('Schedule the audit before recording results.', 'error')
        return back_to(sid, 'checklist')
    answered = False
    for item in checklist_items(s):
        if f'result_{item.id}' not in request.form:
            continue
        result, _, level = request.form.get(f'result_{item.id}', '').partition('|')
        level = level or request.form.get(f'level_{item.id}', '')
        if result not in RESULTS:
            result = ''
        comment = request.form.get(f'comment_{item.id}', '').strip()
        evidence = request.form.get(f'evidence_{item.id}', '').strip()
        item.result = result or None
        item.response = RESULT_TO_LEGACY[result]
        item.comment, item.evidence = comment, evidence
        save_files(s, 'checklist', item.id, request.files.getlist(f'file_{item.id}'))
        sync_finding(s, item, result, level)
        answered = answered or bool(result)
    if answered and display_status(s) == 'Scheduled':
        s.status = 'In Progress'
        s.actual_date = date.today().isoformat()
    db.session.flush()
    db.session.expire(s, ['findings'])
    sent = send_findings(s)
    waiting = any(not is_obs(f) and not f.responsible_id for f in s.findings)
    db.session.commit()
    flash('✓ Checklist saved.' + (f' {sent} finding(s) sent to {user_name(responsible_for(s))}.' if sent else ''), 'success')
    if waiting:
        flash(f'⚠ Findings not sent: {area_name(s)} has no Manager user yet. '
              'Add one in User Management, then save the checklist again.', 'warning')
    return back_to(sid, 'checklist')


# ═══ STEP 5 · FINDINGS AND OBSERVATIONS (created from the checklist) ════════
def sync_finding(s, item, result, level=''):
    """Non-compliant creates a finding, Observation creates an observation."""
    f = AuditFinding.query.filter_by(checklist_id=item.id).first()
    wanted = {'Non-compliant': 'Finding', 'Observation': 'Observation'}.get(result)
    if not wanted:
        if f:
            if f.status in ('Open', 'Assigned') and not (f.root_cause or f.corrective_action):
                _remove_finding(f, True)
            else:
                flash(f'⚠ {f.finding_ref} already has work on it and was kept. Review it under Findings.', 'warning')
        return
    if not f:
        year = (s.plan.year if s.plan else date.today().year)
        f = AuditFinding(id=_new_id('FND'), finding_ref=next_number('FND', year), schedule_id=s.id,
                         checklist_id=item.id, record_type=wanted, status='Open',
                         severity='Observation' if wanted == 'Observation' else None)
        db.session.add(f)
    elif f.record_type != wanted and f.status == 'Open':
        f.record_type = wanted
        f.severity = 'Observation' if wanted == 'Observation' else None
    if f.status in ('Open', 'Assigned', 'Returned'):
        f.question_ref = item.reference or item.item_ref or ''
        f.question_text = item.question
        f.official_text = item.official_text
        f.auditor_comment = item.comment
        f.evidence = item.evidence
        f.standard_ref = (f.question_ref or '')[:100]
        f.category = area_name(s)[:50]
        f.finding_title = (item.question or '')[:200]
        f.description = item.comment or item.question
    if wanted == 'Finding' and level in ('Level 1', 'Level 2') and f.status in ('Open', 'Assigned', 'Returned'):
        if f.severity != level:
            f.severity = level
            if f.status != 'Open':
                f.cap_due_date = due_default(level)
    elif wanted == 'Finding' and not f.severity:
        f.severity = 'Level 2'
    db.session.flush()
    item.linked_finding_id = f.id
    for doc in AuditFile.query.filter_by(audit_id=s.id, entity='checklist', entity_id=str(item.id)).all():
        if not AuditFile.query.filter_by(audit_id=s.id, entity='finding', entity_id=f.id, filename=doc.filename,
                                         uploaded_at=doc.uploaded_at).first():
            db.session.add(AuditFile(audit_id=s.id, entity='finding', entity_id=f.id, filename=doc.filename,
                                     content_type=doc.content_type, data=doc.data,
                                     uploaded_by=doc.uploaded_by, uploaded_at=doc.uploaded_at))


# ── Finding helpers ──────────────────────────────────────────────────────────
def is_obs(f):
    return f.record_type == 'Observation' or f.severity == 'Observation'


def is_overdue(f, today=None):
    if f.status in ('Closed', 'Accepted', 'Submitted') or not f.cap_due_date or is_obs(f):
        return False
    return f.cap_due_date < (today or date.today()).isoformat()


def due_default(level):
    key = {'Level 1': 'due_days_level1', 'Level 2': 'due_days_level2'}.get(level, 'due_days_observation')
    return (date.today() + timedelta(days=setting_int(key))).isoformat()


def get_finding(fid):
    f = AuditFinding.query.get_or_404(fid)
    s = f.schedule
    if not s or not (view_all() or is_team(s) or f.responsible_id == my_id() or s.responsible_id == my_id()):
        abort(403)
    return f, s


def visible_findings():
    rows = AuditFinding.query.order_by(AuditFinding.finding_ref).all()
    rows = [f for f in rows if f.schedule]
    if view_all():
        return rows
    u = my_id()
    return [f for f in rows if f.responsible_id == u or is_team(f.schedule) or f.schedule.responsible_id == u]


def rights(f, s):
    """What the signed-in user may do with this finding right now."""
    uid = my_id()
    mine = f.responsible_id is not None and f.responsible_id == uid
    return dict(
        assign=is_lead(s) and not mine and f.status in ('Open', 'Assigned', 'Returned'),
        capa=mine and f.status in ('Assigned', 'Returned'),
        review=(is_team(s) or is_admin()) and not mine and f.status == 'Submitted',
        close=can_manage() and not mine and f.status != 'Closed' and (is_obs(f) or f.status == 'Accepted'),
        mine=mine)


@audit.app_template_global()
def audit_overdue(f):
    return is_overdue(f)


def history_context(s):
    rows = AuditHistory.query.filter(db.or_(AuditHistory.audit_id == s.id,
                                            db.and_(AuditHistory.plan_id == s.plan_id,
                                                    AuditHistory.plan_id.isnot(None),
                                                    AuditHistory.entity == 'Plan'))) \
        .order_by(AuditHistory.at.desc(), AuditHistory.id.desc()).limit(500).all()
    labels = {f.id: f.finding_ref for f in s.findings}
    labels[s.id] = s.number
    return dict(history=rows, labels=labels)


TAB_CONTEXT['history'] = history_context
TAB_CONTEXT['findings'] = lambda s: dict(rows=sorted(s.findings, key=lambda f: f.finding_ref or ''))
TAB_CONTEXT['actions'] = lambda s: dict(rows=sorted(s.findings, key=lambda f: f.finding_ref or ''))


@audit.route('/findings')
@login_required
def findings():
    send_waiting()
    db.session.commit()
    rows = visible_findings()
    level, status, area = (request.args.get(k, '') for k in ('level', 'status', 'area'))
    if level:
        rows = [f for f in rows if (f.severity or 'Not set') == level]
    if status == 'open':
        rows = [f for f in rows if f.status != 'Closed']
    elif status:
        rows = [f for f in rows if f.status == status]
    if area.isdigit():
        rows = [f for f in rows if f.schedule.department_id == int(area)]
    return render_template('auditm/findings.html', rows=rows, levels=LEVELS + ['Not set'], level=level,
                           status=status, area=area,
                           departments=Department.query.order_by(Department.name).all())


@audit.route('/actions')
@login_required
def actions():
    show = request.args.get('show', 'open')
    rows = [f for f in visible_findings() if f.responsible_id]
    if show == 'mine':
        rows = [f for f in rows if f.responsible_id == my_id() and f.status != 'Closed']
    elif show == 'overdue':
        rows = [f for f in rows if is_overdue(f)]
    elif show == 'review':
        rows = [f for f in rows if f.status in ('Submitted', 'Accepted')]
    elif show == 'open':
        rows = [f for f in rows if f.status != 'Closed']
    rows.sort(key=lambda f: f.cap_due_date or '9999')
    return render_template('auditm/actions.html', rows=rows, show=show)


@audit.route('/finding/<fid>')
@login_required
def finding(fid):
    f, s = get_finding(fid)
    return render_template('auditm/finding.html', f=f, a=s, can=rights(f, s), area=area_name(s),
                           levels=LEVELS, users=[u for u in active_users() if u.id not in team_ids(s)],
                           files=AuditFile.query.filter_by(audit_id=s.id, entity='finding', entity_id=f.id).all(),
                           overdue=is_overdue(f), is_obs=is_obs(f),
                           defaults={lv: due_default(lv) for lv in LEVELS})


@audit.route('/finding/<fid>/assign', methods=['POST'])
@login_required
def finding_assign(fid):
    f, s = get_finding(fid)
    if not rights(f, s)['assign']:
        return deny('Only the lead auditor can set the level, responsible manager and due date.')
    level = request.form.get('level', '')
    responsible = request.form.get('responsible_id', type=int)
    due = request.form.get('due_date', '')
    if level not in LEVELS:
        return deny('Choose a level.')
    if level != 'Observation' and not responsible:
        return deny('Choose the responsible manager.')
    if responsible in team_ids(s):
        return deny('An auditor of this audit cannot be the responsible manager of its finding.')
    try:
        datetime.strptime(due, '%Y-%m-%d')
    except ValueError:
        due = due_default(level)
    notify_needed = (f.responsible_id, f.cap_due_date, f.severity) != (responsible, due, level)
    f.severity = level
    f.record_type = 'Observation' if level == 'Observation' else 'Finding'
    f.responsible_id = responsible
    f.assigned_to = user_name(responsible) if responsible else None
    f.assigned_dept = area_name(s)[:100]
    f.assigned_date = date.today().isoformat()
    f.cap_responsible = f.assigned_to
    f.cap_due_date = due
    if f.status in ('Open', 'Assigned'):
        f.status = 'Assigned' if responsible else 'Open'
    if responsible and notify_needed:
        notify([responsible], f'assign:{f.id}:{responsible}:{due}:{level}',
               'New finding assigned to you' if level != 'Observation' else 'New observation assigned to you',
               f'{f.finding_ref} ({level}) from audit {s.number} is due on {due}.', f'/audit/finding/{f.id}')
    db.session.commit()
    flash('✓ Finding updated.', 'success')
    return redirect(url_for('audit.finding', fid=f.id))


@audit.route('/finding/<fid>/capa', methods=['POST'])
@login_required
def finding_capa(fid):
    f, s = get_finding(fid)
    if not rights(f, s)['capa']:
        return deny('Only the responsible manager can submit the corrective action.')
    root = request.form.get('root_cause', '').strip()
    corrective = request.form.get('corrective_action', '').strip()
    preventive = request.form.get('preventive_action', '').strip()
    notes = request.form.get('evidence_notes', '').strip()
    save_files(s, 'finding', f.id, request.files.getlist('files'))
    f.root_cause, f.corrective_action, f.preventive_action = root, corrective, preventive
    f.investigation_notes = notes
    if not (root and corrective and preventive):
        db.session.commit()
        flash('Saved as draft. Root cause, corrective action and preventive action are all needed to submit.', 'warning')
        return redirect(url_for('audit.finding', fid=f.id))
    f.status = 'Submitted'
    f.cap_status = 'In Progress'
    f.cap_submitted_at = datetime.utcnow()
    notify(team_ids(s), f'capa:{f.id}:{datetime.utcnow().isoformat()}', 'Corrective action to review',
           f'{f.finding_ref}: {user_name(f.responsible_id)} submitted the corrective action.',
           f'/audit/finding/{f.id}')
    db.session.commit()
    flash('✓ Sent to the auditor for review.', 'success')
    return redirect(url_for('audit.finding', fid=f.id))


@audit.route('/finding/<fid>/review', methods=['POST'])
@login_required
def finding_review(fid):
    f, s = get_finding(fid)
    if not rights(f, s)['review']:
        return deny('Only an auditor of this audit can review the corrective action.')
    decision = request.form.get('decision')
    reason = request.form.get('reason', '').strip()
    stamp = datetime.utcnow().isoformat()
    if decision == 'accept':
        f.status, f.revision_reason = 'Accepted', None
        notify(role_ids(ROLE_QM), f'accepted:{f.id}:{stamp}', 'Finding ready to close',
               f'{f.finding_ref}: the corrective action was accepted.', f'/audit/finding/{f.id}')
        notify([f.responsible_id], f'accepted-rm:{f.id}:{stamp}', 'Corrective action accepted',
               f'{f.finding_ref}: your corrective action was accepted.', f'/audit/finding/{f.id}')
    elif decision == 'reject':
        if not reason:
            return deny('Give the reason for rejecting.')
        f.status, f.revision_reason = 'Returned', reason
        notify([f.responsible_id], f'returned:{f.id}:{stamp}', 'Corrective action returned',
               f'{f.finding_ref} was returned: {reason}', f'/audit/finding/{f.id}')
    else:
        return deny('Choose accept or reject.')
    f.reviewed_by, f.review_date = _actor(), date.today().isoformat()
    db.session.commit()
    flash('✓ Review saved.', 'success')
    return redirect(url_for('audit.finding', fid=f.id))


@audit.route('/finding/<fid>/close', methods=['POST'])
@login_required
def finding_close(fid):
    f, s = get_finding(fid)
    if not rights(f, s)['close']:
        return deny('Only an Admin can close, after the auditor accepts. '
                    'Nobody can close their own finding.')
    f.status, f.cap_status = 'Closed', 'Completed'
    f.closure_date = date.today().isoformat()
    f.closure_verified_by = _actor()
    f.closure_notes = request.form.get('closure_notes', '').strip()
    notify([f.responsible_id], f'closed:{f.id}', 'Finding closed', f'{f.finding_ref} has been closed.',
           f'/audit/finding/{f.id}')
    db.session.commit()
    flash(f'✓ {f.finding_ref} closed.', 'success')
    return redirect(url_for('audit.finding', fid=f.id))


# ═══ STEP 7 · REPORT AND CLOSURE ════════════════════════════════════════════
def report_blockers(s):
    out = []
    if display_status(s) != 'In Progress':
        out.append('The audit must be In Progress.')
    items = checklist_items(s)
    if not items:
        out.append('The checklist is empty.')
    unanswered = sum(1 for i in items if not item_result(i))
    if unanswered:
        out.append(f'{unanswered} checklist question(s) not answered.')
    if any(not is_obs(f) and not f.responsible_id for f in s.findings) and not responsible_for(s):
        out.append(f'No responsible manager for {area_name(s)}. Ask the Admin to add a user with the '
                   f'"Manager" account type and department {area_name(s)}.')
    return out


def close_blockers(s):
    out = []
    if display_status(s) != 'Report Issued':
        out.append('Issue the report first.')
    open_ = [f.finding_ref for f in s.findings if not is_obs(f) and f.status != 'Closed']
    if open_:
        out.append('Findings still open: ' + ', '.join(open_))
    return out


def summary(s):
    items = checklist_items(s)
    counts = {r: sum(1 for i in items if item_result(i) == r) for r in RESULTS}
    counts['Not answered'] = sum(1 for i in items if not item_result(i))
    return items, counts


TAB_CONTEXT['report'] = lambda s: dict(
    counts=summary(s)[1], total=len(checklist_items(s)), rblock=report_blockers(s), cblock=close_blockers(s),
    rows=sorted(s.findings, key=lambda f: f.finding_ref or ''),
    may_issue=(is_lead(s) or can_manage()), may_close=can_manage())


@audit.route('/a/<sid>/issue', methods=['POST'])
@login_required
def issue_report(sid):
    s = get_audit(sid)
    if not (is_lead(s) or can_manage()):
        return deny('Only the lead auditor or an Admin can issue the report.')
    blockers = report_blockers(s)
    if blockers:
        flash('Cannot issue the report: ' + ' '.join(blockers[:5]), 'error')
        return back_to(sid, 'report')
    s.status = 'Report Issued'
    s.summary = request.form.get('summary', '').strip()
    s.report_issued_by, s.report_issued_date = _actor(), date.today().isoformat()
    sent = send_findings(s)
    notify([s.responsible_id] + role_ids(ROLE_QM, ROLE_AM), f'report:{s.id}', 'Audit report issued',
           f'The report for audit {s.number} ({area_name(s)}) has been issued.', f'/audit/a/{s.id}?tab=report')
    db.session.commit()
    flash(f'✓ Report issued. {sent} finding(s) sent to the responsible manager.', 'success')
    return back_to(sid, 'report')


@audit.route('/a/<sid>/close', methods=['POST'])
@login_required
def close_audit(sid):
    s = get_audit(sid)
    if not can_manage():
        return deny('Only an Admin can close the audit.')
    blockers = close_blockers(s)
    if blockers:
        flash('Cannot close the audit: ' + ' '.join(blockers), 'error')
        return back_to(sid, 'report')
    s.status = 'Closed'
    s.closure_date, s.closed_by = date.today().isoformat(), _actor()
    if s.plan:
        s.plan.status = 'Completed'
    db.session.commit()
    flash(f'✓ Audit {s.number} closed.', 'success')
    return back_to(sid, 'report')


def build_pdf(s):
    from xml.sax.saxutils import escape
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    st = getSampleStyleSheet()
    small = st['BodyText'].clone('small', fontSize=8.5, leading=11)
    navy = colors.HexColor('#0f1c3f')
    P = lambda t: Paragraph(escape(str(t if t not in (None, '') else '-')).replace('\n', '<br/>'), small)
    B = lambda t: Paragraph('<b>' + escape(str(t)) + '</b>', small)

    def table(rows, widths, head=True):
        t = Table(rows, colWidths=[w * mm for w in widths], repeatRows=1 if head else 0)
        style = [('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#cbd5e1')), ('VALIGN', (0, 0), (-1, -1), 'TOP')]
        if head:
            style.append(('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#e8ecf5')))
        t.setStyle(TableStyle(style))
        return t

    items, counts = summary(s)
    records = sorted(s.findings, key=lambda f: f.finding_ref or '')
    month = f'{MONTHS[s.plan.month - 1]} {s.plan.year}' if s.plan and s.plan.month else '-'
    story = [Paragraph(f'Audit Report {escape(s.number or s.id)}', st['Title'])]
    if not s.report_issued_date:
        story.append(Paragraph('<font color="#b91c1c"><b>DRAFT - not yet issued</b></font>', st['BodyText']))
    story += [table([[B(k), P(v)] for k, v in [
        ('Area', area_name(s)), ('Audit type', s.audit_type),
        ('Planned month', month), ('Date and time', f'{s.scheduled_date or "-"} {s.audit_time or ""}'),
        ('Location', s.location), ('Admin / lead auditor', s.lead_auditor), ('Auditors', s.audit_team),
        ('Responsible manager', user_name(s.responsible_id)), ('Status', display_status(s)),
        ('Report issued', f'{s.report_issued_date or "-"} {s.report_issued_by or ""}'),
        ('Scope', s.scope), ('Summary', s.summary)]], [45, 135], head=False),
        Paragraph('Checklist summary', st['Heading2']),
        table([[B(k) for k in counts] + [B('Total')], [P(v) for v in counts.values()] + [P(len(items))]],
              [30] * (len(counts) + 1))]
    if items:
        story += [Spacer(1, 4 * mm), table([[B('Reference'), B('Question'), B('Result'), B('Comment')]] + [
            [P(i.reference or i.item_ref), P(i.question), P(item_result(i)), P(i.comment)] for i in items],
            [28, 76, 26, 50])]
    for title, group in (('Findings', [f for f in records if not is_obs(f)]),
                         ('Observations', [f for f in records if is_obs(f)])):
        story.append(Paragraph(title, st['Heading2']))
        if not group:
            story.append(P('None.'))
        for f in group:
            story += [table([[B(f.finding_ref), P(f'{f.severity or "Level not set"} - {f.status}')]] +
                            [[B(k), P(v)] for k, v in [
                                ('Reference', f.question_ref or f.standard_ref), ('Official text', f.official_text),
                                ('Question', f.question_text or f.finding_title), ('Comment', f.auditor_comment or f.description),
                                ('Evidence', f.evidence), ('Responsible', user_name(f.responsible_id)),
                                ('Due date', f.cap_due_date), ('Root cause', f.root_cause),
                                ('Corrective action', f.corrective_action), ('Preventive action', f.preventive_action),
                                ('Closed', f'{f.closure_date} by {f.closure_verified_by}' if f.closure_date else '')]],
                            [40, 140]), Spacer(1, 4 * mm)]
    am = User.query.filter_by(role=ROLE_AM, is_active=True).first()
    qm = User.query.filter_by(role=ROLE_QM, is_active=True).first()
    story += [Paragraph('Signatures', st['Heading2']),
              table([[B('Role'), B('Name'), B('Signature'), B('Date')]] + [
                  [P(r), P(n), P(' '), P(' ')] for r, n in [
                      ('Lead Auditor', s.lead_auditor), ('Responsible Manager', user_name(s.responsible_id)),
                      ('Quality Manager', (qm.full_name if qm else '')),
                      ('Accountable Manager', (am.full_name if am else ''))]], [45, 55, 55, 25])]

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm,
                            topMargin=14 * mm, bottomMargin=16 * mm, title=f'Audit Report {s.number}')

    def footer(c, d):
        c.setFont('Helvetica', 7.5)
        c.setFillColor(navy)
        c.drawString(15 * mm, 9 * mm, f'AviaS - {s.number}')
        c.drawRightString(195 * mm, 9 * mm, f'Page {d.page}')

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    buf.seek(0)
    return buf


@audit.route('/a/<sid>/report.pdf')
@login_required
def report_pdf(sid):
    s = get_audit(sid)
    return send_file(build_pdf(s), mimetype='application/pdf', download_name=f'{s.number or s.id}.pdf')


@audit.route('/reports')
@login_required
def reports():
    rows = sorted((s for s in visible_audits() if display_status(s) in ('Report Issued', 'Closed')),
                  key=lambda s: s.number or '', reverse=True)
    return render_template('auditm/reports.html', rows=rows, is_obs=is_obs)


# ═══ DASHBOARD ══════════════════════════════════════════════════════════════
@audit.route('/')
@audit.route('/dashboard')
@login_required
def dashboard():
    today = date.today()
    year = request.args.get('year', today.year, type=int)
    audits = visible_audits()
    this_month = []
    for s in audits:
        d = audit_date(s) or month_start(s)
        if d and d.year == today.year and d.month == today.month:
            this_month.append(s)
    of_year = [s for s in audits if (s.plan.year if s.plan else (audit_date(s) or today).year) == year]
    done = [s for s in of_year if display_status(s) == 'Closed']
    records = visible_findings()
    open_findings = [f for f in records if not is_obs(f) and f.status != 'Closed']
    overdue = [f for f in records if is_overdue(f)]
    by_dept = {}
    for f in records:
        row = by_dept.setdefault(area_name(f.schedule), {lv: 0 for lv in LEVELS + ['Not set']})
        row[f.severity if f.severity in LEVELS else 'Not set'] += 1
    return render_template('auditm/dashboard.html', year=year, this_month=this_month, planned=len(of_year),
                           completed=len(done), open_findings=open_findings, overdue=overdue,
                           by_dept=sorted(by_dept.items()), levels=LEVELS + ['Not set'],
                           can_manage=can_manage(), month_name=MONTHS[today.month - 1])


# ═══ OLD AUDIT SCREENS → NEW MODULE ═════════════════════════════════════════
# The previous screens wrote to the same tables without these rules, so their
# addresses now lead to the new pages and their save actions are blocked.
_LEGACY = [
    (r'^/audit-dashboard$', '/audit/dashboard'),
    (r'^/audit-plans(/.*)?$', '/audit/plan'),
    (r'^/audit-schedule-calendar$', '/audit/schedule'),
    (r'^/audit-schedule$', '/audit/schedule'),
    (r'^/audit-schedule/new$', '/audit/plan'),
    (r'^/(?:pdf/audit|audit-schedule)/([^/]+)(/.*)?$', r'/audit/a/\1'),
    (r'^/(?:audit-findings|pdf/audit-finding)/([^/]+)(/.*)?$', r'/audit/finding/\1'),
    (r'^/(audit-findings-report|audit-findings)$', '/audit/findings'),
    (r'^/(audit-actions(/.*)?|user/audit-findings)$', '/audit/actions'),
    (r'^/(audit-checklists(/.*)?|audit-criteria)$', '/audit/checklists'),
]


@audit.before_app_request
def legacy_redirect():
    for pattern, target in _LEGACY:
        m = re.match(pattern, request.path)
        if m:
            if request.method != 'GET':
                flash('That action has moved to the new Audit module.', 'warning')
                return redirect(url_for('audit.dashboard'))
            return redirect(m.expand(target))
    return None


# ═══ DELETE (Admin and Quality Manager; closed records: Admin only) ═════════
def can_delete(record):
    if not can_manage():
        return False
    if isinstance(record, AuditSchedule):
        return is_admin() or display_status(record) != 'Closed'
    if isinstance(record, AuditFinding):
        return is_admin() or record.status != 'Closed'
    return True


@audit.app_template_global()
def audit_managers(current=None):
    """SAG Members (and the currently chosen person), for Responsible Manager lists."""
    rows = User.query.filter(User.is_active.is_(True),
                             db.or_(User.role == ROLE_RM, User.id == (current or 0))).all()
    return sorted(rows, key=lambda u: ((u.department.name if u.department else ''), u.full_name or u.username))


@audit.app_template_global()
def audit_can_delete(record):
    return can_delete(record)


def _unlink(table_name, record_id, skip):
    """Clear references other modules hold to a record that is being deleted."""
    for table in db.metadata.tables.values():
        if table.name in skip:
            continue
        for col in table.columns:
            if any(fk.target_fullname == f'{table_name}.id' for fk in col.foreign_keys):
                db.session.execute(table.update().where(col == record_id).values({col.name: None}))


def _remove_finding(f, audit_locked):
    for item in AuditChecklist.query.filter_by(linked_finding_id=f.id).all():
        item.linked_finding_id = None
        if not audit_locked:          # otherwise the next save would create it again
            item.result, item.response = None, None
    db.session.flush()
    _unlink('audit_findings', f.id, skip={'audit_checklists', 'audit_actions'})
    for doc in AuditFile.query.filter_by(entity='finding', entity_id=f.id).all():
        db.session.delete(doc)
    AuditNotification.query.filter_by(link=f'/audit/finding/{f.id}').delete()
    linked = Action.query.filter_by(linked_ref_id=f.id).all()
    for act in linked:
        ActionHistory.query.filter_by(action_id=act.id).delete()
        db.session.delete(act)
    db.session.delete(f)              # audit_actions go with it (cascade)
    db.session.flush()


def _after_delete(gone_id, fallback):
    ref = request.referrer or ''
    return redirect(ref if ref and gone_id not in ref else url_for(fallback))


@audit.route('/finding/<fid>/delete', methods=['POST'])
@login_required
def finding_delete(fid):
    f = AuditFinding.query.get_or_404(fid)
    if not can_delete(f):
        return deny('You cannot delete this finding.')
    ref, was_locked = f.finding_ref, bool(f.schedule and locked(f.schedule))
    _remove_finding(f, was_locked)
    db.session.commit()
    flash(f'✓ {ref} deleted.', 'success')
    return _after_delete(fid, 'audit.findings')


@audit.route('/a/<sid>/delete', methods=['POST'])
@login_required
def audit_delete(sid):
    s = AuditSchedule.query.get_or_404(sid)
    if not can_delete(s):
        return deny('You cannot delete this audit.')
    number, plan_entry = s.number or s.id, s.plan
    for f in list(s.findings):
        _remove_finding(f, True)
    for doc in AuditFile.query.filter_by(audit_id=sid).all():
        db.session.delete(doc)
    AuditNotification.query.filter(AuditNotification.link.like(f'/audit/a/{sid}%')).delete(synchronize_session=False)
    _unlink('audit_schedules', sid, skip={'audit_checklists', 'audit_findings'})
    db.session.expire(s, ['findings'])
    db.session.delete(s)              # checklist items go with it (cascade)
    db.session.flush()
    # remove the plan entry too, so approving the plan does not create it again
    if plan_entry and not AuditSchedule.query.filter_by(plan_id=plan_entry.id).first():
        db.session.expire(plan_entry, ['schedules'])
        db.session.delete(plan_entry)
    db.session.commit()
    flash(f'✓ Audit {number} deleted.', 'success')
    return _after_delete(sid, 'audit.schedule')
