"""Unified assignments: one "My Tasks" list and workspace across every module.

The module records stay the source of truth. A task follows its source record
(see SOURCES): whoever is named on the record gets the task, however the record
was saved (web page, governance, mobile API). Tasks with no record of their own
("manual") are created from a record's Assignments page.
"""
import io
import os
from datetime import date, datetime, timedelta

from flask import (Blueprint, abort, current_app, flash, g, has_request_context, redirect,
                   render_template, request, send_file, session, url_for)
from sqlalchemy import event

import rbac
from sqlalchemy import inspect as sa_inspect
from models import (db, Action, AuditFile, AuditFinding, AuditNotification, ComplianceObligation,
                    Department, DocPeriodicReview, Hazard, Investigation, MOC, MOCMilestone,
                    MOCUpdate, RiskAssessment, SafetyRecommendation, TaskAssignment, TaskEvent,
                    Training, User)

tasks = Blueprint('tasks', __name__, url_prefix='/tasks')

ASSIGNED, PROGRESS, PENDING, RETURNED, DONE, CANCELLED = (
    'Assigned', 'In Progress', 'Pending Review', 'Returned', 'Completed', 'Cancelled')
QUALITY_TYPES = ('finding', 'compliance', 'manual')   # what Quality staff oversee
ALLOWED_EXT = {'pdf', 'doc', 'docx', 'xls', 'xlsx', 'csv', 'ppt', 'pptx', 'txt',
               'png', 'jpg', 'jpeg', 'gif', 'bmp', 'zip'}
DUE_SOON_DAYS = 3

_send_email = None
_reminded_on = None


def today():
    return date.today().isoformat()


def _iso(value):
    if isinstance(value, (date, datetime)):
        return value.strftime('%Y-%m-%d')
    return (value or '').strip()[:10] if isinstance(value, str) else ''


def find_user(*names):
    """The one active account matching a typed name; None if nobody or ambiguous."""
    for name in names:
        key = (name or '').strip().lower()
        if not key:
            continue
        hit = User.query.filter(db.func.lower(User.username) == key, User.is_active.is_(True)).all()
        if not hit:
            hit = User.query.filter(db.func.lower(User.full_name) == key, User.is_active.is_(True)).all()
        if len(hit) == 1:
            return hit[0]
    return None


def person(u):
    return (u.full_name or u.username) if u else ''


def actor():
    if has_request_context():
        return session.get('admin_name') or session.get('admin_user') or 'System'
    return 'System'


def me():
    if 'task_me' not in g:
        g.task_me = User.query.filter_by(username=session.get('admin_user')).first()
    return g.task_me


def role():
    return session.get('admin_role', '')


@event.listens_for(TaskAssignment, 'before_insert')
@event.listens_for(TaskAssignment, 'before_update')
def _stamp_assignee_department(mapper, connection, t):
    if t.assignee_department_id is None or sa_inspect(t).attrs.assigned_to.history.has_changes():
        t.assignee_department_id = connection.execute(
            db.select(User.department_id).where(User.id == t.assigned_to)).scalar()


# ── Source adapters ──────────────────────────────────────────────────────────
# read(obj)   -> what the task should say
# context(obj)-> the only source information the assignee is shown
# apply(...)  -> writes a submission / review decision back to the record

class Source:
    label = ''
    model = None
    review = True
    text_label = 'Work done / comments'
    root_cause = False
    person_column = True          # the assignee is typed on the record
    template = 'tasks/detail.html'

    def read(self, o):
        raise NotImplementedError

    def context(self, o):
        return []

    def apply(self, o, t, step, text, extra):
        pass

    def reassign(self, o, u):
        pass

    def extra(self, o, t):
        return {}

    def prepare(self, o, t, step):
        return []

    def can_take(self, o, user):
        return True


class ActionSource(Source):
    label, model, text_label, root_cause = 'Corrective Action', Action, 'Corrective / preventive action taken', True
    STATES = {'In Progress': PROGRESS, 'Mitigation Implemented': PENDING, 'Under Safety Review': PENDING,
              'Returned': RETURNED, 'Effectiveness Verification': DONE, 'Closed': DONE}

    def read(self, o):
        state = self.STATES.get(o.status)
        if o.status in ('Open', 'Assigned'):
            state = ASSIGNED
        parent = ('hazard', o.hazard_id) if o.hazard_id else ('', '')
        if o.source == 'Investigation' and o.linked_ref_id:
            parent = ('investigation', o.linked_ref_id)
        elif o.linked_ra_id:
            parent = ('risk-assessment', o.linked_ra_id)
        names = (o.sag_member, o.owner)
        if o.source == 'Risk Assessment':
            import ra_assignment
            if ra_assignment.covered(o):          # part of the assessment manager's one task
                names = ()
        return dict(names=names, title=f'{o.id}: {(o.description or "")[:120]}',
                    description=o.description, due=o.due_date, priority=o.priority,
                    dept=o.department_id, state=state, module=o.source or 'Action',
                    record=('action', o.id), parent=parent,
                    evidence_required=bool(o.closure_evidence_required),
                    requirements='Describe the action taken and attach proof of completion. '
                                 'Safety reviews it before the action can be closed.')

    def context(self, o):
        rows = [('Action', o.id), ('Source', o.source), ('Action required', o.description)]
        if o.source == 'Risk Assessment':
            import risk_register
            detail = risk_register.context_for(o)
            if detail:
                return rows + detail
        h = Hazard.query.get(o.hazard_id) if o.hazard_id else None
        if h:
            rows += [('Related hazard', f'{h.id} — {h.generic_hazard or ""}'),
                     ('Hazard details', h.specific_components), ('Consequences', h.consequences)]
        return rows

    def apply(self, o, t, step, text, extra):
        if step in ('save', 'submit'):
            o.corrective_description = text
            o.root_cause = extra.get('root_cause', o.root_cause)
            if step == 'submit':
                o.status, o.mitigation_status = 'Mitigation Implemented', 'Completed'
                o.implementation_date = extra.get('done_date') or today()
                o.evidence = f'{text}\n[{t.ref}: {extra["files"]} evidence file(s) attached]'
            elif o.status in ('Open', 'Assigned', 'Overdue'):
                o.status = 'In Progress'
        else:
            o.safety_reviewer, o.safety_review_date, o.safety_review_notes = actor(), today(), text
            # closing keeps its existing effectiveness gate on the action page
            o.status = 'Returned' if step == 'return' else 'Effectiveness Verification'

    def reassign(self, o, u):
        o.owner = o.sag_member = person(u)
        o.department_id = u.department_id or o.department_id


