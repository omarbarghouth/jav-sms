"""Safety Reports Register: one read-only list of every safety report.

Rows come from the workflow record (hazard_reports). ASR / Voluntary / Confidential reports
that were never registered are listed from their own table. Nothing here writes.
"""
from datetime import date

from flask import render_template, request, session

import rbac
import report_workflow as wf
from models import ASRReport, ConfidentialReport, Department, HazardReport, User, VoluntaryReport

PER_PAGE = 25
TYPES = ['Hazard Report', 'ASR', 'Voluntary', 'Confidential', 'Technical Log']
TAB_TYPE = {'hazard': 'Hazard Report', 'asr': 'ASR', 'voluntary': 'Voluntary', 'confidential': 'Confidential'}
VIEWS = [('', 'All Reports'), ('review', 'Awaiting Safety Review'), ('response', 'Awaiting Department Response'),
         ('assessment', 'Under Assessment'), ('progress', 'Actions in Progress'),
         ('verify', 'Pending Verification'), ('closure', 'Awaiting Closure'), ('closed', 'Closed')]
RA_OPTIONS = ['Not decided', 'Not required', 'Required, not started', 'In progress', 'Completed']
NOT_STARTED = ('Open', 'Overdue')       # action statuses: assigned, the department has not started
SORTS = {'submitted': 'Submitted', 'id': 'Report ID', 'type': 'Type', 'title': 'Title', 'department': 'Department',
         'reporter': 'Reporter', 'location': 'Location', 'assigned': 'Assigned to', 'status': 'Status'}
FILTERS = [('q', 'Search'), ('type', 'Type'), ('dept', 'Department'), ('status', 'Status'), ('severity', 'Severity'),
           ('assignee', 'Assigned to'), ('date_from', 'From'), ('date_to', 'To'), ('ra', 'Risk assessment'),
           ('assigned', 'Assignment'), ('overdue', 'Overdue')]
PROTECTED = 'Protected'


def _short(text, size=90):
    text = ' '.join((text or '').split())
    return text if len(text) <= size else text[:size - 1].rstrip() + '…'


def _title(kind, rec, original):
    """An existing field, never new content. Confidential text is never used."""
    if kind == 'Confidential':
        category = getattr(original, 'report_type', None)
        return f'Confidential report: {category}' if category else 'Confidential report'
    text = (getattr(rec, 'generic_hazard', None) or getattr(rec, 'occurrence_type', None) or '').strip()
    if text.startswith(kind + ': '):        # registered copies are stored as "Voluntary: <description>"
        text = text[len(kind) + 2:]
    return _short(text or getattr(rec, 'description', None) or getattr(rec, 'event_description', None)) or 'No title'


def _submitted(rec):
    created = getattr(rec, 'created_at', None)
    return created.date().isoformat() if created else (rec.date or '')


def _overdue(action):
    if action.status == 'Overdue':
        return True
    return action.status in ('Open', 'In Progress') and bool(action.due_date) and action.due_date < date.today().isoformat()


