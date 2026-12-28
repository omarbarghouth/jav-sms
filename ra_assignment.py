"""Responsible Manager assignment of a whole Risk Assessment.

One assignment per assessment (RAAssignment) feeds one task in the existing unified task list, so
"My Tasks" and "My Risk Assessments" show the same record. Mitigation measures with no other named
owner are tracked inside that task; a measure given to someone else keeps its own action task.
"""
import io
import os
from datetime import date, datetime

from flask import abort, flash, redirect, request, send_file, session, url_for

import rbac
import risk_register
import tasks as T
from models import (db, Action, ActionHistory, AuditFile, Department, RAAssignment, RAMitigation, RiskAssessment, RbacDepartment,
                    TaskAssignment, TaskEvent, User)

KIND = 'ra'
STARTED = ('In Progress', 'Pending Review', 'Returned', 'Completed')
FINISHED = ('Closed', 'Effectiveness Verification')
MEASURE_STATES = ['Not Started', 'In Progress', 'Implemented']


# ── Who may be chosen, and who may choose ────────────────────────────────────

def departments_led(user):
    """Departments this account manages: with the manager permission, or named as manager. Not mere members."""
    effective = rbac.effective(user)
    if 'tasks.submit' not in effective:
        return set()
    if 'tasks.view_department' in effective:
        return rbac.managed_departments(user)
    return {d.department_id for d in RbacDepartment.query.filter_by(manager_id=user.id)}


def eligible(user, dept_id):
    return bool(user and user.is_active and dept_id and dept_id in departments_led(user))


def managers_by_department():
    out = {}
    for u in User.query.filter(User.is_active.is_(True)).order_by(User.full_name).all():
        for d in departments_led(u):
            out.setdefault(str(d), []).append([u.id, T.person(u)])
    return out


def can_assign(dept_id=None):
    """Administrators and Safety Managers: those who edit risk and see every department's assignments."""
    return (rbac.has('risk.edit|risk.create') and rbac.has('tasks.assign|tasks.reassign')
            and rbac.has('tasks.view_all'))


# ── Mitigation measures of an assessment ─────────────────────────────────────

def lead_of(ra_id):
    """The assignment of an assessment, following it to a newer revision."""
    seen = set()
    while ra_id and ra_id not in seen:
        seen.add(ra_id)
        a = RAAssignment.query.filter_by(assessment_id=ra_id).first()
        if a:
            return a
        newer = RiskAssessment.query.filter_by(parent_ra_id=ra_id).first()
        ra_id = newer.id if newer else None
    return None


def manager_name(ra_id):
    a = lead_of(ra_id)
    u = db.session.get(User, a.manager_id) if a and a.manager_id else None
    return T.person(u)


def covered(act):
    """Is this measure part of the assessment manager's task (so it needs no task of its own)?"""
    mit = RAMitigation.query.filter_by(action_id=act.id).first()
    a = lead_of(mit.assessment_id) if mit else None
    u = db.session.get(User, a.manager_id) if a and a.manager_id else None
    if not u:
        return False
    named = (act.sag_member or act.owner or '').strip()
    if named and not _is_person(named, u):
        return False
    own = TaskAssignment.query.filter_by(source_type='action', source_id=act.id).first()
    return not (own and own.status in STARTED)


def measures(ra):
    out = []
    for row in ra.rows:
        mit = risk_register.mitigation_for(row)
        act = db.session.get(Action, mit.action_id) if mit and mit.action_id else None
        if not act:
            continue
        files = AuditFile.query.filter_by(entity='measure', entity_id=act.id).order_by(AuditFile.id).all()
        out.append(dict(row=row, mit=mit, action=act, files=files, mine=covered(act),
                        owner=act.sag_member or act.owner or '',
                        status=risk_register.implementation([act], True)))
    return out


def ensure_actions(ra):
    for row in ra.rows:
        if (row.further_mitigations or '').strip() and not risk_register.mitigation_for(row):
            risk_register.ensure_action(row, row.further_mitigations.strip())
    db.session.flush()


def _is_person(name, user):
    key = (name or '').strip().lower()
    return bool(key and user and key in ((user.full_name or '').lower(), user.username.lower()))