class FindingSource(Source):
    label, model, person_column = 'Audit Finding', AuditFinding, False

    def read(self, o):
        state = {'Closed': DONE, 'Accepted': DONE, 'Submitted': PENDING, 'Returned': RETURNED,
                 'In Progress': PROGRESS}.get(o.status, ASSIGNED)
        return dict(uid=o.responsible_id, title=f'{o.finding_ref or o.id}: {(o.description or "")[:120]}',
                    description=o.description, due=o.cap_due_date, priority=o.priority,
                    dept=o.responsible_dept_id, state=state, module='Audit',
                    record=('finding', o.id), parent=('audit', o.schedule_id or ''),
                    evidence_required=True,
                    requirements='5 Whys, root cause, corrective action plan and evidence.')


class MilestoneSource(Source):
    label, model, review, text_label = 'MOC Milestone', MOCMilestone, False, 'What was done'

    def read(self, o):
        state = DONE if o.status == 'Complete' else (PROGRESS if o.status == 'In Progress' else None)
        m = MOC.query.get(o.moc_id)
        return dict(names=(o.responsible_person,), title=f'MOC milestone: {(o.description or "")[:120]}',
                    description=o.description, due=o.target_date, priority='',
                    dept=m.department_id if m else None, state=state, module='Management of Change',
                    record=('milestone', str(o.id)), parent=('moc', o.moc_id),
                    requirements='Complete the milestone and note what was done.')

    def context(self, o):
        m = MOC.query.get(o.moc_id)
        return [('Change', f'{m.moc_number or m.id} — {m.title or ""}' if m else o.moc_id),
                ('Proposed change', m.proposed_change or m.description if m else ''),
                ('Milestone', o.description), ('Target date', o.target_date), ('Notes', o.notes)]

    def apply(self, o, t, step, text, extra):
        if step in ('save', 'submit'):
            o.notes = text
            if step == 'submit' and not t.review_required:
                o.status, o.completed_date = 'Complete', today()
            else:
                o.status = 'In Progress'
        elif step == 'accept':
            o.status, o.completed_date = 'Complete', today()
        else:
            o.status, o.completed_date = 'In Progress', None

    def reassign(self, o, u):
        o.responsible_person = person(u)


class InvestigationSource(Source):
    label, model, text_label = 'Investigation', Investigation, 'Findings and comments'

    def read(self, o):
        return dict(names=(o.investigator,), title=f'Lead investigation {o.id}: {(o.title or "")[:100]}',
                    description=o.description, due=o.target_close_date or o.final_report_due,
                    priority='', dept=o.department_id,
                    state=DONE if o.status == 'Closed' else CANCELLED if o.status == 'Cancelled' else None,
                    module='Investigation', record=('investigation', o.id), parent=('', ''),
                    requirements='Submit your findings. The investigation is closed separately.')

    def context(self, o):
        return [('Investigation', f'{o.id} — {o.title or ""}'), ('Date of occurrence', o.date_of_occurrence),
                ('Location', o.location), ('Aircraft', ' '.join(filter(None, [o.aircraft_type, o.aircraft_reg]))),
                ('What happened', o.description)]

    def apply(self, o, t, step, text, extra):
        if step == 'accept':
            note = f'[{t.ref} — {t.submitted_by}, {today()}]\n{t.work_text or ""}'
            o.final_findings = f'{o.final_findings}\n\n{note}' if o.final_findings else note

    def reassign(self, o, u):
        o.investigator = person(u)


class RecommendationSource(Source):
    label, model, text_label = 'Safety Recommendation', SafetyRecommendation, 'Your response'

    def read(self, o):
        state = DONE if o.status == 'Closed' else (PENDING if o.status == 'Response Received' else None)
        return dict(names=(o.addressee_name,), title=f'{o.sr_number}: {(o.title or "")[:120]}',
                    description=o.description, due=o.response_due_date, priority=o.priority,
                    dept=o.department_id, state=state, module='Safety Recommendation',
                    record=('recommendation', str(o.id)), parent=('', ''),
                    requirements='Respond to the recommendation, with supporting evidence if any.')

    def context(self, o):
        return [('Recommendation', f'{o.sr_number} — {o.title}'), ('Details', o.description),
                ('Safety issue', o.safety_issue), ('Response due', o.response_due_date)]

    def apply(self, o, t, step, text, extra):
        if step == 'submit':
            o.response_text, o.response_by, o.response_date = text, actor(), today()
            o.status = 'Response Received'
        elif step == 'return':
            o.status = 'Open'

    def reassign(self, o, u):
        o.addressee_name, o.addressee_email = person(u), u.email or ''


class ComplianceSource(Source):
    label, model, text_label = 'Compliance Obligation', ComplianceObligation, 'How compliance is met'

    def read(self, o):
        return dict(names=(o.responsible_person,), title=f'{o.ref_number or o.id}: {(o.requirement_title or "")[:110]}',
                    description=o.requirement_text or o.requirement_title,
                    due=o.next_review_due or o.next_review_date, priority=o.priority,
                    dept=o.department_id, state=None, module='Compliance',
                    record=('compliance', str(o.id)), parent=('', ''), reopen_on_new_due=True,
                    requirements='Explain how the requirement is met and attach evidence.')

    def context(self, o):
        return [('Obligation', f'{o.ref_number or ""} {o.requirement_title or ""}'),
                ('Regulation', ' '.join(filter(None, [o.regulation_body, o.standard_ref]))),
                ('Requirement', o.requirement_text), ('Applicability', o.applicability),
                ('Current status', o.compliance_status)]

    def apply(self, o, t, step, text, extra):
        if step == 'accept':
            o.evidence_description = t.work_text
            o.evidence_ref = t.ref
            o.last_reviewed = o.last_reviewed_date = today()
            o.last_reviewed_by = actor()

    def reassign(self, o, u):
        o.responsible_person = person(u)