def _row(r):
    """A report that has a workflow record."""
    kind = r.report_type or 'Hazard Report'
    original = wf.original(r)
    actions = wf.actions(r)
    open_actions = [a for a in actions if a.status != 'Closed']
    names = []
    for a in (open_actions or actions):
        name = (a.sag_member or a.owner or '').strip()
        if name and name not in names:
            names.append(name)
    status = wf.state(r)['status']
    required, ra = wf.ra_required(r), wf.assessment(r)
    if required is None:
        ra_status = 'Not decided'
    elif not required:
        ra_status = 'Not required'
    elif ra is None:
        ra_status = 'Required, not started'
    else:
        ra_status = 'Completed' if ra.status in wf.RA_COMPLETE else 'In progress'

    if status in ('Submitted', 'Under Review'):
        view = 'review'
    elif status in ('Risk Assessment Open', 'Investigation Open'):
        view = 'assessment'
    elif status == 'Assigned':
        view = 'response' if all(a.status in NOT_STARTED for a in open_actions) else 'progress'
    else:
        view = {'Mitigation In Progress': 'verify', 'Awaiting Closure': 'closure'}.get(status, 'closed')

    # Only a hazard or ASR reporter states a severity; other channels store a fixed default.
    severity = ''
    if kind == 'ASR':
        severity = getattr(original, 'severity', None) or ''
    elif kind not in ('Voluntary', 'Confidential'):
        severity = r.reporter_severity or ''

    protected = kind == 'Confidential' or bool(getattr(original, 'is_confidential', False))
    ref = getattr(original, 'ref_number', None) or (original.id if isinstance(original, ASRReport) else '')
    extra = [r.description, getattr(original, 'flight_no', None)] if kind != 'Confidential' else []
    return dict(
        id=r.id, ref=ref or '', type=kind, title=_title(kind, r, original),
        dept_id=r.department_id, department=r.department.name if r.department else '',
        reporter=PROTECTED if protected else (r.reporter or 'Anonymous'), protected=protected,
        location=r.location or '', submitted=_submitted(r), severity=severity,
        assignees=names, assigned=', '.join(names),
        status=status, status_label=wf.label(status), badge=wf.badge(status),
        ra=ra_status, overdue=any(_overdue(a) for a in open_actions), view=view,
        extra=' '.join(x for x in extra if x), record=r, original=original,
        url=f'/hazard-reports/{r.id}')


def _unregistered_row(kind, o):
    """An original report with no workflow record yet (older data)."""
    status = 'Submitted' if kind == 'ASR' else (o.status or 'Submitted')
    protected = kind == 'Confidential' or bool(getattr(o, 'is_confidential', False))
    department = getattr(o, 'department', None)
    ref = o.id if kind == 'ASR' else (o.ref_number or str(o.id))
    reporter = o.captain if kind == 'ASR' else getattr(o, 'reporter_name', None)
    return dict(
        id=ref, ref='', type=kind, title=_title(kind, o, o),
        dept_id=getattr(o, 'department_id', None), department=department.name if department else '',
        reporter=PROTECTED if protected else (reporter or 'Anonymous'), protected=protected,
        location=(f'{o.route_from or "?"}-{o.route_to or "?"}' if kind == 'ASR' else (o.location or '')),
        submitted=_submitted(o), severity=(o.severity or '') if kind == 'ASR' else '',
        assignees=[], assigned='', status=status, status_label=wf.label(status), badge=wf.badge(status),
        ra='Not decided', overdue=False, view='closed' if status in ('Closed', 'Rejected') else 'review',
        extra='', record=None, original=o, url=f'/asr/{o.id}' if kind == 'ASR' else '')


def _rows():
    rows = [_row(r) for r in HazardReport.query.all()]
    for kind, model in (('ASR', ASRReport), ('Voluntary', VoluntaryReport), ('Confidential', ConfidentialReport)):
        rows += [_unregistered_row(kind, o) for o in model.query.all() if wf.copy_of(o) is None]
    if session.get('admin_logged_in') and not rbac.has('records.all_departments'):
        me = User.query.filter_by(username=session.get('admin_user')).first()
        mine = rbac.managed_departments(me) if me else []
        rows = [x for x in rows if x['dept_id'] in mine]
    return rows


def _delete_url(row):
    """The same delete route the earlier tables used for this kind of report."""
    o = row['original']
    if o is None:
        return f'/delete/hazard-report/{row["record"].id}'
    if isinstance(o, ASRReport):
        return f'/delete/asr/{o.id}'
    kind = 'voluntary' if isinstance(o, VoluntaryReport) else 'confidential'
    return f'/admin/reports/{kind}/{o.id}/delete'


