"""The Risk Register as an Excel management report: dashboard, register, mitigations, analysis, information.

Reads the same records and uses the same status logic as the register page. It never writes to the database.
"""
import os
from collections import Counter
from datetime import date, datetime

from flask import current_app, request, send_file, session
from openpyxl.worksheet.pagebreak import Break

import ra_review
import risk_register as rr
import xlsx_report as x
from models import (db, ActionHistory, AuditFile, Department, HazardReport, ASRReport, RARow, Risk,
                    TaskAssignment, User)

NOT_RECORDED, NONE_RECORDED, UNASSIGNED = 'Not recorded', 'None recorded', 'Not assigned'
LEVELS = ('INTOLERABLE', 'TOLERABLE', 'ACCEPTABLE')
SERVER_FILTERS = (('dept', 'Department'), ('tolerance', 'Initial risk level'), ('source', 'Source'))
# filters applied on the page itself; the export button sends them along
PAGE_FILTERS = (('q', 'Search text', None), ('f_dept', 'Department (table)', 'department'),
                ('f_initial', 'Initial index', 'ri'), ('f_residual', 'Residual index', 'rr'),
                ('f_owner', 'Risk owner', 'owner'), ('f_manager', 'Responsible manager', 'manager'),
                ('f_impl', 'Implementation status', 'implementation'), ('f_closure', 'Closure status', 'closure'),
                ('f_cell', 'Matrix cell', None))


def _day(text):
    try:
        return datetime.strptime((text or '')[:10], '%Y-%m-%d').date()
    except ValueError:
        return None


def _filtered():
    """(items, [(filter name, value)]) exactly as the register page shows them."""
    server = {k: request.args.get(k, '') for k, _ in SERVER_FILTERS}
    items = rr.register(server)
    applied = []
    for key, label in SERVER_FILTERS:
        if server[key]:
            value = server[key]
            if key == 'dept':
                d = db.session.get(Department, int(value)) if value.isdigit() else None
                value = d.name if d else value
            applied.append((label, value))
    for key, label, field in PAGE_FILTERS:
        value = request.args.get(key, '').strip()
        if not value:
            continue
        applied.append((label, value))
        if key == 'q':
            wanted = value.lower()
            items = [i for i in items if wanted in ' '.join(str(v) for v in (
                i['id'], i['ra'].control_number if i['ra'] else '', i['activity'], i['department'], i['generic'],
                i['specific'], i['consequences'], ' '.join(i['controls']), i['mitigation'], i['owner'],
                i['manager'] or UNASSIGNED, i['implementation'], i['closure'], i['ri'], i['rr'])).lower()]
        elif key == 'f_cell':
            items = [i for i in items if (i['rr'] or i['ri'] or '').upper() == value.upper()]
        else:
            items = [i for i in items if (i[field] or '') == value]
    return items, applied


def _level(index, tolerance):
    return (tolerance or 'ACCEPTABLE') if index else ''


def _sources(item):
    h = item['hazard']
    if not h:
        return ''
    refs = [h.linked_report_id] if h.linked_report_id else []
    refs += [r.id for model in (HazardReport, ASRReport) for r in model.query.filter_by(hazard_id=h.id).all()]
    refs = list(dict.fromkeys(refs))
    return f'{h.source or "Hazard"}: {", ".join(refs)}' if refs else (h.source or '')