class DocReviewSource(Source):
    label, model, text_label = 'Document Review', DocPeriodicReview, 'Review result and comments'

    def read(self, o):
        d = o.doc
        return dict(names=(o.review_owner,),
                    title=f'Periodic review: {(getattr(d, "title", "") or o.doc_id)[:110]}',
                    description='Periodic review of a controlled document.', due=o.review_due_date,
                    priority='', dept=getattr(d, 'department_id', None),
                    state=DONE if o.status == 'Completed' else None, module='Document Control',
                    record=('doc_review', str(o.id)), parent=('', ''),
                    requirements='State whether the document needs a change, and why.')

    def context(self, o):
        d = o.doc
        return [('Document', getattr(d, 'title', '') or o.doc_id), ('Number', getattr(d, 'doc_number', '')),
                ('Review due', _iso(o.review_due_date))]

    def apply(self, o, t, step, text, extra):
        if step == 'accept':
            o.comments = t.work_text

    def reassign(self, o, u):
        o.review_owner = person(u)


class TrainingSource(Source):
    label, model, text_label = 'Training', Training, 'Completion details'

    def read(self, o):
        done = bool(o.completion_date) or o.status == 'Completed'
        return dict(names=(o.employee_name,), title=f'Training: {(o.training_program or o.training_type or "")[:120]}',
                    description=o.training_program, due=o.scheduled_date or o.training_date,
                    priority='', dept=o.department_id, state=DONE if done else None, module='Training',
                    record=('training', str(o.id)), parent=('', ''), evidence_required=True,
                    requirements='Attach your certificate or attendance record.')

    def context(self, o):
        return [('Programme', o.training_program), ('Type', o.training_type), ('Course code', o.course_code),
                ('Instructor', o.instructor), ('Location', o.location), ('Scheduled', o.scheduled_date)]

    def apply(self, o, t, step, text, extra):
        if step == 'accept':
            o.completion_date, o.status = today(), 'Completed'

    def reassign(self, o, u):
        o.employee_name = person(u)


SOURCES = {'action': ActionSource(), 'finding': FindingSource(), 'milestone': MilestoneSource(),
           'investigation': InvestigationSource(), 'recommendation': RecommendationSource(),
           'compliance': ComplianceSource(), 'doc_review': DocReviewSource(), 'training': TrainingSource()}
_MODEL_KEYS = {s.model: k for k, s in SOURCES.items()}

# record pages that accept direct ("manual") assignments
RECORDS = {
    'hazard': (Hazard, 'Hazard & Risk', lambda o: f'{o.id} — {o.generic_hazard or ""}',
               lambda o: [('Hazard', o.generic_hazard), ('Details', o.specific_components),
                          ('Consequences', o.consequences)]),
    'investigation': (Investigation, 'Investigation', lambda o: f'{o.id} — {o.title or ""}',
                      lambda o: [('Date of occurrence', o.date_of_occurrence), ('Location', o.location),
                                 ('What happened', o.description)]),
    'moc': (MOC, 'Management of Change', lambda o: f'{o.moc_number or o.id} — {o.title or ""}',
            lambda o: [('Proposed change', o.proposed_change or o.description),
                       ('Reason', o.reason_for_change)]),
    'risk-assessment': (RiskAssessment, 'Risk Assessment', lambda o: f'{o.id} — {o.title or ""}',
                        lambda o: [('Description', o.general_description), ('Reasons', o.reasons)]),
    # A Manager who owns a finding can give part of the work to someone in their team.
    'finding': (AuditFinding, 'Audit Finding', lambda o: f'{o.finding_ref or o.id}',
                lambda o: [('Finding', o.description), ('Requirement', o.requirement)]),
}


def record_department(obj):
    return getattr(obj, 'department_id', None) or getattr(obj, 'responsible_dept_id', None)


def record_obj(kind, rid):
    spec = RECORDS.get(kind)
    return spec[0].query.get(rid) if spec else None


def source_obj(t):
    src = SOURCES.get(t.source_type)
    if not src:
        return None
    key = t.source_id
    if src.model not in (Action, AuditFinding, Investigation):
        key = int(key)
    return src.model.query.get(key)


# ── History and notifications ────────────────────────────────────────────────

def log(t, what, detail=''):
    db.session.add(TaskEvent(task_id=t.id, by=actor(), event=what[:60], detail=(detail or '')[:2000]))


def notify(uid, t, key, title):
    """One in-app notice (and email when configured) per user and event."""
    u = User.query.get(uid) if uid else None
    if not u or not u.is_active:
        return
    dedupe = f'task:{t.id}:{key}'
    if AuditNotification.query.filter_by(user_id=u.id, dedupe_key=dedupe).first():
        return
    body = f'{t.ref} · {t.module} · {t.title}' + (f' · due {t.due_date}' if t.due_date else '')
    link = f'/tasks/{t.id}'
    status = 'No email address on file'
    if u.email and _send_email:
        base = request.host_url.rstrip('/') if has_request_context() else ''
        try:
            sent, err = _send_email([u.email], f'AviaS: {title}',
                                    f'<p>Hello {u.full_name or u.username},</p><p>{body}</p>'
                                    f'<p><a href="{base}{link}">Open the task</a></p>')
            status = 'Sent' if sent else str(err)[:200]
        except Exception as e:
            status = str(e)[:200]
    db.session.add(AuditNotification(user_id=u.id, dedupe_key=dedupe, title=title[:200], body=body,
                                     link=link, email_status=status))


def notify_managers(t, key, title, permission=None):
    """Tell the assignee's manager(s); they only receive it if they may see team tasks."""
    for uid in rbac.managers_of(t.assigned_to):
        if uid != t.assigned_by_id and (permission is None or permission in rbac.effective(User.query.get(uid))):
            notify(uid, t, key, title)


def reviewer_ids(t):
    ids = [t.assigned_by_id] if t.assigned_by_id else []
    if not ids:
        ids = [u.id for u in User.query.filter(User.is_active.is_(True)).all()
               if 'tasks.view_all' in rbac.effective(u)]
    return [i for i in ids if i != t.assigned_to]


# ── Keeping tasks in step with the records ───────────────────────────────────

def _cancel(t, why, quiet):
    if t and t.status not in (CANCELLED, DONE):
        t.status = CANCELLED
        log(t, 'Cancelled', why)
        if not quiet:
            notify(t.assigned_to, t, f'cancel:{datetime.utcnow().timestamp()}', 'Task no longer assigned to you')