def _take_over(ra, manager, people):
    """Measures that name the assessment manager (or nobody) are covered by the assessment task.
    The manager's name goes on the Action itself."""
    for m in measures(ra):
        act, mit = m['action'], m['mit']
        named = m['owner'] or mit.responsible_manager
        if named and not any(_is_person(named, u) for u in people):
            continue
        task = TaskAssignment.query.filter_by(source_type='action', source_id=act.id).first()
        if task and task.status in STARTED:
            continue                                   # work already under way stays where it is
        if task and task.status != T.CANCELLED:
            task.status = T.CANCELLED
            T.log(task, 'Cancelled', 'Now part of the risk assessment assignment')
        act.owner = mit.responsible_manager = T.person(manager) if manager else ''
        act.sag_member = None
        act.department_id = ra.department_id


def assign(ra, manager, due, instructions, department_id):
    """Create, change or remove the assignment. The task follows through the normal sync."""
    a = ra.assignment_rec
    if not a:
        if not manager:
            return None
        a = RAAssignment(assessment=ra)
        db.session.add(a)
    previous = db.session.get(User, a.manager_id) if a.manager_id else None
    old_due = a.due_date or ''
    a.manager_id = manager.id if manager else None
    a.department_id = department_id or ra.department_id
    a.due_date, a.instructions = due, instructions
    a.assigned_by, a.updated_at = T.actor(), datetime.utcnow()
    db.session.flush()
    if manager:
        ensure_actions(ra)
    _take_over(ra, manager, [u for u in (manager, previous) if u])
    db.session.commit()
    T.process_pending()
    task = task_of(a)
    if task and old_due and due != old_due and previous and manager and previous.id == manager.id:
        T.notify(manager.id, task, f'due:{due}:{datetime.utcnow().timestamp()}', 'Due date of your risk assessment changed')
        db.session.commit()
    return task


def task_of(a):
    return TaskAssignment.query.filter_by(source_type=KIND, source_id=str(a.id)).first() if a else None


# ── Task source ──────────────────────────────────────────────────────────────

def fill_names(ra):
    """Actions of an assigned assessment that name nobody get the Responsible Manager's name.
    Only blanks are filled; a name somebody entered is never replaced."""
    a = lead_of(ra.id) if ra is not None else None
    manager = db.session.get(User, a.manager_id) if a and a.manager_id else None
    if not manager:
        return 0
    done = 0
    for m in measures(ra):
        act, mit = m['action'], m['mit']
        if m['owner'] or act.status == 'Closed' or (mit.responsible_manager or '').strip() not in ('', T.person(manager)):
            continue
        act.owner = mit.responsible_manager = T.person(manager)
        act.department_id = act.department_id or ra.department_id
        done += 1
    return done


def fill_all_names():
    total = 0
    for a in RAAssignment.query.filter(RAAssignment.manager_id.isnot(None)).all():
        total += fill_names(a.assessment)
    if total:
        db.session.commit()
    return total