def _mitigation_rows(number, item, today):
    """One line per mitigation and its action. A mitigation without an action is shown as such."""
    base = dict(risk=item['id'], seq=item['row'].seq_num if item['row'] else '', department=item['department'])
    if not item['actions']:
        if not (item['mitigation'] or '').strip():
            return []
        return [dict(base, mitigation=item['mitigation'], action='No action linked', manager=item['manager'] or UNASSIGNED,
                     assigned=None, due=None, status='Not Started', submitted=None, evidence='None attached',
                     review='Not submitted', approved=None, closure='No action', overdue='No', pending='No')]
    out = []
    for act in item['actions']:
        tasks = [t for t in rr._tasks_of(item)
                 if (t.source_type == 'action' and t.source_id == act.id) or t.source_type == 'ra']
        task = next((t for t in tasks if t.source_type == 'action'), tasks[0] if tasks else None)
        submitted = ActionHistory.query.filter(ActionHistory.action_id == act.id,
                                               ActionHistory.to_status.in_(ra_review.SUBMITTED)) \
            .order_by(ActionHistory.id.desc()).first()
        submitted_at = submitted.changed_at if submitted else \
            (task.submitted_at if task and act.status in ra_review.SUBMITTED + ra_review.APPROVED else None)
        files = AuditFile.query.filter(db.or_(
            db.and_(AuditFile.entity.in_(('measure', 'action')), AuditFile.entity_id == act.id),
            db.and_(AuditFile.entity == 'task', AuditFile.entity_id.in_([str(t.id) for t in tasks] or ['']))))\
            .count() + (1 if getattr(act, 'evidence_filename', None) and not AuditFile.query.filter_by(
                entity='action', entity_id=act.id).count() else 0)
        waiting = act.status in ra_review.SUBMITTED
        approved = act.status in ra_review.APPROVED
        review = 'Waiting for review' if waiting else 'Approved' if approved else \
            'Returned for revision' if act.status == 'Returned' else 'Not submitted'
        due = _day(act.due_date) or (_day(task.due_date) if task else None)
        mit = item['mit']
        text = (mit.mitigation if mit and mit.action_id == act.id else '') or item['mitigation'] or act.description
        out.append(dict(
            base, mitigation=text, action=act.id, manager=(getattr(act, 'sag_member', None) or act.owner or '').strip() or UNASSIGNED,
            assigned=_day(task.assigned_date) if task else None, due=due, status=ra_review.label(act.status),
            submitted=submitted_at, evidence=f'{files} file{"s" if files != 1 else ""}' if files else 'None attached',
            review=review, approved=_day(getattr(act, 'safety_review_date', None)) if approved else None,
            closure='Closed' if act.status == 'Closed' else 'Not closed',
            overdue='Yes' if due and due < today and not (waiting or approved) else 'No',
            pending='Yes' if waiting else 'No'))
    return out


REGISTER = [('SEQ', 7), ('Risk ID', 15), ('Hazard Reference', 15), ('Assessment Reference', 24), ('Department', 20),
            ('Type of Activity', 20), ('Generic Hazard', 30), ('Specific Components', 34), ('Potential Consequences', 38),
            ('Initial Likelihood', 11), ('Initial Severity', 10), ('Initial Risk Index', 11), ('Initial Tolerability', 15),
            ('Existing Controls / Defences', 44), ('Further Mitigation Measures', 44), ('Residual Likelihood', 11),
            ('Residual Severity', 10), ('Residual Risk Index', 11), ('Residual Tolerability', 15), ('Risk Owner', 20),
            ('Responsible Manager', 22), ('Action ID', 16), ('Mitigation Implementation Status', 22),
            ('Due Date', 13), ('Closure Status', 18), ('Closure Comments', 34), ('Closed By', 18), ('Closure Date', 13),
            ('Last Updated', 13), ('Source Reference', 26)]
TRACKING = [('Risk ID', 15), ('Hazard Sequence Number', 11), ('Mitigation Description', 48), ('Action ID', 16),
            ('Responsible Manager', 22), ('Department', 20), ('Assigned Date', 13), ('Due Date', 13),
            ('Implementation Status', 30), ('Submission Date', 18), ('Evidence Status', 15),
            ('Safety Review Status', 20), ('Approval Date', 13), ('Closure Status', 13), ('Overdue', 10),
            ('Pending Review', 10)]


def _column(columns, name):
    return x.get_column_letter([h for h, _ in columns].index(name) + 1)