def sync(kind, obj_id, quiet=False, assigner=None):
    """Create or update the task of one source record. quiet = backfill, no notices."""
    src = SOURCES[kind]
    t = TaskAssignment.query.filter_by(source_type=kind, source_id=str(obj_id)).first()
    obj = src.model.query.get(obj_id)
    if obj is None:
        return _cancel(t, 'Source record deleted', quiet)
    d = src.read(obj)
    if src.person_column:
        u = find_user(*d['names'])
    else:
        u = User.query.get(d['uid']) if d.get('uid') else None
    if not u:
        return _cancel(t, 'Responsible person removed or is not a user account', quiet)

    by = assigner or actor()
    by_user = me() if has_request_context() and not quiet else None
    due = _iso(d['due'])
    mine_notify = not quiet and kind != 'finding'      # the audit module sends its own notices
    new = t is None
    if new:
        number = (db.session.query(db.func.max(TaskAssignment.id)).scalar() or 0) + 1
        created = getattr(obj, 'created_at', None)
        t = TaskAssignment(ref=f'TSK-{datetime.utcnow().year}-{number:05d}', source_type=kind,
                           source_id=str(obj_id), assigned_to=u.id, status=d['state'] or ASSIGNED,
                           assigned_by='' if quiet else by, assigned_by_id=by_user.id if by_user else None,
                           assigned_date=_iso(created) if quiet and created else today(),
                           review_required=src.review)
        db.session.add(t)
    previous, old_status, old_due = t.assigned_to, t.status, t.due_date
    reassigned = not new and (previous != u.id or old_status == CANCELLED)

    t.module, t.title, t.description = d['module'][:60], d['title'][:250], d['description'] or ''
    t.record_type, t.record_id = d['record']
    t.parent_type, t.parent_id = d['parent']
    t.priority, t.due_date = (d['priority'] or '')[:10], due
    t.department_id = d['dept'] or u.department_id
    t.requirements = d.get('requirements', '')
    if new or d.get('evidence_required'):
        t.evidence_required = bool(d.get('evidence_required'))

    if reassigned:
        t.assigned_to, t.assigned_by, t.assigned_date = u.id, by, today()
        t.assigned_by_id = by_user.id if by_user else None
        if previous != u.id:
            t.work_text = t.review_comments = t.submitted_by = None
        t.status = d['state'] or ASSIGNED
    elif d['state'] and d['state'] != t.status:
        # an untouched source status must not undo what the assignee already sent
        t.status = d['state']
    elif not d['state'] and t.status == DONE and d.get('reopen_on_new_due') and due and due != old_due:
        t.status, t.work_text = ASSIGNED, None
    db.session.flush()

    if new:
        log(t, 'Assigned', f'Assigned to {person(u)}' + (' (existing record)' if quiet else ''))
    elif reassigned:
        before = User.query.get(previous)
        log(t, 'Reassigned', f'From {person(before) or "nobody"} to {person(u)}')
        if mine_notify and previous != u.id:
            notify(previous, t, f'gone:{datetime.utcnow().timestamp()}', 'Task reassigned to someone else')
    if (new or reassigned) and mine_notify and t.status not in (DONE, CANCELLED):
        notify(u.id, t, f'assigned:{t.assigned_date}:{u.id}', 'New task assigned to you')
        notify_managers(t, f'team-assigned:{u.id}', 'New task in your team')
    if not new and old_status != t.status:
        log(t, 'Status', f'{old_status} → {t.status}')
        if t.status == DONE:
            t.completed_at, t.completed_by = datetime.utcnow(), by
        if mine_notify:
            stamp = datetime.utcnow().timestamp()
            if t.status == PENDING:
                for rid in reviewer_ids(t):
                    notify(rid, t, f'pending:{stamp}', 'Task submitted for your review')
                notify_managers(t, f'pending:{stamp}', 'A team task was submitted for review', 'tasks.review')
            elif t.status == RETURNED:
                notify(u.id, t, f'returned:{stamp}', 'Task returned for amendment')
            elif t.status == DONE and old_status in (PENDING, RETURNED):
                notify(u.id, t, f'accepted:{stamp}', 'Your task was accepted')
    if not new and old_due and due and old_due != due:
        log(t, 'Due date', f'{old_due} → {due}')
    return t


def _collect(sess, flush_context):
    for obj in list(sess.new) + list(sess.dirty) + list(sess.deleted):
        key = _MODEL_KEYS.get(type(obj))
        if key and obj.id is not None:
            sess.info.setdefault('task_dirty', set()).add((key, obj.id))


def process_pending():
    pending = db.session.info.pop('task_dirty', None)
    if not pending:
        return
    for kind, obj_id in sorted(pending, key=str):
        try:
            sync(kind, obj_id)
            db.session.commit()
        except Exception:
            db.session.rollback()
            current_app.logger.exception(f'task sync failed for {kind} {obj_id}')
    db.session.info.pop('task_dirty', None)


def backfill(app):
    """Give existing assignments a task. Adds rows only; source records are not touched."""
    for kind, src in SOURCES.items():
        try:
            have = {r[0] for r in db.session.query(TaskAssignment.source_id)
                    .filter(TaskAssignment.source_type == kind).all()}
            for (obj_id,) in db.session.query(src.model.id).all():
                if str(obj_id) not in have:
                    sync(kind, obj_id, quiet=True)
            db.session.commit()
        except Exception:
            db.session.rollback()
            app.logger.exception(f'task backfill failed for {kind}')
        db.session.info.pop('task_dirty', None)


def remind():
    """Once a day: due soon and overdue notices."""
    global _reminded_on
    if _reminded_on == date.today():
        return
    _reminded_on = date.today()
    soon = (date.today() + timedelta(days=DUE_SOON_DAYS)).isoformat()
    rows = TaskAssignment.query.filter(TaskAssignment.status.in_([ASSIGNED, PROGRESS, RETURNED]),
                                       TaskAssignment.source_type != 'finding',
                                       TaskAssignment.due_date != '',
                                       TaskAssignment.due_date <= soon).all()
    for t in rows:
        if t.due_date < today():
            notify(t.assigned_to, t, f'overdue:{t.due_date}', 'Task is overdue')
            for rid in reviewer_ids(t):
                notify(rid, t, f'overdue-mgr:{t.due_date}', 'An assigned task is overdue')
            notify_managers(t, f'overdue-mgr:{t.due_date}', 'A team task is overdue')
        else:
            notify(t.assigned_to, t, f'soon:{t.due_date}', 'Task deadline is approaching')
    db.session.commit()


# ── Permissions ──────────────────────────────────────────────────────────────

def is_assignee(t):
    return me() is not None and t.assigned_to == me().id


