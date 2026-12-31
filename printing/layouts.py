"""The hazard report, risk assessment, corrective action and integrated reports."""
import io
from datetime import date, datetime

from reportlab.lib.units import mm
from reportlab.platypus import Flowable, PageBreak, Paragraph, Spacer

import ra_assignment
import ra_responsibilities
import report_workflow
import risk_register
from models import db, Action, ActionHistory, ASRReport, Department, HazardReport, InvestigationEvent, TaskEvent
from . import evidence as ev
from . import records
from .components import (CYAN, CTL, INK, MARGIN, NOT_RECORDED, S, SUB, LINE, NIGHT, GOLD, MARK, W, WL,
                         Meta, M, P, Risk, Status, build, clean, contents, d, fields, matrix_block, mono,
                         narrative, new_page, note, section, signoff, subsection, table, title_block, tolerance,
                         landscape_page, _table)

RESTRICTED = 'Restricted: safety sensitive'     # the classification these reports already carried
INTERNAL = 'Internal: safety record'
DONE_ACTION = ('Closed',)


# ── Small helpers ────────────────────────────────────────────────────────────

def stamp():
    return datetime.utcnow().strftime('%d %b %Y, %H:%M UTC')


def when(value):
    """(datetime, has a time) from a stored date or date-time, or None."""
    if not value:
        return None
    if isinstance(value, datetime):
        return value, True
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time()), False
    for fmt, has in (('%Y-%m-%d %H:%M:%S', True), ('%Y-%m-%d %H:%M', True), ('%Y-%m-%dT%H:%M', True),
                     ('%Y-%m-%d', False)):
        try:
            return datetime.strptime(str(value).strip()[:19], fmt), has
        except ValueError:
            pass
    return None


def department(rec):
    dep = getattr(rec, 'department', None)
    if dep is None and getattr(rec, 'department_id', None):
        dep = db.session.get(Department, rec.department_id)
    return dep.name if dep else NOT_RECORDED


def manager_of(act):
    return (act.sag_member or act.owner or '').strip()


def action_status(act):
    s = act.status or 'Open'
    due = when(act.due_date)
    if s not in DONE_ACTION and due and due[0].date() < date.today():
        return f'{s}, overdue'
    return s


def worst(codes):
    """The highest risk index of a set, by the application's own tolerance."""
    order = {'INTOLERABLE': 2, 'TOLERABLE': 1, 'ACCEPTABLE': 0}
    codes = [c for c in codes if c]
    return max(codes, key=lambda c: (order[tolerance(c)], c[0], -ord(c[-1])), default='')


def chain_worst(c):
    ra = c.assessment
    initial = [r.risk_index_initial for r in ra.rows] if ra else []
    residual = [r.risk_index_residual for r in ra.rows] if ra else []
    initial = initial or [r.initial_risk_index for r in c.risks]
    residual = residual or [r.residual_risk_index for r in c.risks]
    return worst(initial), worst(residual)


def action_reviews(act):
    """Every recorded review decision on the action's tasks, oldest first."""
    out = []
    for t in records.tasks_for_action(act):
        out += [e for e in records.decisions(t, act.id) if e.event in ('Accepted', 'Returned')]
    return sorted(out, key=lambda e: (e.at, e.id))


def action_rounds(act):
    """Submissions and what the reviewer decided about each."""
    rounds = []
    for t in records.tasks_for_action(act):
        open_ = None
        for e in records.decisions(t, act.id):
            if e.event == 'Submitted':
                open_ = dict(submitted=e, decision=None)
                rounds.append(open_)
            elif e.event in ('Accepted', 'Returned') and open_:
                open_['decision'], open_ = e, None
    return sorted(rounds, key=lambda r: r['submitted'].at)


def action_history(act):
    """[(when, has time, event, by, note)] from the action record and its tasks."""
    out = []
    for h in ActionHistory.query.filter_by(action_id=act.id).order_by(ActionHistory.changed_at).all():
        if h.from_status != h.to_status:
            what = f'{h.from_status or "New"} to {h.to_status}'
        else:
            what = f'{(h.field_changed or "record").replace("_", " ")} updated'
        out.append((h.changed_at, True, what, h.changed_by or NOT_RECORDED, h.notes or ''))
    for t in records.tasks_for_action(act):
        for e in TaskEvent.query.filter_by(task_id=t.id).order_by(TaskEvent.at, TaskEvent.id).all():
            if t.source_type == 'ra' and e.event in ('Evidence uploaded', 'Measure approved', 'Measure returned') and not (e.detail or '').startswith(f'{act.id}:'):
                continue
            label = 'Assessment assignment' if t.source_type == 'ra' else 'Task'
            out.append((e.at, True, f'{label}: {e.event}', e.by or NOT_RECORDED, e.detail or ''))
    return sorted(out, key=lambda x: x[0] or datetime.min)


def history_table(rows, caption, width=W):
    return table(['Date and time', 'Event', 'By', 'Note'],
                 [[d(at, has), what, by, n or '—'] for at, has, what, by, n in rows],
                 [20, 28, 18, 34], caption=caption, width=width, empty='No history is recorded.')


def evidence_table(items, caption, with_record=False, width=W):
    heads = ['ID', 'File name'] + (['Related record'] if with_record else []) + ['Uploaded by', 'Uploaded',
                                                                              'Verification']
    rows = []
    for i in items:
        name = M(f'<b>{clean(i.name)}</b>' + (f'<br/><font color="#B3231A">{clean(i.problem)}</font>'
                                             if i.problem else ''))
        row = [mono(i.number), name]
        if with_record:
            row.append(mono(', '.join(map(str, i.related))))
        rows.append(row + [i.uploaded_by or NOT_RECORDED, d(i.uploaded_at) or NOT_RECORDED, Status(i.verification)])
    widths = [8, 30, 18, 15, 13, 17] if with_record else [8, 38, 18, 15, 19]
    return table(heads, rows, widths, caption=caption, width=width, empty='No files are attached.')


def closure_state(c):
    """Whether the hazard is closed, and by whom, from the records only."""
    entries = records.register_entries(c.risks)
    register_closed = bool(c.risks) and all(entries[r.id] and entries[r.id].closure_status == 'Closed' for r in c.risks)
    hazard_closed = bool(c.hazard) and (c.hazard.status or '').lower() == 'closed'
    open_items = []
    open_actions = [a.id for a in c.actions if (a.status or '') not in DONE_ACTION]
    if open_actions:
        open_items.append(f'Actions not closed: {", ".join(open_actions)}')
    if not register_closed:
        open_items.append('Not closed in the risk register' if c.risks else 'No risk record')
    closers = [(e.closed_by, e.closure_date, e.closure_comments, r) for r in c.risks
               for e in [entries[r.id]] if e and e.closure_status == 'Closed']
    return dict(closed=register_closed or hazard_closed, register=register_closed, hazard=hazard_closed,
                open=open_items, closers=closers, entries=entries)


def withheld(c, *kinds):
    """True when a record of these kinds exists but this person may not see it."""
    return any(kind in kinds for kind, _ in c.hidden)


def closure_unknown(c):
    return withheld(c, 'Hazard', 'Risk', 'Action')


POSITION = {
    'INTOLERABLE': 'Residual risk is rated intolerable. It needs further mitigation before it can be accepted.',
    'TOLERABLE': 'Residual risk is rated tolerable. It needs management acceptance and continued monitoring.',
    'ACCEPTABLE': 'Residual risk is rated acceptable.',
}