class RASource(T.Source):
    label, model, person_column = 'Risk Assessment', RAAssignment, False
    text_label = 'Implementation comments'
    template = 'tasks/ra_workspace.html'

    def read(self, o):
        ra = o.assessment
        return dict(uid=o.manager_id if ra else None,
                    title=f'Risk Assessment {ra.control_number}: {(ra.title or "")[:100]}' if ra else 'Risk Assessment',
                    description=o.instructions or (ra.general_description if ra else ''), due=o.due_date,
                    priority='High' if ra and ra.risk_level_prior == 'INTOLERABLE' else 'Medium',
                    dept=o.department_id, state=None, module='Risk Assessment',
                    record=('risk-assessment', o.assessment_id), parent=('', ''),
                    requirements='Carry out your mitigation measures, record progress, attach evidence and submit.')

    def extra(self, o, t):
        ra = o.assessment
        rows = []
        for row in ra.rows:
            controls = [row.current_defenses] if row.current_defenses else []
            controls += [f'{c.category or "Control"}: {c.description}' for c in row.controls]
            rows.append(dict(row=row, controls=controls))
        return dict(ra=ra, assignment=o, rows=rows, measures=measures(ra), measure_states=MEASURE_STATES)

    def prepare(self, o, t, step):
        """Save each measure's progress and evidence; say what is still needed before submitting."""
        fill_names(o.assessment)
        missing, mine = [], [m for m in measures(o.assessment) if m['mine']]
        for m in mine:
            act = m['action']
            if act.status in FINISHED:
                continue
            state = request.form.get(f'measure_{act.id}_status', '')
            comment = request.form.get(f'measure_{act.id}_comment', '').strip()
            done = T._iso(request.form.get(f'measure_{act.id}_date', ''))
            if f'measure_{act.id}_comment' in request.form:
                act.corrective_description = comment
            if state in MEASURE_STATES:
                act.mitigation_status = {'Implemented': 'Completed'}.get(state, state)
                if state == 'Implemented':
                    act.implementation_date = done if done and done <= T.today() else (act.implementation_date or T.today())
                    if act.status in ('Open', 'Assigned', 'Overdue'):
                        act.status = 'In Progress'
                elif state == 'In Progress':
                    act.status, act.implementation_date = 'In Progress', None
                elif act.status != 'Returned':
                    act.status, act.implementation_date = 'Open', None
            for f in request.files.getlist(f'measure_{act.id}_files'):
                name = os.path.basename((f.filename or '').replace('\\', '/'))[:200]
                if not name:
                    continue
                if name.rsplit('.', 1)[-1].lower() not in T.ALLOWED_EXT:
                    flash(f'File type not allowed: {name}', 'error')
                    continue
                db.session.add(AuditFile(audit_id='', entity='measure', entity_id=act.id, filename=name,
                                         content_type=(f.mimetype or '')[:100], data=f.read(), uploaded_by=T.actor()))
                T.log(t, 'Evidence uploaded', f'{act.id}: {name}')
        db.session.flush()
        if step == 'submit' and mine and not request.form.get('blocked_reason', '').strip():
            left = [m for m in mine if m['action'].mitigation_status != 'Completed' and m['action'].status not in FINISHED]
            if left:
                missing.append('"Implemented" on every measure of yours, or a reason why it cannot be done')
            if any(m['action'].mitigation_status == 'Completed' and m['action'].status not in FINISHED
                   and not (m['action'].corrective_description or '').strip() for m in mine):
                missing.append('implementation details in the Comments box of each measure')
            count = AuditFile.query.filter(db.or_(
                db.and_(AuditFile.entity == 'task', AuditFile.entity_id == str(t.id)),
                db.and_(AuditFile.entity == 'measure',
                        AuditFile.entity_id.in_([m['action'].id for m in mine])))).count()
            if not count:
                missing.append('an evidence file')
        return missing

    def apply(self, o, t, step, text, extra):
        import ra_review                                 # ra_review reads this module
        for m in measures(o.assessment):
            if not m['mine']:
                continue
            act = m['action']
            old = act.status
            if step == 'submit' and act.mitigation_status == 'Completed' and act.status not in FINISHED + ('Mitigation Implemented',):
                act.status = 'Mitigation Implemented'
                act.evidence = f'{act.corrective_description or text}\n[{t.ref}]'
                ra_review.log_submission(act, old)
            elif step in ('accept', 'return') and act.status == 'Mitigation Implemented':
                act.safety_reviewer, act.safety_review_date, act.safety_review_notes = T.actor(), T.today(), text
                act.status = 'Returned' if step == 'return' else 'Effectiveness Verification'
                if step == 'return':
                    act.mitigation_status = 'In Progress'
                db.session.add(ActionHistory(action_id=act.id, changed_by=T.actor(), from_status=old,
                                             to_status=act.status, field_changed='safety_review', notes=text))

    def can_take(self, o, user):
        return eligible(user, o.department_id)

    def reassign(self, o, u):
        previous = db.session.get(User, o.manager_id) if o.manager_id else None
        o.manager_id, o.assigned_by, o.updated_at = u.id, T.actor(), datetime.utcnow()
        _take_over(o.assessment, u, [x for x in (u, previous) if x])


# ── Pages and wiring ─────────────────────────────────────────────────────────

