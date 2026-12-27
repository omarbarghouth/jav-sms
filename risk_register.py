"""Risk Register: one line per individual risk, read straight from its Risk Assessment.

The assessment row (RARow) is the source of every risk value; nothing is recalculated here.
This module adds what the assessment does not hold (owner, responsible manager, closure) and
keeps each row linked to a permanent Risk ID. Mitigation work runs through the existing
Action -> task flow, so the responsible manager sees it in My Tasks.
"""
import io
import re
from datetime import date, datetime

from flask import (abort, flash, redirect, render_template, request, send_file, session, url_for)

import rbac
import tasks as task_module
from models import (db, Action, AuditFile, Department, Hazard, RAMitigation, RARow, Risk,
                    RiskAssessment, RiskHistory, RiskRegisterEntry, TaskAssignment, TaskEvent, User)

IMPL = ['Not Started', 'In Progress', 'Implemented', 'Pending Verification', 'Returned for Amendment', 'Completed']
CLOSURE = ['Open', 'In Progress', 'Pending Verification', 'Closed', 'Reopened']
ARCHIVED = 'Archived'

_new_id = _get_tolerance = None
_is_scoped = _user_dept_id = None


def actor():
    return session.get('admin_name') or session.get('admin_user') or 'System'


def person(u):
    return (u.full_name or u.username) if u else ''


def history(risk_id, event, detail=''):
    db.session.add(RiskHistory(risk_id=risk_id, by=actor(), event=event[:60], detail=(detail or '')[:2000]))


def entry(risk_id):
    e = db.session.get(RiskRegisterEntry, risk_id)
    if not e:
        e = RiskRegisterEntry(risk_id=risk_id)
        db.session.add(e)
    return e


# ── Linking assessment rows to risks ─────────────────────────────────────────

def _lineage(ra):
    """The assessment and the earlier revisions it came from."""
    seen = []
    while ra is not None and ra not in seen:
        seen.append(ra)
        ra = db.session.get(RiskAssessment, ra.parent_ra_id) if ra.parent_ra_id else None
    return seen


def mitigation_for(row):
    for ra in _lineage(row.assessment):
        m = RAMitigation.query.filter_by(assessment_id=ra.id, hazard_seq=str(row.seq_num)) \
            .order_by(RAMitigation.id.desc()).first()
        if m:
            return m
    return None


def _earlier_risk_id(row):
    for ra in _lineage(row.assessment)[1:]:
        old = RARow.query.filter_by(assessment_id=ra.id, seq_num=row.seq_num).first()
        if old and old.risk_id and db.session.get(Risk, old.risk_id):
            return old.risk_id
    return None


def _hazard_of(ra):
    """A risk needs a hazard. An assessment started on its own gets one, as the MOC flow does."""
    if ra.hazard_id and db.session.get(Hazard, ra.hazard_id):
        return ra.hazard_id
    first = ra.rows[0]
    h = Hazard(id=_new_id('HAZ'), source='Risk Assessment', department_id=ra.department_id,
               type_of_activity=(first.type_of_activity or '')[:100],
               generic_hazard=(first.generic_hazard or ra.title or 'Risk assessment')[:200],
               specific_components=first.specific_components, consequences=first.consequences,
               status='Under Assessment')
    db.session.add(h)
    db.session.flush()
    ra.hazard_id = h.id
    db.session.flush()
    db.session.expire(ra, ['hazard'])
    return h.id


_COPY = (('description', 'consequences'), ('initial_likelihood', 'likelihood_initial'),
         ('initial_severity', 'severity_initial'), ('initial_risk_index', 'risk_index_initial'),
         ('initial_tolerance', 'risk_tolerance_initial'), ('residual_likelihood', 'likelihood_residual'),
         ('residual_severity', 'severity_residual'), ('residual_risk_index', 'risk_index_residual'),
         ('residual_tolerance', 'risk_tolerance_residual'))