def outstanding(c, items):
    """What still has to happen before the hazard can be closed: (what, who, by when)."""
    out = []
    ra = c.assessment
    if ra is None and not withheld(c, 'Risk assessment'):
        out.append(('Carry out the risk assessment', 'Safety Department', ''))
    if ra is not None:
        a = ra_assignment.lead_of(ra.id)
        if a and a.manager_id:
            t, name = ra_assignment.task_of(a), ra_assignment.manager_name(ra.id)
            status = t.status if t else 'Assigned'
            if status in ('Assigned', 'In Progress'):
                out.append(('Responsible Manager to complete the measures and submit them for review', name, a.due_date))
            elif status == 'Pending Review':
                out.append(('Safety review of the submitted measures', 'Safety Manager', ''))
            elif status == 'Returned':
                out.append((f'Amend and resubmit. Reviewer: {t.review_comments or "no comment"}', name, a.due_date))
        elif c.actions and any(not manager_of(x) for x in c.actions):
            out.append(('Assign a Responsible Manager to the assessment', 'Safety Manager', ''))
        for r in ra.rows:
            if not r.risk_index_residual:
                out.append((f'Assess the residual risk of hazard {r.seq_num}', ra.responsible_name, ''))
            elif tolerance(r.risk_index_residual) == 'INTOLERABLE':
                out.append((f'Reduce or formally accept the intolerable residual risk of hazard {r.seq_num}',
                            'Accountable Executive', ''))
        if not ra.reviewed_by_name or not ra.approved_by_name:
            out.append(('Record who reviewed and who approved the risk assessment', 'Safety Manager', ''))
    for act in c.actions:
        proof = any(act.id in i.related for i in items)
        if act.status != 'Closed':
            what = 'Verify effectiveness and close' if act.status == 'Effectiveness Verification' else 'Complete and close'
            out.append((f'{what} {act.id}', manager_of(act) or 'Not assigned', act.due_date))
            if not act.due_date:
                out.append((f'Set a due date on {act.id}', 'Safety Manager', ''))
        if not proof:
            out.append((f'Attach evidence of implementation to {act.id}', manager_of(act) or 'Not assigned',
                        act.due_date))
        if act.status == 'Closed' and not act.effectiveness:
            out.append((f'Check the effectiveness of {act.id}', 'Safety Manager', ''))
    if c.risks and not closure_state(c)['register']:
        out.append(('Close the risk in the risk register once the above is done', 'Safety Manager', ''))
    return out


def safety_summary(c, items, fields_too=True):
    """The position of the hazard in one place, from the records only."""
    ra, state = c.assessment, closure_state(c)
    initial, residual = chain_worst(c)
    out = []
    if fields_too:
        a = ra_assignment.lead_of(ra.id) if ra is not None else None
        names = sorted({manager_of(x) for x in c.actions if manager_of(x)})
        manager = ra_assignment.manager_name(ra.id) if a and a.manager_id else ', '.join(names)
        open_ = [x for x in c.actions if x.status != 'Closed']
        late = sum(1 for x in open_ if action_status(x).endswith('overdue'))
        decisions = sorted((e for x in c.actions for e in action_reviews(x)), key=lambda e: (e.at, e.id))
        hidden = records.NO_ACCESS
        out.append(fields([
            ('Risk before controls', Risk(initial)), ('Risk after controls', Risk(residual)),
            ('Responsible manager', manager or (hidden if withheld(c, 'Action') else 'Not assigned')),
            ('Target date', d(a.due_date) if a and a.manager_id else ''),
            ('Actions', hidden if withheld(c, 'Action') and not c.actions else
             f'{len(c.actions) - len(open_)} closed, {len(open_)} open, {late} overdue'),
            ('Evidence files', str(len(items))),
            ('Last review decision', f'{decisions[-1].event} {d(decisions[-1].at)}, {decisions[-1].by}'
             if decisions else 'No decision yet'),
            ('Closure', Status('No access' if closure_unknown(c) else 'Closed' if state['closed'] else 'Open', 'value'))]))
    position = POSITION.get(tolerance(residual)) if residual else 'Residual risk has not been assessed.'
    if not (residual == '' and withheld(c, 'Risk assessment', 'Risk')):
        out.append(note(f'<b>Safety position.</b> {position}',
                        'red' if residual and tolerance(residual) == 'INTOLERABLE' else 'plain'))
    todo = [] if state['closed'] and not state['open'] else outstanding(c, items)
    out += table(['No.', 'What is outstanding', 'Who', 'By when'],
                 [[str(n), what, who or NOT_RECORDED,
                   Status(f'{d(due)}, overdue' if when(due) and when(due)[0].date() < date.today() else d(due))
                   if due else '—'] for n, (what, who, due) in enumerate(todo, 1)],
                 [6, 56, 22, 16], caption='Outstanding before closure',
                 empty='Nothing is outstanding on the records shown.')
    if c.hidden:
        out.append(note('Some linked records are not included because you may not open them, so this summary and '
                        'list are not complete.', 'warn'))
    return out


# ── Hazard report ────────────────────────────────────────────────────────────

def report_fields(r):
    """Fields and narrative rows of a hazard report or an air safety report."""
    if isinstance(r, ASRReport):
        copy = report_workflow.copy_of(r)
        status = report_workflow.label(copy.status if copy else 'Submitted')
        route = ' to '.join(x for x in (r.route_from, r.route_to) if x)
        grid = [('Report reference', mono(r.id)), ('Submitted', d(r.created_at, True)),
                ('Status', Status(status, 'value')), ('Occurrence type', r.occurrence_type),
                ('Captain', r.captain), ('Co-pilot', r.copilot), ('Flight', r.flight_no), ('Event date', d(r.date)),
                ('UTC time', r.time_utc), ('Local time', r.time_local), ('Route', route), ('Diverted to', r.diverted_to),
                ('Aircraft type', r.aircraft_type), ('Registration', r.registration), ('Flight phase', r.flight_phase),
                ('Altitude (ft)', r.altitude_ft), ('Passengers', r.pax), ('Crew', r.crew), ('Runway', r.runway),
                ('Runway state', r.runway_state), ('Squawk', r.squawk), ('Wind', r.weather_wind),
                ('Visibility / RVR', r.weather_vis_rvr), ('Clouds', r.weather_clouds),
                ('Temperature (C)', r.weather_temp_c), ('QNH', r.weather_qnh), ('Severity', r.severity),
                ('Likelihood', r.likelihood), ('Risk index', Risk(r.risk_index)),
                ('Hazard', mono(r.hazard_id) if r.hazard_id else 'None')]
        grid = [(k, '' if v is None else v if not isinstance(v, int) else str(v)) for k, v in grid]
        text = [('What happened', r.event_description), ('Action taken', r.action_taken)]
        return grid, text
    grid = [('Report reference', mono(r.id)), ('Submitted', d(r.created_at, True)),
            ('Status', Status(r.status or 'New', 'value')), ('Department', department(r)),
            ('Reporter', r.reporter), ('Event date', d(r.date)), ('Location', r.location),
            ('Classification', r.classification), ('Reporter severity', r.reporter_severity),
            ('Authority notification', 'Required' if r.requires_caa_notification else 'Not required'),
            ('Hazard', mono(r.hazard_id) if r.hazard_id else 'None'), ('Report type', r.report_type)]
    text = [('Generic hazard', r.generic_hazard), ('Description', r.description),
            ('Possible consequences', r.consequences), ('Immediate action', r.immediate_action),
            ('Suggested mitigation', r.suggested_mitigation)]
    return grid, text


def first_assessment(r):
    return fields([('Triage severity', r.triage_severity), ('Triaged by', r.triage_by),
                   ('Triaged on', d(r.triage_at, True)), ('Initial risk index', Risk(r.risk_index)),
                   ('Acknowledged', d(r.acknowledged_at, True)), ('Acknowledged by', r.acknowledged_by),
                   ('Acknowledgement due', d(r.acknowledgment_due)),
                   ('Authority notified', d(r.caa_notified_at, True) if r.requires_caa_notification
                    else 'Not required')])