def in_team(t, u):
    """Is this a task of someone the user is responsible for? Open work follows the person's current
    department and manager; finished work stays with the department it was done in."""
    if t.assigned_to == u.id:
        return False
    if t.status == DONE and t.assignee_department_id:
        return t.assignee_department_id in rbac.managed_departments(u)
    if t.assigned_to in rbac.team_member_ids(u):
        return True
    person_ = User.query.get(t.assigned_to)
    return bool(person_ and not person_.department_id and t.department_id in rbac.managed_departments(u))


def can_oversee(t):
    """All-assignment viewers, Quality for audit work, the assigner, or the assignee's manager."""
    u = me()
    if not u:
        return False
    if rbac.has('tasks.view_all'):
        return True
    if role() == 'compliance_quality' and rbac.has('tasks.review') and t.source_type in QUALITY_TYPES:
        return True
    if t.assigned_by_id == u.id:
        return True
    return rbac.has('tasks.view_department') and in_team(t, u)


def can_review(t):
    return rbac.has('tasks.review') and can_oversee(t) and not is_assignee(t) and _inv_task(t, 'review')   # nobody approves their own work


def can_reassign(t):
    return rbac.has('tasks.reassign') and can_oversee(t) and _inv_task(t, 'reassign')


def _inv_task(t, what):
    import investigation_module
    return investigation_module.task_allowed(t, what)


def can_assign_on(kind, obj):
    if not rbac.has('tasks.assign'):
        return False
    import investigation_module
    if not investigation_module.assign_allowed(kind, obj):
        return False
    if rbac.has('tasks.view_all'):
        return True
    return record_department(obj) in rbac.managed_departments(me())


def get_task(tid):
    t = TaskAssignment.query.get_or_404(tid)
    if not (is_assignee(t) and t.status != CANCELLED or can_oversee(t)):
        abort(403)
    return t


def days_left(t):
    if not t.due_date or t.status in (DONE, CANCELLED):
        return None
    try:
        return (datetime.strptime(t.due_date, '%Y-%m-%d').date() - date.today()).days
    except ValueError:
        return None


def is_overdue(t):
    d = days_left(t)
    return d is not None and d < 0 and t.status != PENDING


FILTERS = [('open', 'My Open Tasks', lambda t: t.status in (ASSIGNED, PROGRESS, RETURNED)),
           ('progress', 'In Progress', lambda t: t.status == PROGRESS),
           ('pending', 'Pending Review', lambda t: t.status == PENDING),
           ('returned', 'Returned for Amendment', lambda t: t.status == RETURNED),
           ('completed', 'Completed', lambda t: t.status == DONE),
           ('overdue', 'Overdue', is_overdue),
           ('all', 'All Tasks', lambda t: True)]


# ── Pages ────────────────────────────────────────────────────────────────────

@tasks.before_request
def require_account():
    if not session.get('admin_logged_in'):
        return redirect(url_for('admin_login', next=request.path))
    if not me():
        abort(403)


def _apply_filters(rows):
    """Employee, module, priority and due-date filters of the team list."""
    a = request.args
    who, module, prio = a.get('who', type=int), a.get('module', ''), a.get('priority', '')
    first, last = a.get('due_from', ''), a.get('due_to', '')
    return [t for t in rows
            if (not who or t.assigned_to == who) and (not module or t.module == module)
            and (not prio or t.priority == prio)
            and (not first or (t.due_date or '') >= first)
            and (not last or (t.due_date and t.due_date <= last))]


PROGRESS_PCT = {ASSIGNED: 0, RETURNED: 50, PROGRESS: 50, PENDING: 80, DONE: 100}


def _listing(rows, scope):
    current = request.args.get('f', 'all' if scope == 'ra' else 'open')
    test = {k: fn for k, _, fn in FILTERS}.get(current, FILTERS[0][2])
    counts = {k: sum(1 for t in rows if fn(t)) for k, _, fn in FILTERS}
    shown = sorted([t for t in rows if test(t)], key=lambda t: (t.due_date or '9999', t.id))
    users = {u.id: u for u in User.query.all()}
    depts = {d.id: d.name for d in Department.query.all()}
    notices = AuditNotification.query.filter_by(user_id=me().id, is_read=False).filter(
        AuditNotification.link.like('/tasks/%')).order_by(AuditNotification.id.desc()).limit(10).all()
    keep = {k: v for k, v in request.args.items() if k != 'f' and v}
    return render_template('tasks/list.html', rows=shown, counts=counts, filters=FILTERS, current=current,
                           keep=keep, pct=PROGRESS_PCT,
                           people=sorted({users[t.assigned_to] for t in rows if t.assigned_to in users},
                                         key=lambda u: u.full_name or u.username),
                           modules=sorted({t.module for t in rows if t.module}),
                           scope=scope, users=users, depts=depts, notices=notices,
                           days_left=days_left, is_overdue=is_overdue)


@tasks.route('/risk-assessments')
def risk_assessments():
    rows = TaskAssignment.query.filter(TaskAssignment.assigned_to == me().id, TaskAssignment.source_type == 'ra',
                                       TaskAssignment.status != CANCELLED).all()
    return _listing(rows, 'ra')


@tasks.route('/')
def mine():
    rows = TaskAssignment.query.filter(TaskAssignment.assigned_to == me().id,
                                       TaskAssignment.status != CANCELLED).all()
    return _listing(rows, 'mine')


@tasks.route('/team')
def team():
    q = TaskAssignment.query.filter(TaskAssignment.status != CANCELLED)
    quality = role() == 'compliance_quality' and rbac.has('tasks.review')
    if not (quality or rbac.has('tasks.view_all|tasks.view_department')):
        abort(403)
    if rbac.has('tasks.view_all'):
        rows = q.all()
    else:
        rows = [t for t in q.all() if can_oversee(t) and not is_assignee(t)]
    return _listing(_apply_filters(rows), 'team')


@tasks.route('/read', methods=['POST'])
def mark_read():
    AuditNotification.query.filter_by(user_id=me().id, is_read=False).filter(
        AuditNotification.link.like('/tasks/%')).update({'is_read': True}, synchronize_session=False)
    db.session.commit()
    return redirect(url_for('tasks.mine'))