def link(ra, update=False):
    """Give every row of an assessment its Risk ID; with update, copy the row's values onto it."""
    if ra.status == ARCHIVED or not ra.rows:
        return
    for row in ra.rows:
        risk = db.session.get(Risk, row.risk_id) if row.risk_id else None
        if not risk:
            old = _earlier_risk_id(row)
            risk = db.session.get(Risk, old) if old else None
            if risk:
                row.risk_id = risk.id
        if not risk:
            risk = Risk(id=_new_id('RSK'), hazard_id=_hazard_of(ra))
            for mine, theirs in _COPY:
                setattr(risk, mine, getattr(row, theirs))
            db.session.add(risk)
            db.session.flush()
            row.risk_id = risk.id
            history(risk.id, 'Created', f'From {ra.control_number}, SEQ {row.seq_num}')
        elif update:
            changed = []
            for mine, theirs in _COPY:
                new = getattr(row, theirs)
                if getattr(risk, mine) != new:
                    changed.append(f'{theirs.replace("_", " ")}: {getattr(risk, mine) or "—"} → {new or "—"}')
                    setattr(risk, mine, new)
            if changed:
                history(risk.id, 'Assessment updated', '; '.join(changed))
                entry(risk.id).updated_at = datetime.utcnow()


def link_missing():
    ids = {r[0] for r in db.session.query(RARow.assessment_id)
           .outerjoin(Risk, Risk.id == RARow.risk_id).filter(Risk.id.is_(None)).all()}
    for ra_id in ids:
        try:
            ra = db.session.get(RiskAssessment, ra_id)
            if ra:
                link(ra)
                db.session.commit()
        except Exception:
            db.session.rollback()
            import logging
            logging.getLogger(__name__).exception('risk register link failed for %s', ra_id)


def ensure_action(row, text, manager='', due=''):
    """The mitigation of a row as an existing-style RAMitigation + Action."""
    ra = row.assessment
    mit = mitigation_for(row)
    act = db.session.get(Action, mit.action_id) if mit and mit.action_id else None
    if not mit:
        mit = RAMitigation(assessment_id=ra.id, hazard_seq=str(row.seq_num), mitigation=text,
                           responsible_manager=manager, due_date=due, status='Open')
        db.session.add(mit)
    if not act:
        if not manager:
            import ra_assignment
            manager = ra_assignment.manager_name(ra.id)
        act = Action(id=_new_id('ACT'), source='Risk Assessment', hazard_id=ra.hazard_id, linked_ref_id=ra.id,
                     description=f'[{ra.control_number}] Seq {row.seq_num}: {text}', owner=manager,
                     due_date=due, priority='High' if row.risk_tolerance_initial == 'INTOLERABLE' else 'Medium',
                     status='Open', department_id=ra.department_id)
        db.session.add(act)
        mit.action_id = act.id
        db.session.flush()                      # so the next measure gets its own number
    elif act.status != 'Closed' and text and text != mit.mitigation:
        act.description = f'[{ra.control_number}] Seq {row.seq_num}: {text}'
    if text:
        mit.mitigation = text
    return mit, act


def after_assessment_save(ra_id, edited_row_id=None):
    ra = db.session.get(RiskAssessment, ra_id)
    if not ra:
        return
    link(ra, update=True)
    parent = db.session.get(RiskAssessment, ra.parent_ra_id) if ra.parent_ra_id else None
    if parent and parent.assignment_rec and not ra.assignment_rec:
        parent.assignment_rec.assessment = ra         # a new revision keeps its manager and task
        db.session.flush()
    if ra.assignment_rec:
        for row in ra.rows:
            if (row.further_mitigations or '').strip() and not mitigation_for(row):
                ensure_action(row, row.further_mitigations.strip())
    if edited_row_id:
        row = db.session.get(RARow, edited_row_id)
        if row and row.assessment_id == ra.id and (row.further_mitigations or '').strip():
            ensure_action(row, row.further_mitigations.strip())
    if ra.assignment_rec:
        import ra_assignment
        db.session.flush()
        ra_assignment.fill_names(ra)
    db.session.commit()


