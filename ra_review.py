"""Safety review of risk assessment mitigations.

The queue is built from the Action records, so a submission arrives however it was made (the manager's
assessment task, the action page or a portal). Decisions are written on the same Action; no second record
or status is kept. Closing the action and closing the risk stay separate steps, as before.
"""
import re
from datetime import datetime

from flask import abort, flash, g, redirect, render_template, request, send_file, session, url_for

import rbac
import tasks as T
import ra_assignment
import storage
from models import (db, Action, ActionHistory, AuditFile, AuditNotification, Department, RAMitigation, RARow,
                    RiskAssessment, TaskAssignment, TaskEvent, User)

SUBMITTED = ('Mitigation Implemented', 'Under Safety Review')
APPROVED = ('Effectiveness Verification', 'Closed')
LABELS = {'Mitigation Implemented': 'Submitted for Safety Review', 'Under Safety Review': 'Submitted for Safety Review',
          'Returned': 'Returned for Revision', 'Effectiveness Verification': 'Approved / Implementation Verified'}


def label(status):
    return LABELS.get(status, status or 'Open')


def may_review():
    """Safety Managers and Administrators: they see every assignment and may accept or return work."""
    return bool(session.get('admin_logged_in') and T.me() and rbac.has('tasks.view_all')
                and rbac.has('tasks.review|actions.verify'))


def _own_work(act):
    me = T.me()
    names = {(me.username or '').lower(), (me.full_name or '').lower()} - {''}
    return (act.sag_member or act.owner or '').strip().lower() in names


def _task_for(act, mit):
    """The task the manager works in: the action's own, else the assessment assignment's."""
    own = TaskAssignment.query.filter_by(source_type='action', source_id=act.id).first()
    if own and own.status != T.CANCELLED:
        return own
    lead = ra_assignment.lead_of(mit.assessment_id)
    return ra_assignment.task_of(lead) if lead else None


def _submitted(act):
    row = ActionHistory.query.filter(ActionHistory.action_id == act.id,
                                     ActionHistory.to_status.in_(SUBMITTED)) \
        .order_by(ActionHistory.id.desc()).first()
    return (row.changed_at, row.changed_by) if row else (None, None)


def _item(mit, act, task, kind):
    ra = db.session.get(RiskAssessment, mit.assessment_id)
    if not ra:
        return None
    at, by = _submitted(act)
    if at is None and task is not None:
        at, by = task.submitted_at, task.submitted_by
    files = AuditFile.query.filter(db.or_(
        db.and_(AuditFile.entity.in_(('measure', 'action')), AuditFile.entity_id == act.id),
        db.and_(AuditFile.entity == 'task', AuditFile.entity_id == str(task.id if task else 0)))) \
        .order_by(AuditFile.id).all()
    blocked = TaskEvent.query.filter_by(task_id=task.id, event='Cannot be completed') \
        .order_by(TaskEvent.id.desc()).first() if task else None
    dept = db.session.get(Department, act.department_id or ra.department_id or 0)
    return dict(action=act, mit=mit, ra=ra, task=task, kind=kind, files=files, at=at, by=by,
                department=dept.name if dept else '', manager=act.sag_member or act.owner or '',
                due=act.due_date or (task.due_date if task else '') or '',
                details=act.corrective_description or '', comments=(task.work_text if task else '') or '',
                blocked=blocked.detail if blocked and kind == 'unfinished' else '',
                status=label(act.status) if kind == 'submitted' else
                ('Sent to Safety but not implemented' if task and task.status == T.PENDING
                 else 'Task accepted but not implemented'),
                history=ActionHistory.query.filter_by(action_id=act.id).order_by(ActionHistory.id.desc()).limit(8).all(),
                own=_own_work(act))


def queue():
    """Everything waiting for a Safety decision, oldest submission first."""
    if not may_review():
        return []
    if 'ra_queue' in g:
        return g.ra_queue
    out, seen = [], set()
    rows = db.session.query(RAMitigation, Action).join(Action, Action.id == RAMitigation.action_id)
    for mit, act in rows.filter(Action.status.in_(SUBMITTED)).all():
        if act.id not in seen:
            seen.add(act.id)
            out.append(_item(mit, act, _task_for(act, mit), 'submitted'))
    # work sent as finished, or already accepted, while the measure itself was never implemented
    for t in TaskAssignment.query.filter(TaskAssignment.source_type == 'ra',
                                         TaskAssignment.status.in_((T.PENDING, T.DONE))).all():
        obj = T.source_obj(t)
        if not obj or not obj.assessment:
            continue
        for m in ra_assignment.measures(obj.assessment):
            act = m['action']
            if m['mine'] and act.id not in seen and act.status not in APPROVED + SUBMITTED:
                seen.add(act.id)
                out.append(_item(m['mit'], act, t, 'unfinished'))
    g.ra_queue = sorted([i for i in out if i], key=lambda i: (i['at'] or datetime.max, i['action'].id))
    return g.ra_queue


def log_submission(act, old, by=None):
    db.session.add(ActionHistory(action_id=act.id, changed_by=by or T.actor(), from_status=old,
                                 to_status=act.status, field_changed='submission',
                                 notes=(act.corrective_description or '')[:2000]))