def _matches(row, f):
    if f['q']:
        # a protected reporter is never searchable
        hay = [row['id'], row['ref'], row['title'], row['location'], row['extra'],
               '' if row['protected'] else row['reporter']]
        if f['q'].lower() not in ' '.join(hay).lower():
            return False
    return ((not f['type'] or row['type'] == f['type'])
            and (not f['dept'] or str(row['dept_id']) == f['dept'])
            and (not f['status'] or row['status_label'] == f['status'])
            and (not f['severity'] or row['severity'] == f['severity'])
            and (not f['assignee'] or f['assignee'] in row['assignees'])
            and (not f['date_from'] or row['submitted'] >= f['date_from'])
            and (not f['date_to'] or (row['submitted'] and row['submitted'] <= f['date_to']))
            and (not f['ra'] or row['ra'] == f['ra'])
            and (not f['assigned'] or bool(row['assignees']) == (f['assigned'] == 'yes'))
            and (not f['overdue'] or row['overdue'] == (f['overdue'] == 'yes')))


def page(tab):
    f = {key: request.args.get(key, '').strip() for key, _ in FILTERS}
    f['type'] = f['type'] or TAB_TYPE.get(tab, '')
    view = request.args.get('view', '')
    sort = request.args.get('sort', 'submitted')
    sort = sort if sort in SORTS else 'submitted'
    direction = request.args.get('dir') or ('desc' if sort == 'submitted' else 'asc')

    everything = _rows()
    filtered = [x for x in everything if _matches(x, f)]
    view_counts = {key: sum(1 for x in filtered if not key or x['view'] == key) for key, _ in VIEWS}
    found = [x for x in filtered if not view or x['view'] == view]
    field = {'status': 'status_label'}.get(sort, sort)
    found.sort(key=lambda x: (x['submitted'], x['id']), reverse=True)
    if sort != 'submitted' or direction != 'desc':
        found.sort(key=lambda x: str(x[field]).lower(), reverse=direction == 'desc')

    pages = max(1, -(-len(found) // PER_PAGE))
    number = min(max(request.args.get('page', 1, type=int), 1), pages)
    rows = found[(number - 1) * PER_PAGE:number * PER_PAGE]
    for x in rows:
        x['delete_url'] = _delete_url(x)

    current = {k: v for k, v in f.items() if v}
    if view:
        current['view'] = view
    if sort != 'submitted' or direction != 'desc':
        current.update(sort=sort, dir=direction)

    def url(**changes):
        from urllib.parse import urlencode
        args = dict(current, tab='all')
        args.update(changes)
        return '/admin/safety-reports?' + urlencode({k: v for k, v in args.items() if v not in ('', None)})

    departments = Department.query.order_by(Department.name).all()
    shown = {'dept': {str(d.id): d.name for d in departments},
             'assigned': {'yes': 'Assigned', 'no': 'Unassigned'},
             'overdue': {'yes': 'Overdue', 'no': 'Not overdue'}}
    chips = [(label, shown.get(k, {}).get(f[k], f[k]), url(**{k: ''})) for k, label in FILTERS if f[k]]
    tab_counts = {key: sum(1 for x in everything if x['type'] == kind) for key, kind in TAB_TYPE.items()}
    tab_counts['all'] = len(everything)

    return render_template(
        'admin/report_register.html', rows=rows, found=len(found), total=len(everything),
        first=(number - 1) * PER_PAGE + 1 if found else 0, last=(number - 1) * PER_PAGE + len(rows),
        number=number, pages=pages, url=url, f=f, view=view, views=VIEWS, view_counts=view_counts,
        sort=sort, direction=direction, sorts=SORTS, chips=chips, departments=departments,
        types=TYPES + sorted({x['type'] for x in everything} - set(TYPES)),
        statuses=sorted({x['status_label'] for x in everything}),
        severities=sorted({x['severity'] for x in everything if x['severity']}),
        assignees=sorted({n for x in everything for n in x['assignees']}),
        ra_options=RA_OPTIONS, tab=tab, tab_counts=tab_counts)