# ── Reading the register ─────────────────────────────────────────────────────

def implementation(actions, has_text):
    if not actions:
        return 'Not Started' if has_text else ''
    states = []
    for a in actions:
        states.append({'Closed': 'Completed', 'Effectiveness Verification': 'Implemented',
                       'Mitigation Implemented': 'Pending Verification', 'Under Safety Review': 'Pending Verification',
                       'Returned': 'Returned for Amendment', 'In Progress': 'In Progress'}.get(a.status, 'Not Started'))
    for s in ('Returned for Amendment', 'Pending Verification'):
        if s in states:
            return s
    if all(s == 'Completed' for s in states):
        return 'Completed'
    if all(s in ('Completed', 'Implemented') for s in states):
        return 'Implemented'
    return 'Not Started' if all(s == 'Not Started' for s in states) else 'In Progress'


def closure_of(e, impl):
    if e and e.closure_status in ('Closed', 'Reopened'):
        return e.closure_status
    if impl in ('Pending Verification', 'Implemented', 'Completed'):
        return 'Pending Verification'
    return 'In Progress' if impl in ('In Progress', 'Returned for Amendment') else 'Open'


def _current_row(rows):
    live = [r for r in rows if r.assessment and r.assessment.status != ARCHIVED]
    pool = live or rows
    return max(pool, key=lambda r: ((r.assessment.revision or 0) if r.assessment else 0, r.id)) if pool else None


def build(risk, row, e, users, depts):
    h = risk.hazard
    ra = row.assessment if row else None
    mit = mitigation_for(row) if row else None
    if row:
        controls = [f'{c.category or "Control"}: {c.description}' + (f' ({c.effectiveness})' if c.effectiveness else '')
                    for c in row.controls]
        if row.current_defenses:
            controls.insert(0, row.current_defenses)
        mitigation = row.further_mitigations or (mit.mitigation if mit else '')
        act = db.session.get(Action, mit.action_id) if mit and mit.action_id else None
        actions = [act] if act else []
    else:
        controls = [f'{c.control_type or "Control"}: {c.description}' + (f' ({c.effectiveness})' if c.effectiveness else '')
                    for c in risk.controls]
        actions = list(risk.risk_actions)
        mitigation = '\n'.join(a.description or '' for a in actions)

    def value(mine, theirs):
        return getattr(row, theirs) if row else getattr(risk, mine)

    # the Action is the record of who is responsible; the register entry is used only when there is none
    named = sorted({(a.sag_member or a.owner).strip() for a in actions if (a.sag_member or a.owner or '').strip()})

    def account(name):
        key = name.lower()
        hits = [u for u in users.values() if u.is_active and key in ((u.full_name or '').lower(), u.username.lower())]
        return hits[0] if len(hits) == 1 else None

    if named:
        manager = account(named[0])
        manager_name = ', '.join(person(account(n)) or n for n in named)
    else:
        manager = users.get(e.responsible_id) if e and e.responsible_id else None
        lead = ra.assignment_rec if ra else None
        if not manager and lead and lead.manager_id:
            manager = users.get(lead.manager_id)
        manager_name = person(manager)
    dept_id = (e.department_id if e else None) or (h.department_id if h else None) or (ra.department_id if ra else None)
    impl = implementation(actions, bool((mitigation or '').strip()))
    stamps = [risk.created_at, e.updated_at if e else None, getattr(ra, 'created_at', None)]
    out = dict(
        id=risk.id, risk=risk, row=row, ra=ra, hazard=h, entry=e, mit=mit, actions=actions,
        activity=(row.type_of_activity if row else (h.type_of_activity if h else '')) or '',
        department=depts.get(dept_id, ''), department_id=dept_id,
        generic=(row.generic_hazard if row else (h.generic_hazard if h else '')) or '',
        specific=(row.specific_components if row else (h.specific_components if h else '')) or '',
        consequences=(row.consequences if row else (risk.description or (h.consequences if h else ''))) or '',
        li=value('initial_likelihood', 'likelihood_initial'), si=value('initial_severity', 'severity_initial'),
        ri=value('initial_risk_index', 'risk_index_initial'), ti=value('initial_tolerance', 'risk_tolerance_initial'),
        lr=value('residual_likelihood', 'likelihood_residual'), sr=value('residual_severity', 'severity_residual'),
        rr=value('residual_risk_index', 'risk_index_residual'), tr=value('residual_tolerance', 'risk_tolerance_residual'),
        controls=controls, mitigation=mitigation or '',
        owner=(e.risk_owner if e and e.risk_owner else (h.owner if h else '')) or '',
        manager=manager_name or '', manager_id=manager.id if manager else None,
        source=(h.source if h else '') or '', implementation=impl, closure=closure_of(e, impl),
        updated=max([s for s in stamps if s], default=None),
        due=(actions[0].due_date if actions else '') or '')
    return out