def report_activity(r):
    out = [(r.created_at, True, r.id, 'Report submitted', getattr(r, 'reporter', None)
            or getattr(r, 'captain', None) or NOT_RECORDED)]
    if getattr(r, 'acknowledged_at', None):
        out.append((r.acknowledged_at, True, r.id, 'Report acknowledged', r.acknowledged_by or NOT_RECORDED))
    if getattr(r, 'triage_at', None):
        out.append((r.triage_at, True, r.id, 'Report triaged', r.triage_by or NOT_RECORDED))
    return [e for e in out if e[0]]


def hazard_report(rep, user):
    c = records.chain(report=rep)
    items = ev.collect(actions=c.actions, assessments=c.assessments, reports=[rep], risks=c.risks)
    meta = Meta(rep.id, 'Hazard report', department(rep), RESTRICTED, stamp(), user)
    grid, text = report_fields(rep)
    story = [title_block('Hazard report', rep.generic_hazard or rep.classification or 'Hazard report',
                         rep.status or 'New'),
             fields(grid[1:10]), subsection('', 'Safety summary')]
    story += safety_summary(c, items) + [section(1, 'What happened')]
    story += [narrative(k, v) for k, v in text]
    story += [section(2, 'First safety assessment'), first_assessment(rep), section(3, 'What happens next')]
    story += table(['Step', 'Responsible', 'Due', 'Status'],
                   [[a.description, manager_of(a) or NOT_RECORDED, d(a.due_date) or NOT_RECORDED,
                     Status(action_status(a))] for a in c.actions], [48, 22, 14, 16],
                   empty='Actions are not included: no access.' if withheld(c, 'Action') else 'No action has been raised.')
    related = []
    if c.hazard:
        related.append([mono(c.hazard.id), 'Hazard opened from this report', Status(c.hazard.status or 'Open')])
    if c.assessment:
        related.append([mono(c.assessment.control_number or c.assessment.id), 'Risk assessment',
                        Status(c.assessment.status or 'Draft')])
    related += [[mono(r.id), 'Other report of the same hazard', Status(r.status or 'New')]
                for r in c.reports if r.id != rep.id]
    related += [[mono(a.id), a.description, Status(action_status(a))] for a in c.actions]
    related += [[mono(i.id), f'Investigation: {i.title or ""}', Status(i.status or 'Open')] for i in c.investigations]
    related += [[mono(ref), kind, records.NO_ACCESS] for kind, ref in c.hidden]
    story += [section(4, 'Related records')]
    story += table(['Reference', 'Record', 'Status'], related, [24, 56, 20], empty='No record is linked yet.')
    story += evidence_table(items, 'Files', with_record=True)
    activity = report_activity(rep)
    if c.hazard and c.hazard.created_at:
        activity.append((c.hazard.created_at, True, c.hazard.id, 'Hazard opened', NOT_RECORDED))
    story += table(['Date and time', 'Record', 'Event', 'By'],
                   [[d(at, has), mono(ref), what, by] for at, has, ref, what, by in
                    sorted(activity, key=lambda x: x[0])], [22, 20, 38, 20], caption='Activity')
    story += [subsection('', 'Sign-off'),
              signoff([('Hazard owner', c.hazard.owner if c.hazard else '', ''), ('Safety review', '', 'Safety Manager'),
                       ('Accountable Executive', '', 'Accountable Executive')])]
    return build(meta, story)


def air_safety_report(asr, user):
    c = records.chain(report=asr)
    items = ev.collect(actions=c.actions, assessments=c.assessments, reports=c.reports, risks=c.risks)
    dep = department(c.hazard) if c.hazard else 'Not recorded'
    grid, text = report_fields(asr)
    story = [title_block('Air safety report', asr.occurrence_type or 'Air safety report'), fields(grid),
             section(1, 'What happened')]
    story += [narrative(k, v) for k, v in text]
    story += [section(2, 'Safety follow-up')]
    story += table(['Action', 'Responsible', 'Due', 'Status'],
                   [[a.description, manager_of(a) or NOT_RECORDED, d(a.due_date) or NOT_RECORDED,
                     Status(action_status(a))] for a in c.actions], [48, 22, 14, 16],
                   empty='Actions are not included: no access.' if withheld(c, 'Action') else 'No action has been raised.')
    story += evidence_table(items, 'Files', with_record=True)
    story += [subsection('', 'Sign-off'), signoff([('Captain', asr.captain or '', ''), ('Safety review', '', 'Safety Manager'),
                                                   ('Accountable Executive', '', 'Accountable Executive')])]
    return build(Meta(asr.id, 'Air safety report', dep, RESTRICTED, stamp(), user), story)


def investigation(inv, user):
    found = Action.query.filter_by(linked_ref_id=inv.id).order_by(Action.created_at).all()
    actions = [a for a in found if records.may_open(a)]
    items = ev.collect(actions=actions)
    status = inv.status or 'Open'
    story = [title_block('Safety investigation report', inv.title or 'Safety investigation', status),
             fields([('Reference', mono(inv.id)), ('Classification', inv.classification),
                     ('Stage', inv.lifecycle_stage), ('Department', department(inv)),
                     ('Investigator', inv.investigator), ('Date of occurrence', d(inv.date_of_occurrence)),
                     ('Location', inv.location), ('Occurrence category', inv.occurrence_category),
                     ('Aircraft type', inv.aircraft_type), ('Registration', inv.aircraft_reg),
                     ('Flight phase', inv.phase_of_flight), ('Target close date', d(inv.target_close_date)),
                     ('Linked report', mono(inv.linked_report_id) if inv.linked_report_id else 'None'),
                     ('Hazard', mono(inv.hazard_id) if inv.hazard_id else 'None'),
                     ('Authority notified', 'Yes' if inv.authority_notified else 'No'),
                     ('Notification reference', inv.notification_ref)]),
             section(1, 'What happened'), narrative('Description', inv.description),
             section(2, 'Analysis')]
    story += [narrative(f'Why {n}', getattr(inv, f'why{n}')) for n in range(1, 6) if getattr(inv, f'why{n}')]
    story += [narrative('Root cause', inv.root_cause)]
    story += [narrative(label, value) for label, value in (
        ('Human factors', inv.human_factors), ('Technical factors', inv.technical_factors),
        ('Organisational factors', inv.organizational_factors), ('Environmental factors', inv.environmental_factors),
        ('Contributing factors', inv.contributing_factors)) if value]
    story += [section(3, 'Findings and recommendations'),
              narrative('Findings', inv.final_findings or inv.findings),
              narrative('Recommendations', inv.recommendations), section(4, 'Corrective actions')]
    story += table(['Reference', 'Action', 'Responsible', 'Due', 'Status'],
                   [[mono(a.id), a.description, manager_of(a) or NOT_RECORDED, d(a.due_date) or NOT_RECORDED,
                     Status(action_status(a))] for a in actions], [20, 36, 18, 12, 14],
                   empty='No action has been assigned.' if len(found) == len(actions) else 'Actions are not included: no access.')
    story += evidence_table(items, 'Files', with_record=True)
    events = InvestigationEvent.query.filter_by(investigation_id=inv.id).order_by(InvestigationEvent.created_at).all()
    story += table(['Date and time', 'Event', 'By', 'Note'],
                   [[d(e.created_at, True), f'Stage: {e.to_stage}' if e.event_type == 'stage_advance'
                     else (e.event_type or '').replace('_', ' ').capitalize(), e.performed_by or NOT_RECORDED, e.note or '—']
                    for e in events], [20, 28, 18, 34], caption='Timeline', empty='No history is recorded.')
    if status == 'Closed':
        story += [fields([('Closed on', d(inv.closed_date)), ('Closed by', inv.closed_by)])]
    story += [subsection('', 'Sign-off'),
              signoff([('Investigator', inv.investigator or '', ''), ('Safety review', '', 'Safety Manager'),
                       ('Accountable Executive', '', 'Accountable Executive')])]
    return build(Meta(inv.id, 'Safety investigation report', department(inv), RESTRICTED, stamp(), user), story)


# ── Risk assessment ──────────────────────────────────────────────────────────