@tasks.route('/<int:tid>')
def detail(tid):
    t = get_task(tid)
    AuditNotification.query.filter_by(user_id=me().id, link=f'/tasks/{t.id}').update({'is_read': True})
    db.session.commit()
    src = SOURCES.get(t.source_type)
    if t.source_type == 'finding':                     # the finding has its own full workspace
        return redirect(f'/audit/finding/{t.source_id}')
    if src:
        obj = source_obj(t)
        context = src.context(obj) if obj else []
    else:
        obj = record_obj(t.record_type, t.record_id)
        spec = RECORDS.get(t.record_type)
        context = [(spec[1], spec[2](obj))] + spec[3](obj) if obj else []
    extra = src.extra(obj, t) if src and obj is not None else {}
    return render_template(
        src.template if extra else 'tasks/detail.html', **extra, t=t, src=src, context=[(k, v) for k, v in context if v],
        assignee=User.query.get(t.assigned_to), dept=Department.query.get(t.department_id) if t.department_id else None,
        files=AuditFile.query.filter_by(entity='task', entity_id=str(t.id)).order_by(AuditFile.id).all(),
        history=TaskEvent.query.filter_by(task_id=t.id).order_by(TaskEvent.id.desc()).all(),
        working=is_assignee(t) and rbac.has('tasks.submit') and t.status in (ASSIGNED, PROGRESS, RETURNED),
        reviewing=can_review(t) and t.status == PENDING, overseer=can_reassign(t),
        users=_assignable() if can_reassign(t) else [], days=days_left(t), overdue=is_overdue(t),
        root_cause=(getattr(source_obj(t), 'root_cause', '') or '') if src and src.root_cause else '')


def _assignable():
    q = User.query.filter(User.is_active.is_(True))
    if not rbac.has('tasks.view_all'):
        q = q.filter(User.id.in_(rbac.team_member_ids(me()) | {me().id}))
    return q.order_by(User.full_name).all()


def _save_files(t):
    saved = 0
    for f in request.files.getlist('evidence'):
        if not f or not f.filename:
            continue
        name = os.path.basename(f.filename)[:200]
        if name.rsplit('.', 1)[-1].lower() not in ALLOWED_EXT:
            flash(f'File type not allowed: {name}', 'error')
            continue
        db.session.add(AuditFile(entity='task', entity_id=str(t.id), filename=name,
                                 content_type=f.mimetype, data=f.read(), uploaded_by=actor()))
        log(t, 'Evidence uploaded', name)
        saved += 1
    return saved


@tasks.route('/<int:tid>/work', methods=['POST'])
def work(tid):
    t = get_task(tid)
    if not rbac.has('tasks.submit'):
        abort(403)
    if not is_assignee(t) or t.status not in (ASSIGNED, PROGRESS, RETURNED):
        abort(403)
    src = SOURCES.get(t.source_type)
    step = 'submit' if request.form.get('do') == 'submit' else 'save'
    text = request.form.get('work_text', '').strip()
    _save_files(t)
    db.session.flush()
    files = AuditFile.query.filter_by(entity='task', entity_id=str(t.id)).count()
    t.work_text = text
    obj = source_obj(t) if src else None
    missing = src.prepare(obj, t, step) if obj is not None else []
    if step == 'submit':
        if not text:
            missing.append((src.text_label if src else 'Work done').lower())
        if t.evidence_required and not files:
            missing.append('an evidence file')
    if missing:
        step = 'save'
        flash('Saved, but not submitted. Still needed: ' + ', '.join(missing) + '.', 'error')

    old = t.status
    if step == 'submit':
        t.submitted_by, t.submitted_at = actor(), datetime.utcnow()
        t.status = PENDING if t.review_required else DONE
        if t.status == DONE:
            t.completed_by, t.completed_at = actor(), datetime.utcnow()
    elif t.status == ASSIGNED:
        t.status = PROGRESS
    log(t, 'Submitted' if step == 'submit' else 'Progress saved', text)
    done = _iso(request.form.get('done_date', ''))
    extra = {'files': files, 'done_date': done if done <= today() else ''}
    blocked = request.form.get('blocked_reason', '').strip()
    if blocked:
        log(t, 'Cannot be completed', blocked)
        for rid in reviewer_ids(t):
            notify(rid, t, f'blocked:{datetime.utcnow().timestamp()}', 'An assignee cannot complete a task')
    if src and src.root_cause:
        extra['root_cause'] = request.form.get('root_cause', '').strip()
    if obj is not None:
        src.apply(obj, t, step, text, extra)
    elif step == 'submit' and not t.review_required:
        _write_manual(t)
    if step == 'submit':
        stamp = datetime.utcnow().timestamp()
        for rid in reviewer_ids(t):
            notify(rid, t, f'pending:{stamp}',
                   'Task submitted for your review' if t.status == PENDING else 'Task completed')
        notify_managers(t, f'pending:{stamp}',
                        'A team task was submitted for review' if t.status == PENDING else 'A team task was completed',
                        'tasks.review' if t.status == PENDING else None)
    db.session.commit()
    if step == 'submit':
        flash('Submitted for review.' if t.status == PENDING else 'Task completed.', 'success')
    elif not missing:
        flash('Progress saved.', 'success')
    return redirect(url_for('tasks.detail', tid=t.id))


@tasks.route('/<int:tid>/review', methods=['POST'])
def review(tid):
    t = get_task(tid)
    if not can_review(t) or t.status != PENDING:
        abort(403)
    choice = request.form.get('do')
    step = 'return' if choice in ('return', 'evidence') else 'accept'
    comments = request.form.get('comments', '').strip()
    if choice == 'evidence' and comments:
        comments = f'More evidence needed: {comments}'
    if step == 'return' and not comments:
        flash('Write what must be amended before returning the task.', 'error')
        return redirect(url_for('tasks.detail', tid=t.id))
    if step == 'accept' and t.source_type == 'ra':
        import ra_assignment
        obj_ = source_obj(t)
        left = [m['action'].id for m in ra_assignment.measures(obj_.assessment)
                if m['mine'] and m['action'].status not in ('Mitigation Implemented', 'Under Safety Review',
                                                             'Effectiveness Verification', 'Closed')] if obj_ else []
        if left:
            flash(f'It cannot be accepted: {", ".join(left)} not marked Implemented. Return it with a comment.', 'error')
            return redirect(url_for('tasks.detail', tid=t.id))
    t.reviewed_by, t.reviewed_at, t.review_comments = actor(), datetime.utcnow(), comments
    t.status = RETURNED if step == 'return' else DONE
    if t.status == DONE:
        t.completed_by, t.completed_at = actor(), datetime.utcnow()
    log(t, 'Returned' if step == 'return' else 'Accepted', comments)
    src = SOURCES.get(t.source_type)
    obj = source_obj(t) if src else None
    if obj is not None:
        src.apply(obj, t, step, comments, {})
    elif step == 'accept':
        _write_manual(t)
    notify(t.assigned_to, t, f'{step}:{datetime.utcnow().timestamp()}',
           'Task returned for amendment' if step == 'return' else 'Your task was accepted')
    db.session.commit()
    flash('Returned to the assignee.' if step == 'return' else 'Accepted.', 'success')
    return redirect(url_for('tasks.detail', tid=t.id))


