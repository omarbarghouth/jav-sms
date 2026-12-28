"""Which records belong together, and which of them this person may open.

Only stored links are followed (keys and record ids). Nothing is matched by name or description,
except the assignee name an account already uses to reach its own actions.
"""
from flask import session

from types import SimpleNamespace
import ra_responsibilities
import rbac
import risk_register
from models import (db, Action, ASRReport, Hazard, HazardReport, Investigation, RAAssignment, RiskAcceptance,
                    RiskAssessment, RiskHistory, RiskRegisterEntry, Risk, TaskAssignment, TaskEvent, User)

PATHS = {HazardReport: '/hazard-reports/', ASRReport: '/asr/', Hazard: '/hazard-log/',
         RiskAssessment: '/risk-assessments/', Action: '/actions/', Investigation: '/investigations/',
         Risk: '/risk-register/'}
NO_ACCESS = 'Not included: no access'


def may_open(rec):
    """The same rule as the record's own page: the permission, then the department."""
    import app as A
    if rec is None:
        return False
    path = f'{PATHS[type(rec)]}{rec.id}'
    if not rbac.allowed(path, 'GET'):
        return False
    if not A._is_scoped():
        return True
    me = User.query.filter_by(username=session.get('admin_user')).first()
    names = {n for n in (session.get('admin_user'), session.get('admin_name')) if n}
    return A._record_department(rec) in rbac.managed_departments(me) or A._named_on(rec, names)


class Chain:
    """The records of one hazard. Each list holds what exists; `hidden` holds what may not be shown."""

    def __init__(self):
        self.hazard = None
        self.reports, self.risks, self.actions, self.investigations = [], [], [], []
        self.assessments = []          # current first, then earlier revisions
        self.acceptances = []
        self.hidden = []               # (kind, reference)
        self.other_hazards = []

    def allow(self, rec, kind, ref=None):
        if rec is None:
            return False
        if may_open(rec):
            return True
        entry = (kind, ref or str(rec.id))
        if entry not in self.hidden:
            self.hidden.append(entry)
        return False

    @property
    def assessment(self):
        return self.assessments[0] if self.assessments else None


def _current_assessment(hazard_id):
    ra = RiskAssessment.query.filter_by(hazard_id=hazard_id).order_by(RiskAssessment.created_at.desc()).first()
    seen = set()
    while ra and ra.id not in seen:          # follow to the newest revision
        seen.add(ra.id)
        newer = RiskAssessment.query.filter_by(parent_ra_id=ra.id).first()
        if not newer:
            break
        ra = newer
    return ra


def assessment_actions(lineage):
    """Actions raised from these assessment revisions, in mitigation order."""
    out, ids = [], [r.id for r in lineage]
    for ra in lineage[:1]:
        for row in ra.rows:
            _, act = ra_responsibilities.linked_action(row)
            if act:
                out.append(act)
    for ra in lineage:
        for m in ra.mitigations:
            act = db.session.get(Action, m.action_id) if m.action_id else None
            if act:
                out.append(act)
    if ids:
        out += Action.query.filter(db.or_(
            db.and_(Action.source == 'Risk Assessment', Action.linked_ref_id.in_(ids)),
            Action.linked_ra_id.in_(ids))).all()
    return out


def hazard_of_action(act):
    if act.hazard_id:
        return db.session.get(Hazard, act.hazard_id)
    for rid in (act.linked_ra_id, act.linked_ref_id):
        ra = db.session.get(RiskAssessment, rid) if rid else None
        if ra and ra.hazard:
            return ra.hazard
    rep = db.session.get(HazardReport, act.linked_ref_id) if act.linked_ref_id else None
    return db.session.get(Hazard, rep.hazard_id) if rep and rep.hazard_id else None