def visible(risk):
    """Department users see their own department's risks only."""
    if not _is_scoped():
        return True
    return bool(risk.hazard and risk.hazard.department_id == _user_dept_id())


def register(filters=None):
    filters = filters or {}
    q = Risk.query.join(Hazard, Risk.hazard_id == Hazard.id)
    if _is_scoped():
        q = q.filter(Hazard.department_id == (_user_dept_id() or -1))
    elif filters.get('dept', '').isdigit():
        q = q.filter(Hazard.department_id == int(filters['dept']))
    if filters.get('source'):
        q = q.filter(Hazard.source == filters['source'])
    risks = q.order_by(Risk.created_at, Risk.id).all()
    by_risk = {}
    for row in RARow.query.filter(RARow.risk_id.in_([r.id for r in risks] or [''])).all():
        by_risk.setdefault(row.risk_id, []).append(row)
    entries = {e.risk_id: e for e in RiskRegisterEntry.query.all()}
    users = {u.id: u for u in User.query.all()}
    depts = {d.id: d.name for d in Department.query.all()}
    out = [build(r, _current_row(by_risk.get(r.id, [])), entries.get(r.id), users, depts) for r in risks]
    if filters.get('tolerance'):
        out = [x for x in out if x['ti'] == filters['tolerance']]
    return out


def one(rid):
    risk = db.session.get(Risk, rid) or abort(404)
    if not visible(risk):
        abort(403)
    rows = RARow.query.filter_by(risk_id=rid).all()
    return build(risk, _current_row(rows), db.session.get(RiskRegisterEntry, rid),
                 {u.id: u for u in User.query.all()}, {d.id: d.name for d in Department.query.all()})


def _tasks_of(item):
    ids = [a.id for a in item['actions']]
    lead = item['ra'].assignment_rec if item['ra'] else None
    return TaskAssignment.query.filter(db.or_(
        db.and_(TaskAssignment.source_type == 'action', TaskAssignment.source_id.in_(ids or [''])),
        db.and_(TaskAssignment.source_type == 'ra', TaskAssignment.source_id == str(lead.id if lead else 0)))).all()


def _files_of(item):
    task_ids = [str(t.id) for t in _tasks_of(item)]
    return AuditFile.query.filter(db.or_(
        db.and_(AuditFile.entity == 'task', AuditFile.entity_id.in_(task_ids or [''])),
        db.and_(AuditFile.entity == 'measure', AuditFile.entity_id.in_([a.id for a in item['actions']] or [''])),
        db.and_(AuditFile.entity == 'risk', AuditFile.entity_id == item['id']))).order_by(AuditFile.id).all()