def _write_manual(t):
    """A finished direct assignment leaves its result on the parent record."""
    note = f'[{t.ref} — {t.submitted_by}] {t.title}\n{t.work_text or ""}'
    if t.record_type == 'moc':
        db.session.add(MOCUpdate(moc_id=t.record_id, update_text=note, update_by=t.submitted_by,
                                 update_type='Progress'))
    elif t.record_type == 'investigation':
        inv = Investigation.query.get(t.record_id)
        if inv:
            inv.final_findings = f'{inv.final_findings}\n\n{note}' if inv.final_findings else note


@tasks.route('/<int:tid>/reassign', methods=['POST'])
def reassign(tid):
    t = get_task(tid)
    if not can_reassign(t) or t.status in (DONE, CANCELLED) or t.source_type == 'finding':
        abort(403)
    u = User.query.get(request.form.get('user_id', type=int) or 0)
    if not u or u.id not in [x.id for x in _assignable()]:
        flash('Choose a person.', 'error')
        return redirect(url_for('tasks.detail', tid=t.id))
    due = request.form.get('due_date', '').strip()
    src = SOURCES.get(t.source_type)
    obj = source_obj(t) if src else None
    previous = t.assigned_to
    if obj is not None and not src.can_take(obj, u):
        flash(f'{person(u)} does not manage this department.', 'error')
        return redirect(url_for('tasks.detail', tid=t.id))
    if obj is not None:
        src.reassign(obj, u)                  # the record changes; the task follows it
        if due and t.source_type in ('action', 'ra'):
            obj.due_date = due
        db.session.commit()
        process_pending()
    else:
        t.assigned_to, t.assigned_by, t.assigned_by_id = u.id, actor(), me().id
        t.assigned_date, t.due_date = today(), due or t.due_date
        t.department_id = u.department_id or t.department_id
        if previous != u.id:
            t.status, t.work_text, t.review_comments = ASSIGNED, None, None
            log(t, 'Reassigned', f'From {person(User.query.get(previous))} to {person(u)}')
            notify(previous, t, f'gone:{datetime.utcnow().timestamp()}', 'Task reassigned to someone else')
            notify(u.id, t, f'assigned:{datetime.utcnow().timestamp()}', 'New task assigned to you')
        db.session.commit()
    flash(f'Assigned to {person(u)}.', 'success')
    return redirect(url_for('tasks.detail', tid=t.id))


@tasks.route('/record/<kind>/<rid>', methods=['GET', 'POST'])
def record(kind, rid):
    """Everything assigned on one record, and (where it fits) assign another task."""
    obj = record_obj(kind, rid)
    title, manual = f'{kind} {rid}', False
    q = TaskAssignment.query.filter(db.or_(
        db.and_(TaskAssignment.record_type == kind, TaskAssignment.record_id == rid),
        db.and_(TaskAssignment.parent_type == kind, TaskAssignment.parent_id == rid)))
    rows = q.order_by(TaskAssignment.id).all()
    if obj is not None:
        title, manual = RECORDS[kind][2](obj), can_assign_on(kind, obj)
        if not manual:
            rows = [t for t in rows if is_assignee(t) or can_oversee(t)]
            if not rows:
                abort(403)
    else:
        rows = [t for t in rows if is_assignee(t) or can_oversee(t)]
        if not rows and not rbac.has('tasks.view_all'):
            abort(403)

    if request.method == 'POST':
        if not manual:
            abort(403)
        f = request.form
        u = User.query.get(f.get('user_id', type=int) or 0)
        name, due = f.get('title', '').strip(), f.get('due_date', '').strip()
        if not u or u.id not in [x.id for x in _assignable()] or not name or not due:
            flash('Choose a person, a task title and a due date.', 'error')
            return redirect(request.path)
        number = (db.session.query(db.func.max(TaskAssignment.id)).scalar() or 0) + 1
        t = TaskAssignment(
            ref=f'TSK-{datetime.utcnow().year}-{number:05d}', source_type='manual', source_id=None,
            module=RECORDS[kind][1], record_type=kind, record_id=rid, parent_type='', parent_id='',
            title=name[:250], description=f.get('description', '').strip(), assigned_to=u.id,
            assigned_by=actor(), assigned_by_id=me().id, assigned_date=today(), due_date=due,
            priority=f.get('priority', 'Medium')[:10], department_id=u.department_id or record_department(obj),
            status=ASSIGNED, review_required='review_required' in f,
            evidence_required='evidence_required' in f, requirements=f.get('requirements', '').strip())
        db.session.add(t)
        db.session.flush()
        log(t, 'Assigned', f'Assigned to {person(u)}')
        notify(u.id, t, 'assigned', 'New task assigned to you')
        db.session.commit()
        flash(f'{t.ref} assigned to {person(u)}.', 'success')
        return redirect(request.path)

    return render_template('tasks/record.html', rows=rows, title=title, manual=manual, kind=kind, rid=rid,
                           users={u.id: u for u in User.query.all()},
                           assignable=_assignable() if manual else [], days_left=days_left,
                           is_overdue=is_overdue)


@tasks.route('/file/<int:fid>')
def file(fid):
    rec = AuditFile.query.filter_by(id=fid, entity='task').first_or_404()
    get_task(int(rec.entity_id))
    mime = rec.content_type or 'application/octet-stream'
    inline = request.args.get('view') and (mime == 'application/pdf' or mime in ('image/png', 'image/jpeg', 'image/gif'))
    resp = send_file(io.BytesIO(rec.data), mimetype=mime, as_attachment=not inline, download_name=rec.filename)
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    return resp


# ── Wiring ───────────────────────────────────────────────────────────────────

_RECORD_PAGES = {'finding': 'finding', 'hazard-log': 'hazard', 'investigations': 'investigation', 'moc': 'moc',
                 'risk-assessments': 'risk-assessment', 'actions': 'action'}