def controls_table(ra):
    rows = []
    for row in ra.rows:
        if row.controls:
            rows += [[str(row.seq_num), x.category, x.description, x.evidence or '—',
                      Status(x.effectiveness)] for x in row.controls]
        elif row.current_defenses:
            rows.append([str(row.seq_num), '—', row.current_defenses, '—', Status('')])
    return table(['No.', 'Category', 'Control', 'Evidence', 'Effectiveness'], rows, [6, 16, 42, 18, 18],
                 empty='No existing control is recorded.')


def matrix_items(ra):
    return [(row.seq_num, row.generic_hazard, row.risk_index_initial, row.risk_index_residual) for row in ra.rows]


def approval_block(ra, c):
    def step(label, name, position, when_=''):
        status = f'Recorded {d(when_)}' if when_ else 'Name recorded, date not recorded'
        return [label, name or NOT_RECORDED, position or NOT_RECORDED, Status(status if name else 'Not recorded')]

    rows = [step('Prepared', ra.prepared_by_name, ra.prepared_by_position),
            step('Reviewed', ra.reviewed_by_name, ra.reviewed_by_position),
            step('Approved', ra.approved_by_name, ra.approved_by_position),
            step('Management acceptance', ra.management_acceptance, '', ra.acceptance_date)]
    out = table(['Step', 'Name', 'Position', 'Status'], rows, [24, 26, 26, 24])
    if c.acceptances:
        out += table(['Reference', 'Risk', 'Safety review', 'Executive decision', 'Status'],
                     [[mono(a.ref_number or a.id), Risk(a.risk_index),
                       f'{a.safety_mgr_by or NOT_RECORDED}, {d(a.safety_mgr_date) or "date not recorded"}',
                       f'{a.ae_decision or "No decision"}: {a.ae_decision_by or NOT_RECORDED}, '
                       f'{d(a.ae_decision_date) or "date not recorded"}', Status(a.status)]
                      for a in c.acceptances], [18, 14, 24, 28, 16], caption='Risk acceptance')
    revisions = risk_register._lineage(ra)[::-1]
    out += table(['Revision', 'Date', 'Reason', 'Reference'],
                 [[str(r.revision if r.revision is not None else i), d(r.assessment_date) or NOT_RECORDED,
                   r.reasons or ('First issue' if i == 0 else NOT_RECORDED), mono(r.control_number or r.id)]
                  for i, r in enumerate(revisions)], [10, 16, 50, 24], caption='Revision history')
    return out


def assignment_block(ra, c):
    """The assignment as it stands: what has happened, and what the manager has entered for each measure."""
    a = ra_assignment.lead_of(ra.id)
    if not a or not a.manager_id:
        return []
    t = ra_assignment.task_of(a)
    name, status = ra_assignment.manager_name(ra.id), t.status if t else 'Assigned'
    due = d(a.due_date) or 'no date set'
    late = status != 'Completed' and when(a.due_date) and when(a.due_date)[0].date() < date.today()
    state = {
        'Assigned': f'Assigned to {name}. Work has not been started. Submission is due {due}.',
        'In Progress': f'Work is under way. Not yet submitted for safety review. Submission is due {due}.',
        'Pending Review': f'Submitted {d(t.submitted_at, True)} by {t.submitted_by}. Waiting for safety review.'
        if t else '',
        'Returned': f'Returned {d(t.reviewed_at, True)} by {t.reviewed_by}. Waiting for resubmission.' if t else '',
        'Completed': f'Accepted {d(t.reviewed_at, True)} by {t.reviewed_by}.' if t else '',
    }.get(status, status)
    pairs = [('Responsible manager', name), ('Assigned by', a.assigned_by), ('Due date', d(a.due_date)),
             ('Status', Status(status + (', overdue' if late else ''), 'value'))]
    if t and t.submitted_at:
        pairs += [('Submitted', d(t.submitted_at, True)), ('Submitted by', t.submitted_by)]
    if t and t.reviewed_at:
        pairs += [('Reviewed by', t.reviewed_by), ('Reviewed on', d(t.reviewed_at, True))]
    out = [subsection('', 'Responsible Manager for this assessment'), fields(pairs),
           note(clean(state), 'warn' if late or status == 'Returned' else 'plain')]
    out += [narrative(label, value) for label, value in
            (('Instructions', a.instructions), ('Implementation comments', t.work_text if t else ''),
             ('Review comments', t.review_comments if t else '')) if value]
    visible = {x.id for x in c.actions}
    rows = []
    for m in ra_assignment.measures(ra):
        act = m['action']
        if act.id not in visible:
            continue
        progress = act.mitigation_status if act.mitigation_status not in (None, '', 'Pending') else 'Not started'
        files = len(m['files'])
        rows.append([str(m['row'].seq_num), mono(act.id), Status(progress),
                     act.corrective_description or 'No comment entered', d(act.implementation_date) or '—',
                     str(files) if files else 'None'])
    out += table(['No.', 'Action', 'Progress', "Manager's comment", 'Implemented', 'Files'], rows,
                 [6, 15, 17, 38, 16, 8], caption='Progress entered for each measure',
                 empty='No measure is linked to an action yet.')
    return out


def responsibility_table(ra, c, width=W):
    visible = {a.id for a in c.actions}
    rows = []
    for x in ra_responsibilities.responsibilities(ra):
        if x['action_id'] and x['action_id'] not in visible:
            rows.append([str(x['seq']), x['mitigation'], records.NO_ACCESS, '—', mono(x['action_id']), '—'])
            continue
        status = x['status']
        due = when(x['due'])
        if x['action_id'] and status not in DONE_ACTION and due and due[0].date() < date.today():
            status += ', overdue'
        rows.append([str(x['seq']), x['mitigation'], x['manager'] or 'Not assigned', d(x['due']) or 'Not set',
                     mono(x['action_id']) if x['action_id'] else 'No action', Status(status or 'No action')])
    return table(['No.', 'Mitigation', 'Responsible manager', 'Due date', 'Action ID', 'Status'], rows,
                 [6, 32, 18, 13, 13, 18], caption='Mitigation responsibilities', width=width,
                 empty='No further mitigation is recorded.')


def worksheet(ra, num, c):
    rows = [[str(r.seq_num), r.type_of_activity, r.generic_hazard, r.specific_components, r.consequences,
             Risk(r.risk_index_initial, word=False), r.current_defenses, r.further_mitigations,
             Risk(r.risk_index_residual, word=False)] for r in ra.rows]
    n = len(rows)
    story = [section(num, 'Assessment worksheet', f'{n} hazard{"s" if n != 1 else ""}', width=WL)]
    story += table(['No.', 'Activity', 'Hazard', 'Specific components', 'Consequences', 'Initial',
                    'Existing controls', 'Further mitigation', 'Residual'], rows,
                   [4, 11, 12, 13, 13, 7, 15, 18, 7], width=WL, empty='No hazard row is recorded.')
    story += responsibility_table(ra, c, width=WL)
    return landscape_page(story)