def context_for(action):
    """What the responsible manager is shown on the task: this risk only."""
    mit = RAMitigation.query.filter_by(action_id=action.id).first()
    if not mit:
        return []
    ra = db.session.get(RiskAssessment, mit.assessment_id)
    row = RARow.query.filter_by(assessment_id=mit.assessment_id, seq_num=int(mit.hazard_seq or 0)).first() \
        if (mit.hazard_seq or '').isdigit() else None
    if not ra or not row:
        return []
    controls = '; '.join([row.current_defenses or ''] + [c.description or '' for c in row.controls]).strip('; ')
    return [('Risk', f'{row.risk_id or ""} · {ra.control_number} SEQ {row.seq_num}'),
            ('Type of activity', row.type_of_activity), ('Generic hazard', row.generic_hazard),
            ('Specific components', row.specific_components), ('Consequences', row.consequences),
            ('Initial risk', row.risk_index_initial), ('Existing controls', controls),
            ('Further mitigation', mit.mitigation), ('Residual risk', row.risk_index_residual)]


# ── Pages ────────────────────────────────────────────────────────────────────

def register_page():
    link_missing()
    f = {k: request.args.get(k, '') for k in ('dept', 'tolerance', 'source')}
    items = register(f)
    cells = {}
    for x in items:
        k = (x['rr'] or x['ri'] or '').upper()
        cells[k] = cells.get(k, 0) + 1
    return render_template('risk/risk_register.html', items=items, cells=cells, dept_f=f['dept'],
                           tol_f=f['tolerance'], src_f=f['source'],
                           counts=dict(total=len(items), intolerable=sum(x['ti'] == 'INTOLERABLE' for x in items),
                                       tolerable=sum(x['ti'] == 'TOLERABLE' for x in items),
                                       no_controls=sum(not x['controls'] for x in items),
                                       closed=sum(x['closure'] == 'Closed' for x in items)))


def detail_page(rid):
    item = one(rid)
    tasks_ = _tasks_of(item)
    events = [(h.at, h.by, h.event, h.detail) for h in RiskHistory.query.filter_by(risk_id=rid).all()]
    for t in tasks_:
        events += [(e.at, e.by, f'{t.ref}: {e.event}', e.detail) for e in TaskEvent.query.filter_by(task_id=t.id).all()]
    events.sort(key=lambda e: e[0] or datetime.min, reverse=True)
    managers = User.query.filter(User.is_active.is_(True)).order_by(User.full_name).all()
    return render_template('risk/register_detail.html', x=item, events=events, files=_files_of(item),
                           tasks_=tasks_, managers=managers,
                           departments=Department.query.order_by(Department.name).all(),
                           can_close=rbac.has('risk.approve'), can_assign=rbac.has('risk.edit'),
                           blocks=closing_blocks(item))


def assign(rid):
    item = one(rid)
    f = request.form
    e = entry(rid)
    before = (e.risk_owner or '', e.responsible_id, e.department_id)
    u = db.session.get(User, f.get('responsible_id', type=int) or 0)
    if u and not u.is_active:
        u = None
    owner = f.get('risk_owner', '').strip()[:100]
    text = f.get('mitigation', '').strip()
    due = f.get('due_date', '').strip()
    row, act = item['row'], None
    e.risk_owner = owner
    e.responsible_id = u.id if u else None
    e.department_id = f.get('department_id', type=int) or None
    e.updated_at = datetime.utcnow()
    if row and text:
        if text != (row.further_mitigations or ''):
            history(rid, 'Mitigation updated', text)
            row.further_mitigations = text
        mit, act = ensure_action(row, text, item['mit'].responsible_manager if item['mit'] else '', due)
        if u and act.status != 'Closed':
            name = person(u)
            found = task_module.find_user(name)
            mit.responsible_manager = name
            act.owner = name
            act.sag_member = name if found and found.id == u.id else u.username
            act.department_id = u.department_id or act.department_id
        if due and act.status != 'Closed':
            act.due_date = mit.due_date = due
    after = (e.risk_owner or '', e.responsible_id, e.department_id)
    if before != after:
        history(rid, 'Assignment', f'Owner: {owner or "—"}; responsible manager: {person(u) or "—"}')
    db.session.commit()
    task_module.process_pending()
    if u and act is None:
        flash('Saved. No task was sent because there is no mitigation measure to carry out.', 'success')
    elif u and due == '' and not act.due_date:
        flash(f'Saved and assigned to {person(u)}. Add a due date so the task can be followed up.', 'success')
    else:
        flash('Saved.' + (f' {person(u)} has the mitigation in My Tasks.' if u else ''), 'success')
    return redirect(url_for('risk_register_detail', rid=rid))