def build(items, applied, user, today=None):
    today = today or date.today()
    r = x.Report()
    dash, reg, track, ana, info = (r.sheet(n) for n in (
        'Executive Dashboard', 'Risk Register', 'Mitigation Tracking', 'Risk Analysis', 'Export Information'))
    logo = os.path.join(current_app.root_path, 'static', 'avias-mark.png')
    stamp = datetime.utcnow()
    scope = 'Filtered records' if applied else 'All records you may see'
    subtitle = f'{scope} · {len(items)} risk(s) · generated {stamp:%d %b %Y %H:%M} UTC by {user}'

    # ── register ─────────────────────────────────────────────────────────────
    rows, tracking = [], []
    for n, i in enumerate(items, 1):
        e, ra = i['entry'], i['ra']
        lines = _mitigation_rows(n, i, today)
        tracking += lines
        closed = i['closure'] == 'Closed'
        dues = [l['due'] for l in lines if l['due']]
        rows.append([
            n, i['id'], i['hazard'].id if i['hazard'] else NOT_RECORDED,
            f'{ra.control_number} · SEQ {i["row"].seq_num}' if ra else 'No assessment', i['department'] or NOT_RECORDED,
            i['activity'] or NOT_RECORDED, i['generic'] or NOT_RECORDED, i['specific'] or NOT_RECORDED,
            i['consequences'] or NOT_RECORDED, i['li'], i['si'], i['ri'] or 'Pending',
            _level(i['ri'], i['ti']) or 'Not assessed', '\n'.join(i['controls']) or NONE_RECORDED,
            i['mitigation'] or NONE_RECORDED, i['lr'], i['sr'], i['rr'] or 'Pending',
            _level(i['rr'], i['tr']) or 'Not assessed', i['owner'] or UNASSIGNED, i['manager'] or UNASSIGNED,
            ', '.join(a.id for a in i['actions']) or 'No action', i['implementation'] or 'Not required',
            min(dues) if dues else None, i['closure'],
            (e.closure_comments if closed and e else '') or '', (e.closed_by if closed and e else '') or '',
            _day(e.closure_date) if closed and e else None, i['updated'].date() if i['updated'] else None,
            _sources(i)])
    r.title(reg, 'Complete Risk Register', subtitle, len(REGISTER), logo)
    first, last = r.table(reg, 'RiskRegister', REGISTER, rows, empty='No risks')
    reg.freeze_panes = 'C5'
    for head in ('Initial', 'Residual'):
        level = _column(REGISTER, f'{head} Tolerability')
        for target in (_column(REGISTER, f'{head} Risk Index'), level):
            for name, (color, ink) in x.RISK.items():
                r.highlight(reg, f'{target}{first}:{target}{last}', f'${level}{first}="{name}"', color, ink, True)
    closure = _column(REGISTER, 'Closure Status')
    r.highlight(reg, f'{closure}{first}:{closure}{last}', f'{closure}{first}="Closed"', 'D5EBDD', x.GREEN, True)
    r.printing(reg, len(REGISTER), last, a3=True, fit_width=False, scale=55, title_cols='A:B',
               header=f'AviaS · Complete Risk Register · {scope}')

    # ── mitigation tracking ──────────────────────────────────────────────────
    r.title(track, 'Mitigation and Action Tracking', subtitle, len(TRACKING), logo)
    t_rows = [[l[k] for k in ('risk', 'seq', 'mitigation', 'action', 'manager', 'department', 'assigned', 'due',
                              'status', 'submitted', 'evidence', 'review', 'approved', 'closure', 'overdue',
                              'pending')] for l in tracking]
    t_first, t_last = r.table(track, 'Mitigations', TRACKING, t_rows, empty='No mitigations')
    track.freeze_panes = 'B5'
    for head, value, color, ink in (('Overdue', 'Yes', x.RED, x.WHITE), ('Pending Review', 'Yes', x.AMBER, x.INK),
                                    ('Safety Review Status', 'Returned for revision', 'F6D5D2', x.RED),
                                    ('Safety Review Status', 'Approved', 'D5EBDD', x.GREEN),
                                    ('Safety Review Status', 'Waiting for review', x.AMBER, x.INK)):
        c = _column(TRACKING, head)
        r.highlight(track, f'{c}{t_first}:{c}{t_last}', f'{c}{t_first}="{value}"', color, ink, True)
    r.printing(track, len(TRACKING), t_last, a3=True)

    # ── ranges used by every summary ─────────────────────────────────────────
    def rng(head):
        c = _column(REGISTER, head)
        return f"'Risk Register'!${c}${first}:${c}${last}"

    def trk(head):
        c = _column(TRACKING, head)
        return f"'Mitigation Tracking'!${c}${t_first}:${c}${t_last}"

    def values(head):
        index = [h for h, _ in REGISTER].index(head)
        return [row[index] for row in rows]

    # ── analysis ─────────────────────────────────────────────────────────────
    r.title(ana, 'Risk Analysis', subtitle, 8, logo)
    for letter, width in zip('ABCDEFGH', (34, 14, 14, 14, 16, 24, 20, 20)):
        ana.column_dimensions[letter].width = width
    blocks = {}
    at = [4]

    def block(key, title, heads, lines):
        """lines = [(label, [(formula with {label} for the label cell, value)])]"""
        row = at[0]
        r.heading(ana, f'A{row}', title, len(heads))
        for n, head in enumerate(heads):
            r.put(ana, f'{"ABCDEFGH"[n]}{row + 1}', head, font_=x.font(10, True, x.WHITE), fill_=x.NIGHT,
                  border=x.BOX, align=x.TOP)
        for k, (label, cells) in enumerate(lines, row + 2):
            r.put(ana, f'A{k}', label, border=x.BOX, align=x.TOP)
            for n, (formula, value) in enumerate(cells, 1):
                r.formula(ana, f'{"ABCDEFGH"[n]}{k}', formula.format(label=f'$A{k}'), value, border=x.BOX,
                          number='0%' if heads[n].endswith('rate') else '0')
        end = row + 1 + max(len(lines), 1)
        if not lines:
            r.put(ana, f'A{row + 2}', 'No records', border=x.BOX)
        blocks[key] = (row + 2, end)
        at[0] = end + 3

    def by(key, title, head, column, order=None):
        counts = Counter(values(column))
        names = order or sorted(counts, key=lambda n: (-counts[n], str(n)))
        block(key, title, [head, 'Risks'],
              [(n, [(f'COUNTIF({rng(column)},{{label}})', counts.get(n, 0))]) for n in names])

    total = len(rows)
    by('initial', 'Risks by initial risk level', 'Level', 'Initial Tolerability', list(LEVELS) + ['Not assessed'])
    by('residual', 'Risks by residual risk level', 'Level', 'Residual Tolerability', list(LEVELS) + ['Not assessed'])
    ini, res = Counter(values('Initial Tolerability')), Counter(values('Residual Tolerability'))
    block('compare', 'Initial against residual', ['Level', 'Initial', 'Residual'],
          [(n, [(f'COUNTIF({rng("Initial Tolerability")},{{label}})', ini.get(n, 0)),
                (f'COUNTIF({rng("Residual Tolerability")},{{label}})', res.get(n, 0))]) for n in LEVELS])
    by('dept', 'Risks by department', 'Department', 'Department')
    by('owner', 'Risks by risk owner', 'Risk owner', 'Risk Owner')
    by('manager', 'Risks by responsible manager', 'Responsible manager', 'Responsible Manager')
    closure_order = ['Open', 'In Progress', 'Pending Verification', 'Reopened', 'Closed']
    by('closure', 'Risk closure status', 'Closure status', 'Closure Status', closure_order)
    states = Counter(l['status'] for l in tracking)
    state_order = list(dict.fromkeys(['Open', 'Assigned', 'In Progress', 'Submitted for Safety Review',
                                      'Returned for Revision', 'Approved / Implementation Verified', 'Closed']
                                     + list(states)))
    block('impl', 'Mitigation implementation status', ['Implementation status', 'Mitigations'],
          [(n, [(f'COUNTIF({trk("Implementation Status")},{{label}})', states.get(n, 0))]) for n in state_order])
    done = sum(states.get(n, 0) for n in ('Approved / Implementation Verified', 'Closed'))
    block('rate', 'Mitigation completion', ['Measure', 'Verified or closed', 'All mitigations', 'Completion rate'],
          [('Implementation verified', [
              (f'COUNTIF({trk("Implementation Status")},"Approved / Implementation Verified")+COUNTIF({trk("Implementation Status")},"Closed")', done),
              (f'COUNTIF({trk("Action ID")},"?*")-COUNTIF({trk("Action ID")},"No mitigations")', len(tracking)),
              (f'IFERROR(B{at[0] + 2}/C{at[0] + 2},0)', done / len(tracking) if tracking else 0)])])
    no_controls = sum(v == NONE_RECORDED for v in values('Existing Controls / Defences'))
    block('controls', 'Risks without controls', ['Measure', 'Risks'],
          [('No existing control recorded', [(f'COUNTIF({rng("Existing Controls / Defences")},"{NONE_RECORDED}")', no_controls)])])

    row = at[0]
    r.heading(ana, f'A{row}', 'High-risk items requiring management attention', 8)
    heads = ['Generic hazard', 'Risk ID', 'Initial index', 'Residual index', 'Department', 'Responsible manager',
             'Closure status', 'Why']
    attention = []
    for i in items:
        level = i['tr'] if i['rr'] else i['ti']
        if i['closure'] != 'Closed' and level == 'INTOLERABLE':
            attention.append([i['generic'] or NOT_RECORDED, i['id'], i['ri'] or 'Pending', i['rr'] or 'Pending',
                              i['department'], i['manager'] or UNASSIGNED, i['closure'],
                              'Residual risk is intolerable' if i['rr'] else 'Initial risk is intolerable, residual not assessed'])
    for n, head in enumerate(heads):
        r.put(ana, f'{"ABCDEFGH"[n]}{row + 1}', head, font_=x.font(10, True, x.WHITE), fill_=x.NIGHT, border=x.BOX)
    for k, line in enumerate(attention or [['None'] + [''] * 7], row + 2):
        for n, value in enumerate(line):
            r.put(ana, f'{"ABCDEFGH"[n]}{k}', value, border=x.BOX, align=x.TOP)
    end_analysis = row + 1 + max(len(attention), 1)
    r.printing(ana, 8, end_analysis, titles=False)

    # ── dashboard ────────────────────────────────────────────────────────────
    for c in range(1, 25):
        dash.column_dimensions[x.get_column_letter(c)].width = 8.3
    r.title(dash, 'AviaS · Risk Register Dashboard', subtitle, 24, logo)
    count = lambda head, value: f'COUNTIF({rng(head)},"{value}")'
    total_f = f'COUNTIF({rng("Risk ID")},"?*")' if rows else f'0*COUNTIF({rng("Risk ID")},"?*")'
    closed = sum(v == 'Closed' for v in values('Closure Status'))
    cards = [
        ('Total risks', total_f, total, x.CYAN, None),
        ('Intolerable (initial)', count('Initial Tolerability', 'INTOLERABLE'), ini.get('INTOLERABLE', 0), x.RED,
         ('"Residual: "&' + count('Residual Tolerability', 'INTOLERABLE'), f'Residual: {res.get("INTOLERABLE", 0)}')),
        ('Tolerable (initial)', count('Initial Tolerability', 'TOLERABLE'), ini.get('TOLERABLE', 0), x.AMBER_INK,
         ('"Residual: "&' + count('Residual Tolerability', 'TOLERABLE'), f'Residual: {res.get("TOLERABLE", 0)}')),
        ('Acceptable (initial)', count('Initial Tolerability', 'ACCEPTABLE'), ini.get('ACCEPTABLE', 0), x.GREEN,
         ('"Residual: "&' + count('Residual Tolerability', 'ACCEPTABLE'), f'Residual: {res.get("ACCEPTABLE", 0)}')),
        ('Risks without controls', count('Existing Controls / Defences', NONE_RECORDED), no_controls, x.AMBER_INK, None),
        ('Open risks (not closed)', f'{total_f}-{count("Closure Status", "Closed")}', total - closed, x.CYAN, None),
        ('Closed risks', count('Closure Status', 'Closed'), closed, x.GREEN, None),
        ('Overdue mitigations', f'COUNTIF({trk("Overdue")},"Yes")', sum(l['overdue'] == 'Yes' for l in tracking), x.RED, None),
        ('Pending mitigation reviews', f'COUNTIF({trk("Pending Review")},"Yes")', sum(l['pending'] == 'Yes' for l in tracking), x.AMBER_INK, None),
        ('Unassigned risk owners', count('Risk Owner', UNASSIGNED), sum(v == UNASSIGNED for v in values('Risk Owner')), x.SUB, None),
        ('Unassigned responsible managers', count('Responsible Manager', UNASSIGNED), sum(v == UNASSIGNED for v in values('Responsible Manager')), x.SUB, None),
    ]
    for n, (label, formula, value, accent, note) in enumerate(cards):
        column, row = 1 + (n % 6) * 4, 4 + (n // 6) * 4
        r.card(dash, column, row, label, formula, value, accent, note, width=3)

    # matrices: likelihood 5..1 down, severity A..E across
    r.heading(dash, 'A13', 'Risk matrix: initial', 11)
    r.heading(dash, 'M13', 'Risk matrix: residual', 11)
    get_tolerance = rr._get_tolerance
    for start, head in ((1, 'Initial Risk Index'), (13, 'Residual Risk Index')):
        counted = Counter(values(head))
        for s, letter in enumerate('ABCDE'):
            col = start + 1 + s * 2
            dash.merge_cells(start_row=14, start_column=col, end_row=14, end_column=col + 1)
            r.put(dash, f'{x.get_column_letter(col)}14', letter, font_=x.font(10, True, x.SUB), align=x.MIDDLE)
        for n, likelihood in enumerate((5, 4, 3, 2, 1)):
            row = 15 + n
            dash.row_dimensions[row].height = 24
            r.put(dash, f'{x.get_column_letter(start)}{row}', likelihood, font_=x.font(10, True, x.SUB), align=x.MIDDLE)
            for s, letter in enumerate('ABCDE'):
                col, code = start + 1 + s * 2, f'{likelihood}{letter}'
                color, ink = x.RISK[get_tolerance(code)]
                dash.merge_cells(start_row=row, start_column=col, end_row=row, end_column=col + 1)
                k = counted.get(code, 0)
                r.formula(dash, f'{x.get_column_letter(col)}{row}',
                          f'"{code}: "&COUNTIF({rng(head)},"{code}")', f'{code}: {k}',
                          font_=x.font(11 if k else 9, bool(k), ink), fill_=color, align=x.MIDDLE,
                          border=x.Border(*[x.Side(style='thin', color=x.WHITE)] * 4))
    r.put(dash, 'A20', 'Likelihood 5 (frequent) to 1 (extremely improbable); severity A (catastrophic) to E (negligible).',
          font_=x.font(9, False, x.SUB))

    level_colors = [x.RED, x.AMBER, x.GREEN, x.SUB]
    charts = [('initial', 'Initial risk level', [2], level_colors, False),
              ('residual', 'Residual risk level', [2], level_colors, False),
              ('compare', 'Initial against residual', [2, 3], None, False),
              ('closure', 'Risk closure status', [2], None, False),
              ('impl', 'Mitigation implementation status', [2], None, True),
              ('dept', 'Risks by department', [2], None, True),
              ('owner', 'Risks by risk owner', [2], None, True),
              ('manager', 'Risks by responsible manager', [2], None, True)]
    row = 22
    for n, (key, title, cols, colors, horizontal) in enumerate(charts):
        a, b = blocks[key]
        if horizontal:
            b = min(b, a + 14)                        # the 15 largest stay readable; all are on Risk Analysis
        r.chart(dash, f'{"A" if n % 2 == 0 else "M"}{row}', title, ana, 1, cols, a, b, colors, horizontal,
                width=16.2, height=6.8)
        if n % 2:
            row += 15
    dash.freeze_panes = 'A4'
    for page_end in (20, 50):                     # cards and matrices, then four charts a page
        dash.row_breaks.append(Break(id=page_end))
    r.printing(dash, 24, row, titles=False)

    # ── information ──────────────────────────────────────────────────────────
    r.title(info, 'Export Information', subtitle, 2, logo)
    info.column_dimensions['A'].width, info.column_dimensions['B'].width = 26, 100
    unlinked = RARow.query.outerjoin(Risk, Risk.id == RARow.risk_id).filter(Risk.id.is_(None)).count()
    limits = [
        'Figures describe the records at the time of export. Editing cells here does not change AviaS.',
        'Dashboard cards, matrices and summaries are formulas over the Risk Register and Mitigation Tracking sheets.',
        'Overdue: the due date has passed and the mitigation is neither submitted for review nor verified.',
        'Intolerable, tolerable and acceptable cards count the initial level; the second line is the residual level.',
        'A verified mitigation does not close its risk. Closure Status is the register’s own closure record.',
        '"Not recorded", "Not assigned", "None recorded" and "Pending" mean AviaS holds no value.',
        'A risk row has one linked action. Several measures written in one row share that action.',
        'The list of high-risk items and these notes are fixed values, not formulas.',
        'Charts show at most the 15 largest groups; Risk Analysis lists them all.',
    ]
    if unlinked:
        limits.append(f'{unlinked} assessment row(s) have no Risk ID yet and are not included. Opening the Risk '
                      'Register page links them.')
    lines = [('Export title', 'AviaS Risk Register'), ('Export date and time (UTC)', stamp.replace(microsecond=0)),
             ('Exported by', user), ('Report scope', scope),
             ('Applied filters', '\n'.join(f'{k}: {v}' for k, v in applied) or 'None'),
             ('Total records exported', total), ('Mitigation lines', len(tracking)),
             ('Data source', 'AviaS Risk Register: risk assessments, actions, tasks and register entries'),
             ('Data limitations', '\n'.join(f'• {t}' for t in limits))]
    for n, (label, value) in enumerate(lines, 4):
        r.put(info, f'A{n}', label, font_=x.font(10, True, x.SUB), fill_=x.PANEL, border=x.BOX, align=x.TOP)
        r.put(info, f'B{n}', value, border=x.BOX, align=x.Alignment(wrap_text=True, vertical='top', horizontal='left'))
    info.row_dimensions[8].height = max(15, 15 * len(applied))
    info.row_dimensions[12].height = 15 * sum(1 + len(t) // 95 for t in limits)
    r.printing(info, 2, 12, landscape=False, titles=False)
    return r.save()


def response():
    items, applied = _filtered()
    user = session.get('admin_name') or session.get('admin_user') or 'System'
    return send_file(build(items, applied, user), as_attachment=True,
                     download_name=f'AviaS_Risk_Register_{date.today().isoformat()}.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