def assessment(ra, user):
    c = records.chain(assessment=ra)
    meta = Meta(ra.control_number or ra.id, 'Risk assessment', department(ra), RESTRICTED, stamp(), user,
                revision=f'Revision {ra.revision or 0}')
    initial = worst([r.risk_index_initial for r in ra.rows])
    residual = worst([r.risk_index_residual for r in ra.rows])
    mine = records.Chain()
    mine.hazard, mine.actions, mine.risks, mine.acceptances = c.hazard, c.actions, c.risks, c.acceptances
    items = ev.collect(actions=c.actions, assessments=[ra], risks=c.risks)
    story = [title_block('Risk assessment', ra.title or 'Risk assessment', ra.status or 'Draft'),
             fields([('Hazard', mono(ra.hazard_id) if ra.hazard_id else 'None'),
                     ('Assessment date', d(ra.assessment_date)), ('Next review', d(ra.next_review_date)),
                     ('Responsible', ra.responsible_name), ('Assessors', ra.assessors_names),
                     ('Department', department(ra)), ('Before controls', Risk(initial)),
                     ('After controls', Risk(residual))])]
    bad = [str(r.seq_num) for r in ra.rows
           if r.risk_index_residual and tolerance(r.risk_index_residual) == 'INTOLERABLE']
    if bad:
        story.append(note(f'<b>Risk acceptance is needed.</b> The residual risk of hazard {", ".join(bad)} '
                          'is still intolerable.', 'red'))
    story += safety_summary(c, items, fields_too=False)
    story += [section(1, 'Scope'), narrative('Description', ra.general_description), narrative('Reason', ra.reasons),
              section(2, 'Risk position')]
    story += [matrix_block(matrix_items(ra))] if ra.rows else [note('No hazard row is recorded.')]
    story += [section(3, 'Existing controls')] + controls_table(ra)
    story += [section(4, 'Approval')] + approval_block(ra, c) + assignment_block(ra, c)
    reviews = ra.reviews
    if reviews:
        story += table(['Mitigation', 'Effectiveness review', 'Rating', 'Completed', 'By'],
                       [[x.risk_mitigation, x.review_of_effectiveness, Status(x.effectiveness_rating),
                         d(x.date_completed), x.actioner] for x in reviews], [28, 30, 16, 13, 13],
                       caption='Effectiveness reviews')
    story += worksheet(ra, 5, c)
    story += [section(6, 'Evidence')] + evidence_table(items, None, with_record=True)
    if c.hidden:
        story += table(['Reference', 'Record', 'Note'], [[mono(r), k, records.NO_ACCESS] for k, r in c.hidden],
                       [24, 30, 46], caption='Linked records not shown')
    return build(meta, story)


# ── Action ───────────────────────────────────────────────────────────────────

def action_fields(act, hazard_ref):
    tasks = records.tasks_for_action(act)
    first = tasks[0] if tasks else None
    return fields([('Action type', act.action_type), ('Priority', act.priority), ('Source', act.source),
                   ('Linked hazard', hazard_ref), ('Responsible manager', manager_of(act) or 'Not assigned'),
                   ('Assigned by', act.assigned_by or (first.assigned_by if first else '')),
                   ('Assigned', d(first.assigned_date if first else act.created_at)),
                   ('Due date', d(act.due_date)), ('Status', Status(action_status(act), 'value')),
                   ('Department', department(act)), ('Implemented', d(act.implementation_date)),
                   ('Closed', d(act.closed_date))])


def work_done(act):
    out = [narrative(label, value) for label, value in
           (('Mitigation', act.mitigation_description), ('Corrective action', act.corrective_description),
            ('Implementation', act.evidence), ('Follow-up notes', act.follow_up_notes),
            ('Safety notes', act.safety_notes)) if value]
    for t in records.tasks_for_action(act):
        if t.work_text:
            label = 'Assessment assignment comments' if t.source_type == 'ra' else 'Task comments'
            out.append(narrative(label, f'{t.work_text}\n({t.submitted_by or "not yet submitted"}'
                                        f'{", " + d(t.submitted_at, True) if t.submitted_at else ""})'))
    return out or [narrative('Implementation', '')]


def review_table(act):
    rows = [['Review', e.by, d(e.at, True), Status(e.event), e.detail or '—'] for e in action_reviews(act)]
    if act.safety_reviewer or act.safety_review_notes:
        rows.append(['Safety review', act.safety_reviewer or NOT_RECORDED, d(act.safety_review_date),
                     Status('Under Safety Review' if act.status == 'Under Safety Review' else 'Recorded'),
                     act.safety_review_notes or '—'])
    if act.effectiveness or act.verified_by:
        rows.append(['Effectiveness check', act.verified_by or NOT_RECORDED, d(act.verified_date),
                     Status(act.effectiveness or 'Verified'), act.effectiveness_review or '—'])
    if act.rejection_notes:
        rows.append(['Rejection note', NOT_RECORDED, '', Status('Returned'), act.rejection_notes])
    if act.status == 'Closed':
        closing = [h for h in action_history(act) if h[2].endswith(' to Closed')]
        by = closing[-1][3] if closing else (act.closure_by or NOT_RECORDED)
        comment = (closing[-1][4] if closing else '') or f'Closure reason: {NOT_RECORDED.lower()}'
        if act.closure_by and act.closure_by != by:
            comment += f' (name entered as closed by: {act.closure_by})'
        rows.append(['Closure', by, d(act.closed_date), Status('Closed'), comment])
    return table(['Step', 'By', 'Date', 'Result', 'Comments'], rows, [17, 17, 17, 17, 32],
                 empty='No review or closure is recorded yet.')


def corrective_action(act, user):
    hz = records.hazard_of_action(act)
    probe = records.Chain()
    hazard_ref = 'None'
    if hz is not None:
        hazard_ref = mono(hz.id) if probe.allow(hz, 'Hazard') else records.NO_ACCESS
    items = ev.collect(actions=[act])
    meta = Meta(act.id, 'Corrective action record', department(act), INTERNAL, stamp(), user)
    heading = act.description or 'Corrective action'
    if len(heading) > 200:
        heading = heading[:200].rsplit(' ', 1)[0] + ' … (full text under Problem)'
    story = [title_block('Corrective action record', heading, action_status(act)),
             action_fields(act, hazard_ref),
             section(1, 'Problem and cause'), narrative('Problem', act.description),
             narrative('Root cause', act.root_cause), section(2, 'Work done')]
    story += work_done(act) + evidence_table(items, 'Evidence')
    story += [section(3, 'Review and effectiveness')] + review_table(act)
    story += history_table(action_history(act), 'Status history')
    return build(meta, story)


# ── Integrated report ────────────────────────────────────────────────────────

class Band(Flowable):
    """The night band across the top of the cover."""
    H = 46.6 * mm

    def __init__(self, meta):
        super().__init__()
        self.meta = meta

    def wrap(self, aw, ah):
        return aw, self.H

    def draw(self):
        c = self.canv
        from reportlab.lib.colors import HexColor, white
        c.setFillColor(NIGHT)
        c.rect(-MARGIN, 0, W + 2 * MARGIN, self.H, stroke=0, fill=1)
        mid = self.H - 33 - 28
        c.drawImage(MARK, 0, mid + 2, width=64.5, height=53, mask='auto')
        c.setFont('B612-Bold', 20)
        c.setFillColor(white)
        c.drawString(76, mid + 28, 'Avia')
        c.setFillColor(GOLD)
        c.drawString(76 + c.stringWidth('Avia', 'B612-Bold', 20), mid + 28, 'S')
        c.setFillColor(HexColor('#B9C6D4'))
        c.setFont('B612', 9.4)
        c.drawString(76, mid + 13, 'Safety Management System')
        c.setFont('B612', 9.4)
        c.drawRightString(W, mid + 13, self.meta.classification)
        c.setFillColor(white)
        c.setFont('B612Mono-Bold', 12)
        c.drawRightString(W, mid + 30, self.meta.ref)


class Slot(Flowable):
    """Room for one evidence page. Remembers which report page it landed on."""

    def __init__(self, prepared, index, placed, height=209 * mm, width=148 * mm):
        super().__init__()
        self.p, self.index, self.placed, self.w, self.h = prepared, index, placed, width, height

    def wrap(self, aw, ah):
        return aw, self.h

    def draw(self):
        c = self.canv
        x = (W - self.w) / 2
        c.setStrokeColor(CTL)
        c.setLineWidth(.75)
        c.rect(x, 0, self.w, self.h, stroke=1, fill=0)
        if self.p.kind == 'image':
            from reportlab.lib.utils import ImageReader
            data, (iw, ih) = self.p.image
            scale = min((self.w - 8) / iw, (self.h - 8) / ih)
            c.drawImage(ImageReader(io.BytesIO(data)), x + (self.w - iw * scale) / 2, (self.h - ih * scale) / 2,
                        iw * scale, ih * scale)
        else:
            ax, ay = c.absolutePosition(x, 0)
            self.placed[(self.p.item.number, self.index)] = (c.getPageNumber(), self.p, self.index, ax, ay,
                                                             self.w, self.h)