def closing_blocks(item):
    blocks = []
    if not item['rr']:
        blocks.append('Residual risk has not been assessed.')
    if item['tr'] == 'INTOLERABLE':
        blocks.append('Residual risk is still intolerable.')
    if item['implementation'] not in ('', 'Implemented', 'Completed'):
        blocks.append(f'Mitigation is "{item["implementation"]}". It must be implemented and accepted first.')
    return blocks


def _save_evidence(rid):
    for f in request.files.getlist('evidence'):
        name = (f.filename or '').replace('\\', '/').split('/')[-1].strip()
        if not name:
            continue
        ext = name.rsplit('.', 1)[-1].lower() if '.' in name else ''
        data = f.read()
        if ext not in task_module.ALLOWED_EXT or len(data) > 5 * 1024 * 1024:
            flash(f'{name} was not attached (type not allowed or over 5 MB).', 'error')
            continue
        db.session.add(AuditFile(audit_id='', entity='risk', entity_id=rid, filename=name[:200],
                                 content_type=(f.mimetype or '')[:100], data=data, uploaded_by=actor()))


def close(rid):
    item = one(rid)
    comments = request.form.get('comments', '').strip()
    blocks = closing_blocks(item)
    me = task_module.me()
    if me and item['manager_id'] == me.id:
        blocks.append('The responsible manager cannot verify and close their own mitigation.')
    if not comments:
        blocks.append('Write how the controls were verified.')
    if item['closure'] == 'Closed':
        blocks = ['This risk is already closed.']
    if blocks:
        flash('Not closed. ' + ' '.join(blocks), 'error')
        return redirect(url_for('risk_register_detail', rid=rid))
    _save_evidence(rid)
    e = entry(rid)
    e.closure_status, e.closed_by, e.closure_date = 'Closed', actor(), date.today().isoformat()
    e.closure_comments, e.updated_at = comments, datetime.utcnow()
    history(rid, 'Closed', comments)
    db.session.commit()
    flash('Risk closed.', 'success')
    return redirect(url_for('risk_register_detail', rid=rid))


def reopen(rid):
    item = one(rid)
    reason = request.form.get('comments', '').strip()
    if item['closure'] != 'Closed' or not reason:
        flash('Write why the risk is reopened.', 'error')
        return redirect(url_for('risk_register_detail', rid=rid))
    e = entry(rid)
    history(rid, 'Reopened', f'{reason} (was closed by {e.closed_by} on {e.closure_date})')
    e.closure_status, e.updated_at = 'Reopened', datetime.utcnow()
    e.closed_by = e.closure_date = e.closure_comments = None
    db.session.commit()
    flash('Risk reopened.', 'success')
    return redirect(url_for('risk_register_detail', rid=rid))


def evidence(rid, fid):
    item = one(rid)
    rec = next((x for x in _files_of(item) if x.id == fid), None) or abort(404)
    resp = send_file(io.BytesIO(rec.data), mimetype=rec.content_type or 'application/octet-stream',
                     as_attachment=True, download_name=rec.filename)
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    return resp


EXPORT = [('SEQ', None), ('Risk ID', 'id'), ('Type of Activity', 'activity'), ('Department', 'department'),
          ('Generic Hazard', 'generic'), ('Specific Components', 'specific'), ('Consequences', 'consequences'),
          ('Initial L', 'li'), ('Initial S', 'si'), ('Initial Risk Index', 'ri'),
          ('Existing Controls (Existing Barriers)', 'controls'), ('Further Mitigation Measures', 'mitigation'),
          ('Residual L', 'lr'), ('Residual S', 'sr'), ('Residual Risk Index', 'rr'), ('Risk Owner', 'owner'),
          ('Responsible Manager', 'manager'), ('Mitigation Implementation Status', 'implementation'),
          ('Closure Status', 'closure'), ('Last Updated', 'updated')]


