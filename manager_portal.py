"""Responsible Manager Portal (phase 1): one read-only view of the existing task list.

Nothing is stored here. Rows are task_assignments; acting on one happens on its existing page.
What a manager sees follows the rules already in place:
  mine        tasks assigned to them, from any department
  team        tasks of their people (tasks.in_team), which they can already open
  department  actions of their departments held by someone else (actions.view_department)
Seeing every task (tasks.view_all) does not widen this page.
"""
from datetime import date, timedelta

from flask import abort, render_template, request

import ra_assignment
import rbac
import tasks as T
from models import (db, Action, AuditFinding, AuditNotification, Department, TaskAssignment, User)

CATEGORIES = [('safety', 'Safety reports'), ('risk', 'Risk mitigation'), ('finding', 'Audit findings'),
              ('action', 'Corrective actions'), ('other', 'Other assignments')]
SCOPES = [('all', 'All'), ('mine', 'Assigned to me'), ('team', 'My team'), ('department', 'Department actions')]

# record states in which a finished task still waits for verification and closure
AWAITING_VERIFICATION = {'action': 'Effectiveness Verification', 'finding': 'Accepted'}

STATUSES = [
    ('open', 'Open items', lambda r: not r['closed']),
    ('new', 'New, not started', lambda r: r['t'].status == T.ASSIGNED),
    ('pending', 'Pending response', lambda r: r['t'].status in (T.ASSIGNED, T.PROGRESS, T.RETURNED)),
    ('submitted', 'Submitted for review', lambda r: r['t'].status == T.PENDING),
    ('returned', 'Returned for revision', lambda r: r['t'].status == T.RETURNED),
    ('overdue', 'Overdue', lambda r: r['overdue']),
    ('verification', 'Awaiting verification', lambda r: r['verifying']),
    ('closed', 'Closed', lambda r: r['closed']),
]
TESTS = {key: test for key, _, test in STATUSES}


def departments():
    u = T.me()
    return ra_assignment.departments_led(u) if u else set()


def is_manager():
    try:
        return bool(departments())
    except Exception:
        return False


def category(t, action):
    if t.source_type == 'ra' or t.record_type == 'risk-assessment':
        return 'risk'
    if t.source_type == 'action':
        return 'risk' if action is not None and (action.source == 'Risk Assessment' or action.linked_ra_id) \
            else 'action'
    if t.source_type == 'finding' or t.record_type == 'finding':
        return 'finding'
    return 'other'            # safety report responses arrive with their own workflow (later phase)


def rows():
    """Every item this manager may see, each once."""
    u, led = T.me(), departments()
    team_ok = rbac.has('tasks.view_department')
    dept_ok = rbac.has('actions.view_department')
    found = []
    for t in TaskAssignment.query.filter(TaskAssignment.status != T.CANCELLED).all():
        if t.assigned_to == u.id:
            found.append((t, 'mine'))
        elif team_ok and T.in_team(t, u):
            found.append((t, 'team'))
        elif dept_ok and t.source_type == 'action' and t.department_id in led:
            found.append((t, 'department'))

    def records(model, kind):
        ids = [t.source_id for t, _ in found if t.source_type == kind]
        return {str(x.id): x for x in model.query.filter(model.id.in_(ids)).all()} if ids else {}

    actions, findings = records(Action, 'action'), records(AuditFinding, 'finding')
    out = []
    for t, scope in found:
        record = actions.get(t.source_id) if t.source_type == 'action' else \
            findings.get(t.source_id) if t.source_type == 'finding' else None
        state = record.status if record is not None else ''
        verifying = t.status == T.DONE and state == AWAITING_VERIFICATION.get(t.source_type, '-')
        out.append(dict(t=t, scope=scope, cat=category(t, actions.get(t.source_id)
                                                       if t.source_type == 'action' else None),
                        record_status=state, verifying=verifying,
                        closed=t.status == T.DONE and not verifying, overdue=T.is_overdue(t),
                        # department-only items open the action itself, not another person's task
                        url=f'/actions/{t.record_id}' if scope == 'department' else f'/tasks/{t.id}'))
    return out


def page():
    u = T.me()
    led = departments()
    if not u or not led:
        abort(403)
    a = request.args
    flt = {k: a.get(k, '') for k in ('cat', 'scope', 'priority', 'due_from', 'due_to', 'status')}
    everything = rows()
    base = [r for r in everything
            if (not flt['cat'] or r['cat'] == flt['cat'])
            and (flt['scope'] in ('', 'all') or r['scope'] == flt['scope'])
            and (not flt['priority'] or r['t'].priority == flt['priority'])
            and (not flt['due_from'] or (r['t'].due_date or '') >= flt['due_from'])
            and (not flt['due_to'] or (r['t'].due_date and r['t'].due_date <= flt['due_to']))]
    status = flt['status'] if flt['status'] in TESTS else 'open'
    counts = {key: sum(1 for r in base if test(r)) for key, _, test in STATUSES}
    shown = sorted([r for r in base if TESTS[status](r)], key=lambda r: (r['t'].due_date or '9999', r['t'].id))
    overview = [dict(key=key, label=label,
                     **{s: sum(1 for r in everything if r['cat'] == key and TESTS[s](r))
                        for s in ('open', 'pending', 'submitted', 'returned', 'overdue', 'verification', 'closed')})
                for key, label in CATEGORIES]
    live = [r for r in everything if not r['closed']]
    soon = (date.today() + timedelta(days=14)).isoformat()
    panels = [
        ('Recently assigned', sorted(live, key=lambda r: (r['t'].assigned_date or '', r['t'].id), reverse=True)),
        ('Recent responses', sorted([r for r in everything if r['t'].submitted_at],
                                    key=lambda r: r['t'].submitted_at, reverse=True)),
        ('Returned for revision', [r for r in live if r['t'].status == T.RETURNED]),
        ('Deadlines in the next 14 days', sorted(
            [r for r in live if r['t'].status != T.PENDING and r['t'].due_date
             and T.today() <= r['t'].due_date <= soon], key=lambda r: r['t'].due_date)),
    ]
    keep = {k: v for k, v in flt.items() if v and k != 'status'}
    return render_template(
        'portal/manager_portal.html', rows=shown, counts=counts, statuses=STATUSES, status=status, flt=flt,
        keep=keep, overview=overview, panels=[(title, items[:5]) for title, items in panels],
        categories=CATEGORIES, scopes=SCOPES, days_left=T.days_left, is_overdue=T.is_overdue,
        users={x.id: x for x in User.query.all()}, depts={d.id: d.name for d in Department.query.all()},
        my_departments=sorted(d.name for d in Department.query.filter(Department.id.in_(led)).all()),
        notices=AuditNotification.query.filter_by(user_id=u.id, is_read=False)
        .order_by(AuditNotification.id.desc()).limit(8).all())


def init_app(app, require_login):
    app.add_url_rule('/manager-portal', 'manager_portal', require_login(page))
    app.jinja_env.globals['manager_portal'] = is_manager