class PageRef(Flowable):
    """The report page of an evidence file, known after the first layout pass."""

    def __init__(self, number, pages):
        super().__init__()
        self.number, self.pages = number, pages

    def wrap(self, aw, ah):
        return aw, S['cell'].leading

    def draw(self):
        self.canv.setFont('B612', 9)
        self.canv.setFillColor(INK)
        self.canv.drawString(0, 3, str(self.pages.get(self.number, '—')))


class Anchor(Flowable):
    """Notes the report page on which an evidence file starts."""

    def __init__(self, number, pages):
        super().__init__()
        self.number, self.pages = number, pages

    def wrap(self, aw, ah):
        return 0, 0

    def draw(self):
        self.pages[self.number] = self.canv.getPageNumber()


def evidence_header(p, original=None):
    item = p.item
    detail = [mono(', '.join(map(str, item.related))),
              M(clean(f'{item.uploaded_by or NOT_RECORDED}, {d(item.uploaded_at) or "date not recorded"}'), 'small'),
              M(original or item.kind, 'small')]
    t = _table([[M(f'<font name="B612Mono-Bold" size="13.5">{item.number}</font>', 'body'),
                 [M(f'<b>{clean(item.name)}</b>'), M(clean(item.verification), 'small')], detail]],
               [48, W - 48 - 142.5 - 10.5, 153], [('LINEABOVE', (0, 0), (-1, -1), 1.5, CYAN),
                                                  ('LINEBELOW', (0, 0), (-1, -1), .75, CTL),
                                                  ('TOPPADDING', (0, 0), (-1, -1), 6),
                                                  ('BOTTOMPADDING', (0, 0), (-1, -1), 6.75)])
    t.spaceAfter = 6
    return t


def appendix(prepared, placed, pages):
    story = []
    images = [p for p in prepared if p.kind == 'image']
    first = True

    def page():
        nonlocal first
        out = [] if first else [PageBreak()]
        first = False
        return out

    for i in range(0, len(images), 2):          # two pictures on a page
        story += page()
        for p in images[i:i + 2]:
            story += [Anchor(p.item.number, pages), evidence_header(p), Slot(p, 0, placed, height=94 * mm),
                      Spacer(1, 10)]
    for p in prepared:
        if p.kind == 'pdf':
            for n in range(p.pages):
                story += page() + ([Anchor(p.item.number, pages)] if n == 0 else []) + [
                    evidence_header(p, f'Original page {n + 1} of {p.pages}'), Slot(p, n, placed)]
    for p in prepared:
        if p.kind == 'slip':
            story += page() + [Anchor(p.item.number, pages), evidence_header(p),
                               note(f'<b>This file cannot be printed.</b><br/>{clean(p.why)}<br/>'
                                    'The file is part of the record. To open it, use AviaS: record '
                                    f'{clean(", ".join(map(str, p.item.related)))}, Evidence.', 'warn')]
    return story


def merge_pages(pdf, placed):
    """Lay each original PDF page inside its frame."""
    if not placed:
        return pdf
    from pypdf import PdfReader, PdfWriter, Transformation
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf)))
    for page_no, p, index, ax, ay, w, h in placed.values():
        try:
            src = p.reader.pages[index]
            if src.rotation:
                src.transfer_rotation_to_content()
            box = src.cropbox
            bw, bh = float(box.width), float(box.height)
            scale = min((w - 8) / bw, (h - 8) / bh)
            move = Transformation().translate(-float(box.left), -float(box.bottom)).scale(scale) \
                .translate(ax + (w - bw * scale) / 2, ay + (h - bh * scale) / 2)
            writer.pages[page_no - 1].merge_transformed_page(src, move, over=True)
        except Exception as e:
            from flask import current_app
            current_app.logger.error('evidence page %s %s could not be placed: %s', p.item.number, index + 1, e)
            raise EvidencePageError(f'Page {index + 1} of the file "{p.item.name}" could not be read. '
                                    'Make the report again without the evidence pages.')
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


class EvidencePageError(Exception):
    pass


def _activity(c, items):
    out = []
    for r in c.reports:
        out += report_activity(r)
    if c.hazard and c.hazard.created_at:
        out.append((c.hazard.created_at, True, c.hazard.id, 'Hazard opened', NOT_RECORDED))
    for ra in c.assessments:
        ref = ra.control_number or ra.id
        for value, what, by in ((ra.created_at, 'Risk assessment created', ra.prepared_by_name),
                                (ra.submitted_date, 'Assessment submitted', None),
                                (ra.activated_date, 'Assessment activated', None),
                                (ra.acceptance_date, 'Management acceptance recorded', ra.management_acceptance),
                                (ra.closed_date, 'Assessment closed', None)):
            w = when(value)
            if w:
                out.append((w[0], w[1], ref, what, by or NOT_RECORDED))
        for t in records.tasks_for_assessment(ra):
            for e in TaskEvent.query.filter_by(task_id=t.id).all():
                if e.event == 'Evidence uploaded':          # listed once, as "File added"
                    continue
                out.append((e.at, True, ref, f'Assignment: {e.event}. {e.detail or ""}'.strip(), e.by or NOT_RECORDED))
    for a in c.actions:
        hist = action_history(a)
        if a.created_at and not hist:
            out.append((a.created_at, True, a.id, 'Action created', a.assigned_by or NOT_RECORDED))
        for at, has, what, by, n in hist:
            if not what.startswith('Assessment assignment') and not what.endswith('Evidence uploaded'):
                out.append((at, has, a.id, f'{what}. {n}'.strip(), by))
    for i in items:
        if i.uploaded_at:
            out.append((i.uploaded_at, True, str(i.related[0]), f'File {i.number} added', i.uploaded_by or NOT_RECORDED))
    for h in records.risk_history(c.risks):
        out.append((h.at, True, h.risk_id, f'{h.event}. {h.detail or ""}'.strip(), h.by or NOT_RECORDED))
    seen, unique = set(), []
    for e in sorted((e for e in out if e[0]), key=lambda x: x[0]):
        key = (e[0], e[2], e[3])
        if key not in seen:
            seen.add(key)
            unique.append(e)
    return unique