def chain(hazard=None, report=None, assessment=None):
    """Everything linked to one hazard, filtered by what the signed-in person may open."""
    c = Chain()
    if hazard is None and report is not None and report.hazard_id:
        hazard = db.session.get(Hazard, report.hazard_id)
    if hazard is None and assessment is not None:
        hazard = assessment.hazard
    reports, asrs, investigations, actions, risks = [], [], [], [], []
    if hazard is not None and c.allow(hazard, 'Hazard'):
        c.hazard = hazard
    if hazard is not None:
        reports = HazardReport.query.filter_by(hazard_id=hazard.id).order_by(HazardReport.created_at).all()
        asrs = ASRReport.query.filter_by(hazard_id=hazard.id).all()
        investigations = Investigation.query.filter_by(hazard_id=hazard.id).all()
        risks = list(Risk.query.filter_by(hazard_id=hazard.id).order_by(Risk.created_at).all())
        actions = list(Action.query.filter_by(hazard_id=hazard.id).all())
    if report is not None and report not in reports:
        reports.append(report)
    ra = assessment or (_current_assessment(hazard.id) if hazard is not None else None)
    lineage = risk_register._lineage(ra) if ra is not None else []
    for r in lineage:
        if c.allow(r, 'Risk assessment', r.control_number or r.id):
            c.assessments.append(r)
    for row in (ra.rows if ra is not None else []):
        risk = db.session.get(Risk, row.risk_id) if row.risk_id else None
        if risk and risk not in risks:
            if hazard is not None and risk.hazard_id != hazard.id:
                c.other_hazards.append(risk.hazard_id)
            else:
                risks.append(risk)
    actions += assessment_actions(lineage)
    for rep in reports:
        actions += Action.query.filter(Action.linked_ref_id == rep.id).all()
    if risks:
        actions += Action.query.filter(Action.linked_risk_id.in_([r.id for r in risks])).all()
    c.reports = [r for r in reports if c.allow(r, 'Hazard report')]
    c.reports += [r for r in asrs if c.allow(r, 'Air safety report')]
    c.investigations = [i for i in investigations if c.allow(i, 'Investigation')]
    c.risks = [r for r in risks if c.allow(r, 'Risk')]
    seen = set()
    for a in actions:
        if a.id in seen:
            continue
        seen.add(a.id)
        if c.allow(a, 'Action'):
            c.actions.append(a)
    c.actions.sort(key=lambda a: (a.created_at or 0, a.id) if a.created_at else (__import__('datetime').datetime.min, a.id))
    if c.risks:
        c.acceptances = RiskAcceptance.query.filter(RiskAcceptance.risk_id.in_([r.id for r in c.risks])).all()
    return c


def register_entries(risks):
    return {r.id: db.session.get(RiskRegisterEntry, r.id) for r in risks}


def risk_history(risks):
    ids = [r.id for r in risks]
    return RiskHistory.query.filter(RiskHistory.risk_id.in_(ids)).order_by(RiskHistory.at).all() if ids else []


def tasks_for_action(act):
    """The action's own tasks, and the assessment task that carried it."""
    out = list(TaskAssignment.query.filter_by(source_type='action', source_id=act.id).all())
    for m in __import__('models').RAMitigation.query.filter_by(action_id=act.id).all():
        out += tasks_for_assessment(db.session.get(RiskAssessment, m.assessment_id))
    seen, unique = set(), []
    for t in out:
        if t.id not in seen:
            seen.add(t.id)
            unique.append(t)
    return unique


def tasks_for_assessment(ra):
    if ra is None:
        return []
    ids = [str(a.id) for r in risk_register._lineage(ra)
           for a in RAAssignment.query.filter_by(assessment_id=r.id).all()]
    if not ids:
        return []
    return TaskAssignment.query.filter(TaskAssignment.source_type == 'ra', TaskAssignment.source_id.in_(ids)).all()


def decisions(task, act_id=None):
    """Events of a task in order, with per-measure decisions read as Accepted or Returned.

    For one action only its own measure decisions count; the task-level entry written together with a
    measure decision is left out so nothing is counted twice.
    """
    events = TaskEvent.query.filter_by(task_id=task.id).order_by(TaskEvent.at, TaskEvent.id).all()
    measure = [e for e in events if e.event in ('Measure approved', 'Measure returned')]
    out = []
    for e in events:
        if e.event in ('Measure approved', 'Measure returned'):
            ref, _, note_ = (e.detail or '').partition(':')
            if act_id and ref.strip() != act_id:
                continue
            out.append(SimpleNamespace(id=e.id, at=e.at, by=e.by, detail=note_.strip(),
                                       event='Accepted' if e.event == 'Measure approved' else 'Returned'))
        elif e.event in ('Accepted', 'Returned') and any(abs((e.at - m.at).total_seconds()) < 2 for m in measure):
            continue
        else:
            out.append(e)
    return out