def workspace():
    """Dashboard figures for the signed-in user, limited to what they may see."""
    u = me()
    if not u:
        return None
    every = TaskAssignment.query.filter(TaskAssignment.status != CANCELLED).all()
    mine = [t for t in every if t.assigned_to == u.id]

    def count(rows):
        return {k: sum(1 for t in rows if fn(t)) for k, _, fn in FILTERS}

    quality = role() == 'compliance_quality' and rbac.has('tasks.review')
    team = None
    seen = []
    if quality or rbac.has('tasks.view_all|tasks.view_department'):
        seen = [t for t in every if t.assigned_to != u.id and can_oversee(t)]
        users = {x.id: x for x in User.query.all()}
        people = []
        for uid in {t.assigned_to for t in seen}:
            rows = [t for t in seen if t.assigned_to == uid]
            people.append(dict(count(rows), id=uid, name=person(users.get(uid)) or '—'))
        title = ('All departments' if rbac.has('tasks.view_all') else
                 'My team' if rbac.has('tasks.view_department') else 'Quality oversight')
        team = dict(title=title, counts=count(seen),
                    people=sorted(people, key=lambda p: (-p['overdue'], p['name']))[:50])
    notices = AuditNotification.query.filter_by(user_id=u.id, is_read=False)
    live = sorted([t for t in mine if t.status != DONE], key=lambda t: t.due_date or '9999')
    lanes = []
    for title, kind, test in [
            ('Overdue', 'red', is_overdue),
            ('Needs a change', 'amb', lambda t: t.status == RETURNED and not is_overdue(t)),
            ('In hand', 'cy', lambda t: t.status in (ASSIGNED, PROGRESS) and not is_overdue(t)),
            ('With the reviewer', 'vio', lambda t: t.status == PENDING)]:
        rows = [t for t in live if test(t)]
        lanes.append(dict(title=title, kind=kind, total=len(rows),
                          rows=[dict(t=t, days=days_left(t)) for t in rows[:4]]))
    return dict(
        mine=count(mine), team=team, lanes=lanes,
        to_review=sum(1 for t in seen if t.status == PENDING and can_review(t)) if rbac.has('tasks.review') else None,
        upcoming=sorted([t for t in mine if t.due_date and t.status not in (DONE, PENDING)],
                        key=lambda t: t.due_date)[:5],
        unread=notices.count(), notices=notices.order_by(AuditNotification.id.desc()).limit(5).all(),
        activity=db.session.query(TaskEvent, TaskAssignment).join(
            TaskAssignment, TaskAssignment.id == TaskEvent.task_id).filter(
            TaskEvent.by == actor()).order_by(TaskEvent.id.desc()).limit(5).all())


def awaiting_review():
    """Submitted tasks this person has to accept or return. They stay until decided, read or not."""
    if not (session.get('admin_logged_in') and me() and rbac.has('tasks.review')):
        return []
    if 'task_review' not in g:
        g.task_review = [t for t in TaskAssignment.query.filter_by(status=PENDING)
                         .order_by(TaskAssignment.submitted_at.desc()).all() if can_review(t)]
    return g.task_review


def header_alerts():
    """Waiting reviews, then unread notifications, for the alerts button in the page header."""
    u = me() if session.get('admin_logged_in') else None
    if not u:
        return dict(count=0, notices=[])
    q = AuditNotification.query.filter_by(user_id=u.id, is_read=False)
    import ra_review
    mitigations = ra_review.queue()
    waiting = [t for t in awaiting_review() if t.source_type != 'ra']
    links = {f'/tasks/{t.id}' for t in awaiting_review()} | {'/safety-review'}
    others = [n for n in q.order_by(AuditNotification.id.desc()).all() if n.link not in links]
    notices = [dict(link=f'/safety-review#{i["action"].id}', title='Waiting for your safety review',
                    body=f'{i["action"].id} · {i["ra"].control_number} · {i["manager"]}') for i in mitigations]
    notices += [dict(link=f'/tasks/{t.id}', title='Waiting for your safety review',
                     body=f'{t.ref} · {t.title} · submitted by {t.submitted_by or "the assignee"}') for t in waiting]
    return dict(count=len(notices) + len(others), notices=notices[:5] + others[:5])


def init_app(app, send_email):
    global _send_email
    _send_email = send_email
    app.register_blueprint(tasks)
    app.jinja_env.globals['awaiting_review'] = awaiting_review
    app.jinja_env.globals['task_workspace'] = workspace
    app.jinja_env.globals['header_alerts'] = header_alerts
    event.listen(db.session, 'after_flush', _collect)

    @app.after_request
    def _sync_tasks(response):
        if response.status_code < 500:
            process_pending()
        return response

    @app.before_request
    def _daily_reminders():
        if session.get('admin_logged_in') and request.method == 'GET' and not request.path.startswith('/static'):
            try:
                remind()
            except Exception:
                db.session.rollback()
                app.logger.exception('task reminders failed')

    @app.context_processor
    def _task_globals():
        if not has_request_context() or not session.get('admin_logged_in'):
            return {}
        try:
            u = me()
            if not u:
                return {}
            open_q = TaskAssignment.query.filter(TaskAssignment.assigned_to == u.id,
                                                 TaskAssignment.status.in_([ASSIGNED, PROGRESS, RETURNED]))
            out = {'task_open': open_q.count(),
                   'task_overdue': open_q.filter(TaskAssignment.due_date != '',
                                                 TaskAssignment.due_date < today()).count(),
                   'task_unread': AuditNotification.query.filter_by(user_id=u.id, is_read=False)
                   .filter(AuditNotification.link.like('/tasks/%')).count()}
            parts = request.path.strip('/').split('/')
            if parts[:2] == ['audit', 'finding'] and len(parts) == 3:
                parts = ['finding', parts[2]]
            if parts[0] == 'moc' and parts[2:] == ['detail']:
                parts = parts[:2]
            if len(parts) == 2 and parts[0] in _RECORD_PAGES and parts[1] not in ('new', 'dashboard'):
                kind = _RECORD_PAGES[parts[0]]
                obj = record_obj(kind, parts[1])
                if obj is not None and can_assign_on(kind, obj):
                    out['task_record_url'] = f'/tasks/record/{kind}/{parts[1]}'
            if rbac.has('tasks.assign|tasks.reassign'):
                out['task_user_names'] = [person(x) for x in _assignable()]
            return out
        except Exception:
            db.session.rollback()
            return {}