def integrated(c, start_ref, start_dept, user, with_evidence=True, with_history=True):
    """c: a records.Chain already filtered to what this person may open."""
    ra = c.assessment
    items = ev.collect(actions=c.actions, assessments=c.assessments, reports=c.reports, risks=c.risks)
    prepared = ev.prepare(items) if with_evidence else []
    state = closure_state(c)
    initial, residual = chain_worst(c)
    report = c.reports[0] if c.reports else None
    title = ((getattr(report, 'generic_hazard', None) if report else None)
             or (c.hazard.generic_hazard if c.hazard else None) or (ra.title if ra else None) or 'Safety record')
    meta = Meta(start_ref, 'Integrated safety report', start_dept, RESTRICTED, stamp(), user,
                revision=f'Assessment revision {ra.revision or 0}' if ra else
                'Assessment: no access' if withheld(c, 'Risk assessment') else 'No risk assessment')
    closed_actions = sum(1 for a in c.actions if a.status == 'Closed')

    missing = []
    if not c.reports:
        missing.append('No hazard report or air safety report is linked')
    if not ra and not withheld(c, 'Risk assessment'):
        missing.append('No risk assessment')
    if not c.actions and not withheld(c, 'Action'):
        missing.append('No action')
    if not items and not withheld(c, 'Action', 'Risk assessment'):
        missing.append('No evidence file')
    unassigned = [a.id for a in c.actions if not manager_of(a)]
    if unassigned:
        missing.append(f'No Responsible Manager on {", ".join(unassigned)}')
    unproved = [a.id for a in c.actions if not any(a.id in i.related for i in items)]
    if unproved:
        missing.append(f'No evidence on {", ".join(unproved)}')

    def story(pages, placed):
        cannot = [p for p in prepared if p.kind == 'slip']
        complete = [Status('All linked records are included' if not c.hidden else
                           f'Missing: {len(c.hidden)} linked record(s) not included: no access')]
        if withheld(c, 'Action', 'Risk assessment'):
            complete.append(Status('Missing: evidence of records you may not open'))
        else:
            complete.append(Status('All evidence is listed' if items else 'No evidence files are recorded'))
        if cannot:
            complete.append(Status(f'{len(cannot)} file(s) not printed: see the evidence index'))
        if not with_evidence:
            complete.append(Status('Evidence pages were left out of this copy'))
        complete += [Status(f'Not recorded: {m}') for m in missing]
        refs = [(label, value or (records.NO_ACCESS if withheld(c, kind) else '')) for label, kind, value in (
            ('Reports', 'Hazard report', ', '.join(r.id for r in c.reports)),
            ('Hazard', 'Hazard', c.hazard.id if c.hazard else ''),
            ('Risks', 'Risk', ', '.join(r.id for r in c.risks)),
            ('Risk assessment', 'Risk assessment', (ra.control_number or ra.id) if ra else ''),
            ('Actions', 'Action', ', '.join(a.id for a in c.actions)))]
        actions_text = records.NO_ACCESS if withheld(c, 'Action') and not c.actions else \
            f'{closed_actions} of {len(c.actions)} closed' + (' (others: no access)' if withheld(c, 'Action') else '')
        s = [Band(meta), Spacer(1, 26), M('Integrated safety report', 'kind'), P(title, 'cover'), Spacer(1, 6),
             M('The complete record of one hazard: reports, assessment, responsibilities, evidence, review and '
               'the current decision.', 'body'),
             Spacer(1, 6),
             fields([('Current status', Status('No access' if closure_unknown(c) else 'Closed' if state['closed'] else
                                               (c.hazard.status if c.hazard else 'Open'), 'value')),
                     ('Department', start_dept),
                     ('Occurred', d(getattr(report, 'date', '')) if report else ''),
                     ('Closed', records.NO_ACCESS if closure_unknown(c) else
                      (d(state['closers'][-1][1]) if state['closers'] else '') if state['closed'] else 'Not closed'),
                     ('Initial risk (worst)', Risk(initial)), ('Residual risk (worst)', Risk(residual)),
                     ('Actions', actions_text),
                     ('Evidence files', f'{len(items)}, listed in Appendix A' if items else
                      records.NO_ACCESS if withheld(c, 'Action', 'Risk assessment') else 'None')]),
             subsection('', 'Records in this document')]
        s += [fields([(k, v or 'None') for k, v in refs], cols=2), subsection('', 'Completeness')] + complete

        # contents and the trace matrix
        s += new_page() + [section('', 'Safety summary')] + safety_summary(c, items)
        s += new_page() + [section('', 'Contents', toc=False), contents(), subsection('', 'How the records connect')]
        rows = []
        for x in (ra_responsibilities.responsibilities(ra) if ra else []):
            act = next((a for a in c.actions if a.id == x['action_id']), None)
            row = next((r for r in ra.rows if r.id == x['row_id']), None)
            files = [i.number for i in items if x['action_id'] and x['action_id'] in i.related]
            hidden = x['action_id'] and act is None
            rows.append([str(x['seq']), x['mitigation'],
                         Risk(row.risk_index_residual, word=False, before=row.risk_index_initial)
                         if row and row.risk_index_residual else Risk(row.risk_index_initial if row else '', word=False),
                         mono(x['action_id']) if x['action_id'] else 'No action',
                         records.NO_ACCESS if hidden else x['manager'] or 'Not assigned',
                         mono(', '.join(files)) if files else 'None',
                         '—' if hidden else Status(action_status(act) if act else 'No action')])
        listed = {x['action_id'] for x in (ra_responsibilities.responsibilities(ra) if ra else [])}
        rows += [['—', a.description, '—', mono(a.id), manager_of(a) or 'Not assigned',
                  mono(', '.join(i.number for i in items if a.id in i.related) or 'None'),
                  Status(action_status(a))] for a in c.actions if a.id not in listed]
        s += table(['No.', 'Mitigation', 'Risk', 'Action', 'Responsible', 'Evidence', 'Result'], rows,
                   [6, 25, 15, 13, 13, 9, 19], empty='No mitigation or action is recorded.')

        # 1 original reports
        s += new_page() + [section(1, 'Original report' if len(c.reports) < 2 else 'Original reports',
                                   ref=', '.join(r.id for r in c.reports))]
        if not c.reports:
            s.append(note('No report is linked. The hazard was recorded directly.' if c.hazard else
                          'No report is linked to this record.'))
        for n, r in enumerate(c.reports, 1):
            grid, text = report_fields(r)
            s += [subsection(f'1.{n}', f'{r.id}: what was reported', toc=True), fields(grid)]
            s += [narrative(k, v) for k, v in text]
            if isinstance(r, HazardReport):
                s += [subsection('', 'First safety assessment'), first_assessment(r)]
        if c.hazard:
            s += [subsection('', 'Hazard record'),
                  fields([('Hazard', mono(c.hazard.id)), ('Status', Status(c.hazard.status or 'Open', 'value')),
                          ('Owner', c.hazard.owner), ('Source', c.hazard.source),
                          ('Department', department(c.hazard)), ('Opened', d(c.hazard.created_at))]),
                  narrative('Hazard', c.hazard.generic_hazard), narrative('Components', c.hazard.specific_components),
                  narrative('Consequences', c.hazard.consequences)]

        # 2 assessment
        s += new_page() + [section(2, 'Linked risk assessment', ref=(ra.control_number or ra.id) if ra else '')]
        if ra:
            s += [fields([('Reference', mono(ra.control_number or ra.id)), ('Revision', str(ra.revision or 0)),
                          ('Status', Status(ra.status or 'Draft', 'value')), ('Title', ra.title),
                          ('Assessment date', d(ra.assessment_date)), ('Next review', d(ra.next_review_date)),
                          ('Responsible', ra.responsible_name), ('Assessors', ra.assessors_names),
                          ('Department', department(ra)), ('Risk before controls', Risk(initial)),
                          ('Risk after controls', Risk(residual))]),
                  narrative('General description', ra.general_description),
                  narrative('Reason for assessment', ra.reasons), subsection('2.1', 'Risk position', toc=True)]
            s += [matrix_block(matrix_items(ra))] if ra.rows else [note('No hazard row is recorded.')]
            s += [subsection('2.2', 'Existing controls', toc=True)] + controls_table(ra)
            s += [subsection('2.3', 'Approval', toc=True)] + approval_block(ra, c)
            s += worksheet(ra, '2.4', c)
        else:
            s.append(note('The risk assessment is not included: no access.' if withheld(c, 'Risk assessment')
                          else 'No risk assessment is linked to this hazard.'))
            s += new_page()

        # 3 mitigation, 4 actions
        s += [section(3, 'Mitigation implementation', ref=(ra.control_number or ra.id) if ra else '')]
        if ra:
            s += [M('Manager, due date and status come from the action record.', 'body')]
            s += assignment_block(ra, c) + responsibility_table(ra, c)
        else:
            s.append(note('Mitigations are not included: no access to the risk assessment.'
                          if withheld(c, 'Risk assessment') else 'No mitigation is recorded without a risk assessment.'))
        s += [section(4, 'Action management', f'{len(c.actions)} action(s), {closed_actions} closed')]
        if not c.actions:
            s.append(note('Actions are not included: no access.' if withheld(c, 'Action') else 'No action has been raised.'))
        for n, a in enumerate(c.actions, 1):
            hz = records.hazard_of_action(a)
            s += [subsection(f'4.{n}', a.id, toc=True),
                  action_fields(a, mono(hz.id) if hz is not None else 'None'), narrative('Action', a.description)]
            s += work_done(a)
            if a.root_cause:
                s.append(narrative('Root cause', a.root_cause))
            files = [i.number for i in items if a.id in i.related]
            s.append(narrative('Evidence', ', '.join(files) if files else 'No file is attached.'))
            s += history_table(action_history(a), f'Assignment and status history, {a.id}')

        # 5 evidence register
        s += [section(5, 'Evidence', f'{len(items)} file(s)'),
              M('Every file held on the linked records. Appendix B shows the files that can be printed.', 'body')]
        s += evidence_table(items, 'Evidence register', with_record=True)
        s.append(note('A file takes the result of the review it was submitted with. "Reference only" marks a file '
                      'that was never part of a review. AviaS stores no description for a file.'))

        # 6 review and approval
        decisions = [(e.at, e.id, a.id, e) for a in c.actions for e in action_reviews(a)]
        s += [section(6, 'Safety review and approval', f'{len(decisions)} review decision(s)')]
        s += table(['Date', 'Record', 'Reviewer', 'Decision', 'Comments'],
                   [[d(e.at, True), mono(ref), e.by, Status(e.event), e.detail or '—']
                    for _, _, ref, e in sorted(decisions, key=lambda x: (x[0], x[1], x[2]))],
                   [17, 15, 17, 15, 36], caption='Review decisions, oldest first', empty='No review is recorded.')
        rounds = []
        for a in c.actions:
            for n, r in enumerate(action_rounds(a), 1):
                sub, dec = r['submitted'], r['decision']
                rounds.append([mono(a.id), str(n), f'{d(sub.at, True)}, {sub.by or NOT_RECORDED}',
                               Status(f'{dec.event} {d(dec.at)}' if dec else 'Awaiting review'),
                               (dec.detail if dec else sub.detail) or '—'])
        s += table(['Record', 'Round', 'Submitted', 'Decision', 'Reason or change'], rounds, [15, 8, 23, 18, 36],
                   caption='Submission, rejection and resubmission', empty='Nothing has been submitted for review.')
        s += table(['Action', 'Checked', 'Rating', 'Date and by'],
                   [[mono(a.id), a.effectiveness_review or NOT_RECORDED, Status(a.effectiveness or 'Verified'),
                     f'{d(a.verified_date) or "date not recorded"}, {a.verified_by or NOT_RECORDED}']
                    for a in c.actions if a.effectiveness or a.verified_by], [15, 45, 18, 22],
                   caption='Effectiveness verification', empty='No effectiveness check is recorded.')
        if ra and ra.reviews:
            s += table(['Mitigation', 'Effectiveness review', 'Rating', 'Completed', 'By'],
                       [[x.risk_mitigation, x.review_of_effectiveness, Status(x.effectiveness_rating),
                         d(x.date_completed), x.actioner] for x in ra.reviews], [28, 30, 16, 13, 13],
                       caption='Assessment effectiveness reviews')

        # 7 closure
        s += [section(7, 'Final closure and traceability', ref=c.hazard.id if c.hazard else '')]
        unknown = closure_unknown(c)
        decision = 'Closed.' if state['closed'] else 'Not closed. This record is still open.'
        if unknown:
            decision = 'Not shown: you may not open every record that decides it.'
        s += [note(f'<font size="13.5"><b>Closure decision: {decision}</b></font>',
                   'plain' if state['closed'] and not unknown else 'warn')]
        if unknown:
            pass
        elif state['closed'] and state['open']:
            s.append(note('The hazard is marked closed, but: ' + clean('; '.join(state['open'])), 'warn'))
        elif not state['closed']:
            s.append(note('Still open: ' + clean('; '.join(state['open']) or 'the record'), 'warn'))
        if not unknown:
            closers = '; '.join(f'{by or NOT_RECORDED}, {d(at) or "date not recorded"}' for by, at, _, _ in
                                state['closers'])
            s += [fields([('Closure authority and date', closers or 'Not closed'),
                          ('Hazard status', c.hazard.status if c.hazard else ''),
                          ('Risk assessment', (ra.status or 'Draft') if ra else 'None'),
                          ('Actions', f'{closed_actions} of {len(c.actions)} closed')]),
                  narrative('Closure reason', '\n'.join(x[2] for x in state['closers'] if x[2])
                            or ('' if state['closed'] else 'Not closed'))]
            n_rows = len(ra.rows) if ra else 0
            assessed = sum(1 for r in ra.rows if r.risk_index_residual) if ra else 0
            checks = [['Residual risk is assessed for every hazard', Status(f'{assessed} of {n_rows}')],
                      ['No residual risk is intolerable',
                       Status(f'Worst is {residual}, {tolerance(residual).lower()}' if residual else 'Not recorded')],
                      ['Every linked action is closed', Status(f'{closed_actions} of {len(c.actions)}')],
                      ['Every closed action has an effectiveness rating',
                       Status(f'{sum(1 for a in c.actions if a.status == "Closed" and a.effectiveness)} of '
                              f'{closed_actions}')]]
            s += [subsection('7.1', 'Closure checks', toc=True)] + table(['Check', 'Result'], checks, [60, 40])
        s += [subsection('7.2', 'Sign-off', toc=True),
              signoff([('Hazard owner', c.hazard.owner if c.hazard else '', ''),
                       ('Safety review', '', 'Safety Manager'),
                       ('Accountable Executive', '', 'Accountable Executive'),
                       ('Authority or auditor', '', 'Name and position')]),
              M('For a hand signature where one is needed. The decisions in section 6 are the ones recorded in '
                'AviaS.', 'small')]
        if with_history:
            s += [subsection('7.3', 'Complete activity history', toc=True)]
            s += table(['Date and time', 'Record', 'Event', 'By'],
                       [[d(at, has), mono(ref), what, by] for at, has, ref, what, by in _activity(c, items)],
                       [20, 19, 43, 18], caption='All times in UTC')

        # appendices
        s += new_page() + [section('A', 'Evidence index', f'{len(items)} file(s)')]
        s += table(['ID', 'Original file name', 'Type', 'Related record', 'Verification', 'Page'],
                   [[mono(i.number), M(f'<b>{clean(i.name)}</b>'), i.kind, mono(', '.join(map(str, i.related))),
                     Status(i.verification), PageRef(i.number, pages)] for i in items],
                   [8, 32, 9, 18, 19, 14], empty='No files are attached to the linked records.')
        if prepared:
            s += new_page() + [section('B', 'Evidence pages')] + appendix(prepared, placed, pages)
        s += new_page() + [section('C', 'References and record copy statement')]
        refs_rows = [[mono(r.id), 'Report', 'Section 1'] for r in c.reports]
        if c.hazard:
            refs_rows.append([mono(c.hazard.id), 'Hazard', 'Sections 1 and 7'])
        refs_rows += [[mono(r.control_number or r.id), r.title, 'Section 2'] for r in c.assessments]
        refs_rows += [[mono(a.id), 'Action', 'Sections 3 to 6'] for a in c.actions]
        refs_rows += [[mono(i.id), f'Investigation, {i.status or "Open"}: {i.title or ""}', 'Reference only']
                      for i in c.investigations]
        refs_rows += [[mono(ref), kind, records.NO_ACCESS] for kind, ref in c.hidden]
        refs_rows += [[mono(h), 'Another hazard used by the assessment', 'Not included'] for h in c.other_hazards]
        s += table(['Reference', 'Title', 'Used in'], refs_rows, [24, 52, 24], caption='Document references')
        s.append(note(f'<b>Record copy.</b> This document shows the AviaS records as they were on {meta.generated}. '
                      'Later changes are not included. Compare the generated date in the footer with the record in '
                      'AviaS before you rely on a printed copy.'))
        return s

    pages, placed = {}, {}
    pdf = build(meta, story(pages, placed), first='cover')
    return merge_pages(pdf, placed)
