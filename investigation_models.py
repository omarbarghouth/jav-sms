"""New tables of the Investigation module (Part 1). Additive: no existing table is changed.

db.create_all() creates them at start-up. Only InvestigationDetail (cancellation)
and InvestigationTeam (access) are used in Part 1; the rest are filled by later parts.
"""
from datetime import datetime

from models import db


def _key():
    return db.Column(db.Integer, primary_key=True)


def _investigation(**kw):
    return db.Column(db.String(30), db.ForeignKey('investigations.id'), nullable=False, **kw)


def _user():
    return db.Column(db.Integer, db.ForeignKey('users.id'))


def _text():
    return db.Column(db.Text)


def _str(n=200):
    return db.Column(db.String(n))


def _when():
    return db.Column(db.DateTime, default=datetime.utcnow)


class InvestigationDetail(db.Model):
    """One per investigation: what the old table has no place for."""
    __tablename__ = 'investigation_details'
    id = _key()
    investigation_id = _investigation(unique=True)
    source_type, source_ref = _str(30), _str(50)
    lead_user_id = _user()
    priority, start_date = _str(10), _str(20)
    assessment, plan, risk_decision, closure = _text(), _text(), _text(), _text()   # JSON
    cancel_reason = _text()
    cancelled_by = _str(100)
    cancelled_at = db.Column(db.DateTime)
    created_at = _when()


class InvestigationTeam(db.Model):
    __tablename__ = 'investigation_team'
    id = _key()
    investigation_id = _investigation(index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    created_at = _when()
    __table_args__ = (db.UniqueConstraint('investigation_id', 'user_id', name='uq_investigation_team'),)


class InvestigationEvidence(db.Model):
    """Register entry. The files themselves stay in AuditFile and are never overwritten."""
    __tablename__ = 'investigation_evidence'
    id = _key()
    investigation_id = _investigation(index=True)
    ref, title, category = _str(30), _str(), _str(60)
    description, comments = _text(), _text()
    source, collected_on, collected_by = _str(), _str(20), _str(100)
    review_status = _str(30)
    version = db.Column(db.Integer, default=1)
    replaces_id = db.Column(db.Integer)
    created_at = _when()


class InvestigationLogEntry(db.Model):
    """Factual event reconstruction."""
    __tablename__ = 'investigation_events_log'
    id = _key()
    investigation_id = _investigation(index=True)
    occurred_on, occurred_at = _str(20), _str(10)
    event, comments = _text(), _text()
    source = _str()
    verified = db.Column(db.Boolean, default=False)
    created_by = _str(100)
    created_at = _when()


class InvestigationFinding(db.Model):
    __tablename__ = 'investigation_findings'
    id = _key()
    investigation_id = _investigation(index=True)
    ref, title, category = _str(30), _str(), _str(60)
    description, impact, comments = _text(), _text(), _text()
    hazard_id, risk_ref = _str(30), _str(50)
    action_needed = db.Column(db.Boolean)
    created_at = _when()


class InvestigationCause(db.Model):
    __tablename__ = 'investigation_causes'
    id = _key()
    investigation_id = _investigation(index=True)
    kind, method = _str(30), _str(40)
    description, conclusion = _text(), _text()
    reviewed_by = _str(100)
    reviewed_at = db.Column(db.DateTime)
    created_at = _when()


class InvestigationLink(db.Model):
    """Evidence to finding, cause or timeline entry; action to finding or cause."""
    __tablename__ = 'investigation_links'
    id = _key()
    investigation_id = _investigation(index=True)
    from_kind, from_id = _str(20), _str(50)
    to_kind, to_id = _str(20), _str(50)
    created_at = _when()


class InvestigationActionDetail(db.Model):
    __tablename__ = 'investigation_action_details'
    id = _key()
    investigation_id = _investigation(index=True)
    action_id = db.Column(db.String(30), nullable=False, unique=True)
    title = _str()
    manager_user_id, owner_user_id = _user(), _user()
    expected_outcome, instructions, deliverables = _text(), _text(), _text()
    required_evidence, verification_criteria, effectiveness_criteria = _text(), _text(), _text()
    created_at = _when()


class ActionVerification(db.Model):
    """Implementation and effectiveness reviews; every round is kept."""
    __tablename__ = 'action_verifications'
    id = _key()
    action_id = db.Column(db.String(30), nullable=False, index=True)
    investigation_id = _str(30)
    kind, method, result = _str(20), _str(), _str(40)   # implementation | effectiveness
    findings, evidence_reviewed, comments, indicators = _text(), _text(), _text(), _text()
    monitoring_period = _str(60)
    reviewed_on, reviewed_by = _str(20), _str(100)
    created_at = _when()