def export():
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    wb = Workbook()
    ws = wb.active
    ws.title = 'Risk Register'
    ws.append([h for h, _ in EXPORT])
    for n, x in enumerate(register({k: request.args.get(k, '') for k in ('dept', 'tolerance', 'source')}), 1):
        line = []
        for _, key in EXPORT:
            v = n if key is None else x[key]
            if key == 'controls':
                v = '\n'.join(v)
            elif key == 'updated':
                v = v.strftime('%Y-%m-%d') if v else ''
            if isinstance(v, str) and v[:1] in ('=', '+', '-', '@'):
                v = "'" + v                      # never let typed text run as a formula
            line.append(v)
        ws.append(line)
    for i, cell in enumerate(ws[1]):
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='0F1C3F')
        ws.column_dimensions[cell.column_letter].width = 8 if i in (0, 7, 8, 9, 12, 13, 14) else 26
    for r in ws.iter_rows():
        for cell in r:
            cell.alignment = Alignment(wrap_text=True, vertical='top')
    ws.freeze_panes = 'C2'
    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    return send_file(out, as_attachment=True, download_name=f'risk_register_{date.today().isoformat()}.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


_SAVE = re.compile(r'^/risk-assessments/(?P<ra>[^/]+)/(?P<what>.+)$')
_WIZARD = re.compile(r'^/ra-wizard/(?P<hid>[^/]+)/step/\d+$')


def init_app(app, new_id, get_tolerance, is_scoped, user_dept_id, require_login):
    global _new_id, _get_tolerance, _is_scoped, _user_dept_id
    _new_id, _get_tolerance, _is_scoped, _user_dept_id = new_id, get_tolerance, is_scoped, user_dept_id
    for rule, endpoint, view, methods in (
            ('/risk-register', 'risk_register', register_page, ['GET']),
            ('/risk-register/export-excel', 'risk_register_export', export, ['GET']),
            ('/risk-register/<rid>', 'risk_register_detail', detail_page, ['GET']),
            ('/risk-register/<rid>/assign', 'risk_register_assign', assign, ['POST']),
            ('/risk-register/<rid>/close', 'risk_register_close', close, ['POST']),
            ('/risk-register/<rid>/reopen', 'risk_register_reopen', reopen, ['POST']),
            ('/risk-register/<rid>/file/<int:fid>', 'risk_register_file', evidence, ['GET'])):
        app.add_url_rule(rule, endpoint, require_login(view), methods=methods)

    app.add_template_global(lambda: sorted({person(u) for u in User.query.filter(User.is_active.is_(True)).all()}),
                            'people_names')

    @app.after_request
    def keep_register_in_step(response):
        if request.method != 'POST' or response.status_code >= 400:
            return response
        try:
            ra_id = row_id = None
            path = request.path
            m = _SAVE.match(path)
            if path == '/risk-assessments/new':
                found = re.search(r'/risk-assessments/([^/]+)/assign-sag', response.headers.get('Location', ''))
                ra_id = found.group(1) if found else None
            elif m:
                ra_id = m.group('ra')
                edit = re.match(r'rows/(\d+)/edit$', m.group('what'))
                row_id = int(edit.group(1)) if edit else None
                if m.group('what') == 'reassess':
                    old = RiskAssessment.query.filter_by(parent_ra_id=ra_id).order_by(
                        RiskAssessment.created_at.desc()).first()
                    ra_id = old.id if old else None
            elif _WIZARD.match(path):
                ra = RiskAssessment.query.filter_by(hazard_id=_WIZARD.match(path).group('hid')).first()
                ra_id = ra.id if ra else None
            if ra_id:
                after_assessment_save(ra_id, row_id)
                task_module.process_pending()
        except Exception:
            db.session.rollback()
            app.logger.exception('risk register sync failed')
        return response