def save_from_form(ra, form):
    """Used by the new-assessment form and the assignment card. Returns the task, if any."""
    uid = form.get('ra_manager_id', type=int)
    if not uid and not ra.assignment_rec:
        return None
    dept_id = ra.department_id
    if not can_assign(dept_id):
        flash('The assessment was saved. You do not have permission to assign it.', 'error')
        return None
    manager = db.session.get(User, uid) if uid else None
    if uid and not eligible(manager, dept_id):
        flash('Not assigned: that person does not manage this department.', 'error')
        return None
    task = assign(ra, manager, T._iso(form.get('ra_due_date', '')), form.get('ra_instructions', '').strip()[:4000],
                  dept_id)
    if manager:
        flash(f'Assigned to {T.person(manager)}.', 'success')
    return task


def update_assignment(ra_id):
    ra = db.session.get(RiskAssessment, ra_id) or abort(404)
    if not can_assign(ra.department_id):
        abort(403)
    save_from_form(ra, request.form)
    # measures the admin gives to a different person get their own action task
    for m in measures(ra):
        key = f'measure_owner_{m["action"].id}'
        if key not in request.form or m['action'].status in FINISHED:
            continue
        u = db.session.get(User, request.form.get(key, type=int) or 0)
        manager_id = ra.assignment_rec.manager_id if ra.assignment_rec else None
        act, mit = m['action'], m['mit']
        if u and u.is_active and u.id != manager_id:
            act.owner = act.sag_member = mit.responsible_manager = T.person(u)
            act.department_id = u.department_id or act.department_id
        else:
            act.owner = mit.responsible_manager = manager_name(ra.id)
            act.sag_member = None
        due = T._iso(request.form.get(f'measure_due_{act.id}', ''))
        if due:
            act.due_date = mit.due_date = due
    db.session.commit()
    T.process_pending()
    return redirect(url_for('ra_detail', ra_id=ra_id) + '#assignment')


def panel(ra):
    """Everything the assignment card on the assessment page shows."""
    a = ra.assignment_rec
    task = task_of(a)
    return dict(a=a, task=task if task and task.status != T.CANCELLED else None,
                manager=db.session.get(User, a.manager_id) if a and a.manager_id else None,
                history=TaskEvent.query.filter_by(task_id=task.id).order_by(TaskEvent.id.desc()).all() if task else [],
                measures=measures(ra), allowed=can_assign(ra.department_id),
                managers=managers_by_department().get(str(ra.department_id), []),
                people=User.query.filter(User.is_active.is_(True)).order_by(User.full_name).all())


def measure_file(tid, fid):
    t = T.get_task(tid)
    a = db.session.get(RAAssignment, int(t.source_id)) if t.source_type == KIND else None
    if not a:
        abort(404)
    ids = [m['action'].id for m in measures(a.assessment)]
    rec = AuditFile.query.filter(AuditFile.id == fid, AuditFile.entity == 'measure',
                                 AuditFile.entity_id.in_(ids or [''])).first_or_404()
    resp = send_file(io.BytesIO(rec.data), mimetype=rec.content_type or 'application/octet-stream',
                     as_attachment=True, download_name=rec.filename)
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    return resp


def nav():
    """Count for the My Risk Assessments menu entry; None hides it."""
    u = T.me() if session.get('admin_logged_in') else None
    if not u:
        return None
    rows = TaskAssignment.query.filter(TaskAssignment.source_type == KIND, TaskAssignment.assigned_to == u.id,
                                       TaskAssignment.status != T.CANCELLED).all()
    # Safety and Administrators hand assessments out; the entry is for people who receive them
    mine = rbac.effective(u)
    if not rows and ('tasks.view_department' not in mine or 'tasks.view_all' in mine):
        return None
    return sum(1 for t in rows if t.status in (T.ASSIGNED, T.PROGRESS, T.RETURNED))


def init_app(app, require_login):
    T.SOURCES[KIND] = RASource()
    T._MODEL_KEYS[RAAssignment] = KIND
    app.add_url_rule('/risk-assessments/<ra_id>/assignment', 'ra_update_assignment',
                     require_login(update_assignment), methods=['POST'])
    app.add_url_rule('/tasks/<int:tid>/measure-file/<int:fid>', 'ra_measure_file',
                     require_login(measure_file))
    app.jinja_env.globals.update(ra_nav=nav, ra_panel=panel, ra_managers=managers_by_department,
                                 ra_can_assign=can_assign)