def settle(task):
    """Bring the assessment task in step with the decisions on its measures."""
    obj = T.source_obj(task)
    if not obj or not obj.assessment:
        return
    mine = [m['action'] for m in ra_assignment.measures(obj.assessment) if m['mine']]
    if not mine:
        return
    old = task.status
    if any(a.status == 'Returned' for a in mine):
        task.status = T.RETURNED
        task.review_comments = '; '.join(f'{a.id}: {a.safety_review_notes or "returned"}'
                                         for a in mine if a.status == 'Returned')
    elif any(a.status in SUBMITTED for a in mine):
        task.status = T.PENDING
    elif all(a.status in APPROVED for a in mine):
        task.status = T.DONE
    else:
        task.status = T.PROGRESS
    if task.status == old:
        return
    if task.status in (T.DONE, T.RETURNED):
        task.reviewed_by, task.reviewed_at = T.actor(), datetime.utcnow()
    task.completed_by = T.actor() if task.status == T.DONE else None
    task.completed_at = datetime.utcnow() if task.status == T.DONE else None
    T.log(task, {T.DONE: 'Accepted', T.RETURNED: 'Returned'}.get(task.status, 'Status'),
          task.review_comments if task.status == T.RETURNED else f'{old} → {task.status}')


def decide(item, approve, comments):
    act, task = item['action'], item['task']
    old = act.status
    act.safety_reviewer, act.safety_review_date, act.safety_review_notes = T.actor(), T.today(), comments
    if approve:
        act.status, act.mitigation_status = 'Effectiveness Verification', 'Completed'
    else:
        act.status, act.mitigation_status = 'Returned', 'In Progress'
        act.implementation_date = None
        act.rejection_notes, act.reopen_count = comments, (act.reopen_count or 0) + 1
    db.session.add(ActionHistory(action_id=act.id, changed_by=T.actor(), from_status=old, to_status=act.status,
                                 field_changed='safety_review', notes=comments))
    if not task:
        return
    T.log(task, 'Measure approved' if approve else 'Measure returned',
          f'{act.id}: {comments}' if comments else act.id)
    db.session.flush()
    if task.source_type == 'ra':
        settle(task)
    else:
        task.status = T.DONE if approve else T.RETURNED
        task.reviewed_by, task.reviewed_at, task.review_comments = T.actor(), datetime.utcnow(), comments
    stamp = datetime.utcnow().timestamp()
    T.notify(task.assigned_to, task, f'measure:{act.id}:{stamp}',
             f'Mitigation {act.id} approved' if approve else f'Mitigation {act.id} returned for revision')


def page():
    if not may_review():
        abort(403)
    items = queue()
    wanted = request.args.get('ra', '')
    return render_template('tasks/safety_review.html', items=[i for i in items if not wanted or i['ra'].id == wanted],
                           total=len(items), wanted=wanted, label=label,
                           other=[t for t in T.awaiting_review() if t.source_type not in ('ra',)])


def decision(aid):
    if not may_review():
        abort(403)
    item = next((i for i in queue() if i['action'].id == aid), None)
    if not item:
        flash('That mitigation is no longer waiting for review.', 'error')
        return redirect(url_for('safety_review'))
    approve = request.form.get('do') == 'approve'
    comments = request.form.get('comments', '').strip()[:4000]
    if item['own']:
        flash('You cannot review your own work.', 'error')
    elif approve and item['kind'] != 'submitted':
        flash('It cannot be approved: the measure was not marked Implemented. Return it instead.', 'error')
    elif not approve and not comments:
        flash('Write what must be done or what evidence is missing before returning it.', 'error')
    else:
        decide(item, approve, comments)
        db.session.commit()
        flash(f'{aid} approved.' if approve else f'{aid} returned to {item["manager"] or "the manager"}.', 'success')
    return redirect(url_for('safety_review'))


def evidence(aid, fid):
    if not may_review():
        abort(403)
    item = next((i for i in queue() if i['action'].id == aid), None)
    f = next((f for f in item['files'] if f.id == fid), None) if item else None
    if not f:
        abort(404)
    inline = request.args.get('view') and f.content_type in ('application/pdf', 'image/png', 'image/jpeg', 'image/gif')
    import io
    resp = send_file(io.BytesIO(storage.content(f)), mimetype=f.content_type or 'application/octet-stream',
                     as_attachment=not inline, download_name=f.filename)
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    return resp


def notify_new():
    """An in-app notice for every reviewer when a mitigation arrives by a path that has no task step."""
    rows = db.session.query(RAMitigation, Action).join(Action, Action.id == RAMitigation.action_id) \
        .filter(Action.status.in_(SUBMITTED)).all()
    if not rows:
        return
    reviewers = [u for u in User.query.filter(User.is_active.is_(True)).all()
                 if u.role == 'admin' or {'tasks.view_all', 'tasks.review'} <= set(rbac.effective(u))]
    added = False
    for mit, act in rows:
        latest = ActionHistory.query.filter(ActionHistory.action_id == act.id, ActionHistory.to_status.in_(SUBMITTED)) \
            .order_by(ActionHistory.id.desc()).first()
        key = f'ra-submit:{act.id}:{latest.id if latest else 0}'
        for u in reviewers:
            if AuditNotification.query.filter_by(user_id=u.id, dedupe_key=key).first():
                continue
            db.session.add(AuditNotification(
                user_id=u.id, dedupe_key=key, title='Mitigation submitted for safety review',
                body=f'{act.id} · {(act.description or "")[:120]}', link='/safety-review'))
            added = True
    if added:
        db.session.commit()


def init_app(app, require_login):
    app.add_url_rule('/safety-review', 'safety_review', require_login(page))
    app.add_url_rule('/safety-review/<aid>', 'safety_review_decide', require_login(decision), methods=['POST'])
    app.add_url_rule('/safety-review/<aid>/file/<int:fid>', 'safety_review_file', require_login(evidence))
    app.jinja_env.globals.update(review_queue=queue, mitigation_label=label)

    @app.after_request
    def _announce(response):
        if request.method == 'POST' and response.status_code < 400 and session.get('admin_logged_in') \
                and re.match(r'^/(actions|sag|sag-actions|tasks|api)/', request.path):
            try:
                notify_new()
            except Exception:
                db.session.rollback()
                app.logger.exception('review notice failed')
        return response
