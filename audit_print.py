"""Audit report and audit finding report, laid out like the company audit checklist form.

A4 landscape, three-part header on every page, repeated table headings, Page X / Y.
Reads stored records only: nothing here writes to the database.
"""
import io
import os
from datetime import datetime
from types import SimpleNamespace

from reportlab.lib.colors import HexColor, white
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import CondPageBreak, Image, KeepTogether, LongTable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from sqlalchemy import or_

import audit_module as am
from models import Action, AuditAction, AuditChecklist, AuditFile, AuditQuestion, Department, User
from printing.components import NOT_RECORDED, clean, d

PAGE_W, PAGE_H = landscape(A4)
MARGIN = 12 * mm
W = PAGE_W - 2 * MARGIN                     # 273 mm
DARK, BAND, HEAD, LINE, INK = (HexColor(c) for c in ('#404040', '#E7E7E7', '#F3F3F3', '#BFBFBF', '#111111'))
# Full AviaS logo for dark backgrounds, and the box its artwork occupies inside the 1751 x 898 file
LOGO = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static', 'avias-banner-dark.png')
LOGO_SIZE, LOGO_ART = (1751, 898), (134, 230, 1600, 722)
NAVY = HexColor('#010D23')                    # the logo file's own background

CELL = ParagraphStyle('cell', fontName='B612', fontSize=7.6, leading=10, textColor=INK, splitLongWords=1)
LABEL = ParagraphStyle('label', parent=CELL, fontName='B612-Bold')
TITLE = ParagraphStyle('title', parent=CELL, fontName='B612', fontSize=13, leading=17, alignment=1)
DARKBAR = ParagraphStyle('dark', parent=CELL, fontName='B612-Bold', fontSize=8.5, leading=11, alignment=1,
                         textColor=white)
SECTION = ParagraphStyle('section', parent=CELL, fontName='B612-Bold', fontSize=9.5, leading=13, alignment=1)


def P(value, style=CELL):
    text = str(value if value is not None else '').strip()
    if not text or text == '—':
        return Paragraph(f'<font color="#6b6b6b">{NOT_RECORDED}</font>', style)
    return Paragraph(clean(text), style)


def _table(rows, widths, style, repeat=0, kind=LongTable):
    # a row is only broken across pages when its text is too long to be moved whole
    long_text = any(len(getattr(cell, 'text', '')) > 900 for row in rows for cell in row)
    t = kind(rows, colWidths=[w * mm for w in widths], repeatRows=repeat, splitByRow=1,
                  splitInRow=int(long_text))
    t.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'TOP'), ('GRID', (0, 0), (-1, -1), 0.5, LINE),
                           ('LEFTPADDING', (0, 0), (-1, -1), 4), ('RIGHTPADDING', (0, 0), (-1, -1), 4),
                           ('TOPPADDING', (0, 0), (-1, -1), 3.5), ('BOTTOMPADDING', (0, 0), (-1, -1), 4)] + style))
    return t


def bar(text, dark=False):
    t = Table([[Paragraph(clean(text), DARKBAR if dark else SECTION)]], colWidths=[W])
    t.setStyle(TableStyle([('BACKGROUND', (0, 0), (-1, -1), DARK if dark else BAND),
                           ('TOPPADDING', (0, 0), (-1, -1), 6), ('BOTTOMPADDING', (0, 0), (-1, -1), 8)]))
    return t


def section(title, *parts):
    """A titled table; the title repeats on every page it continues onto.

    A text too long for one page gets a table of its own, so it can run on across pages without gaps.
    """
    out, rows, style = [Spacer(1, 4 * mm), CondPageBreak(34 * mm)], [], []

    def flush():
        if rows:                                # Table, not LongTable: it measures the merged cells correctly
            out.append(_table(rows[:], [38, 98.5, 38, 98.5], style[:], repeat=int(len(out) == 2), kind=Table))
            rows.clear()
            style.clear()

    rows.append([Paragraph(clean(title), SECTION), '', '', ''])
    style += [('SPAN', (0, 0), (-1, 0)), ('BACKGROUND', (0, 0), (-1, 0), BAND),
              ('TOPPADDING', (0, 0), (-1, 0), 6), ('BOTTOMPADDING', (0, 0), (-1, 0), 8)]
    for row in (row for part in parts for row in part):
        if len(row) == 2 and len(row[1].text) > 900:
            flush()
            out.append(_table([row], [38, 235], [('BACKGROUND', (0, 0), (0, 0), HEAD)]))
            continue
        n = len(rows)
        style.append(('BACKGROUND', (0, n), (0, n), HEAD))
        if len(row) == 2:                       # label and full-width value
            style.append(('SPAN', (1, n), (3, n)))
            row = row + ['', '']
        elif row[2]:
            style.append(('BACKGROUND', (2, n), (2, n), HEAD))
        rows.append(row)
    flush()
    return out


def pairs(items):
    """Label / value fields, two to a row."""
    items = list(items) + ([('', '')] if len(items) % 2 else [])
    return [[P(a[0], LABEL), P(a[1])] + ([P(b[0], LABEL), P(b[1])] if b[0] else ['', ''])
            for a, b in zip(items[::2], items[1::2])]


def fields(items):
    """Label / full-width value, for long text. Text is printed complete."""
    return [[P(k, LABEL), P(v)] for k, v in items]


def grid(title, heads, rows, widths):
    """A table whose section bar and column headings repeat on every page it continues onto."""
    body = [[Paragraph(clean(title), SECTION)] + [''] * (len(heads) - 1), [P(h, LABEL) for h in heads]] + rows
    if not rows:
        body.append([Paragraph('None recorded.', CELL)] + [''] * (len(heads) - 1))
    style = [('SPAN', (0, 0), (-1, 0)), ('BACKGROUND', (0, 0), (-1, 0), BAND), ('BACKGROUND', (0, 1), (-1, 1), HEAD)]
    if not rows:
        style.append(('SPAN', (0, 2), (-1, 2)))
    return [Spacer(1, 4 * mm), CondPageBreak(34 * mm), _table(body, widths, style, repeat=2)]


def _files(audit_id, entity, entity_id):
    return AuditFile.query.filter_by(audit_id=audit_id, entity=entity, entity_id=str(entity_id)) \
        .order_by(AuditFile.uploaded_at, AuditFile.id).all()


def _names(files):
    return '\n'.join(f.filename for f in files)


def _result(item):
    result = am.item_result(item)
    short = {'Compliant': 'Yes', 'Non-compliant': 'No', 'Not Applicable': 'N/A'}.get(result)
    return f'{result} ({short})' if short else (result or 'Not answered')


def _join(*parts):
    return '\n'.join(str(p) for p in parts if p)


def checklist_block(s, items, title):
    links = {f.id: f.finding_ref for f in s.findings}
    every = {i.id: n for n, i in enumerate(am.checklist_items(s), 1)}
    rows = [[P(every.get(i.id)), P(i.category), P(i.reference or i.item_ref), P(i.question),
             P(_join(i.official_text, f'Standard: {i.standard}' if i.standard else '')),
             P(_join(i.evidence, i.evidence_filename, _names(_files(s.id, 'checklist', i.id)))),
             P(i.comment), P(_join(_result(i), links.get(i.linked_finding_id)))] for i in items]
    return grid(title, ['No', 'Section / category', 'Reference', 'Checklist question', 'Requirement text',
                        'Objective evidence and files', 'Auditor comment', 'Response'],
                rows, [9, 28, 23, 60, 55, 39, 36, 23])


def _checklist_item(s, f):
    q = AuditChecklist.query.filter_by(schedule_id=s.id)
    return (q.filter_by(id=f.checklist_id).first() if f.checklist_id else None) \
        or q.filter_by(linked_finding_id=f.id).first()


def _old_files(f):
    """File names kept on the finding itself by the earlier audit screens."""
    return '\n'.join(n.strip() for n in (f.evidence_files or '').split(',') if n.strip())


def linked_actions(f):
    """Action records that point to this finding. Findings from the current screens have none, so nothing prints."""
    ref, out = f.finding_ref or f.id, []

    def add(kind, a, top, texts):
        texts = [(k, v) for k, v in texts if v]
        out.extend(section(f'{ref} - {kind} {a.id}', pairs(top), *([fields(texts)] if texts else [])))

    for a in Action.query.filter(or_(Action.id == f.linked_action_id, Action.linked_ref_id == f.id)) \
            .order_by(Action.created_at, Action.id):
        add('Linked action', a, [
            ('Responsible person', a.owner), ('Due date', d(a.due_date)), ('Current status', a.status),
            ('Priority', a.priority), ('Implementation date', d(a.implementation_date)),
            ('Closed on', d(a.closed_date)), ('Closed by', a.closure_by), ('Verified by', a.verified_by),
            ('Verification date', d(a.verified_date)), ('Effectiveness result', a.effectiveness)], [
            ('Action description', a.description), ('Corrective action', a.corrective_description),
            ('Implementation details', a.mitigation_description),
            ('Supporting evidence', _join(a.evidence, a.evidence_filename)),
            ('Verification comments', a.safety_review_notes), ('Effectiveness review', a.effectiveness_review),
            ('Follow-up notes', a.follow_up_notes)])
    for a in AuditAction.query.filter_by(finding_id=f.id).order_by(AuditAction.created_at, AuditAction.id):
        add('Audit action', a, [
            ('Action type', a.action_type), ('Responsible person', a.owner), ('Due date', d(a.due_date)),
            ('Priority', a.priority), ('Current status', a.status), ('Closed on', d(a.closed_date)),
            ('Verified by', a.verified_by), ('Verification date', d(a.verification_date)),
            ('Effectiveness result', a.effectiveness)], [
            ('Action description', a.description), ('Implementation details', a.implementation_notes),
            ('Effectiveness review', a.effectiveness_notes), ('Reason reopened', a.reopen_reason)])
    return out


def finding_block(s, f):
    """Everything stored about one finding: detail, action, evidence, verification, closure and history."""
    item = _checklist_item(s, f)
    dept = Department.query.get(f.responsible_dept_id) if f.responsible_dept_id else None
    dept = dept.name if dept else f.assigned_dept
    manager = am.user_name(f.responsible_id) if f.responsible_id else f.assigned_to
    ref = f.finding_ref or f.id
    kind = f.record_type or 'Finding'
    out = section(f'{ref} - {kind} details', pairs([
        ('Finding reference', ref), ('Record type', kind),
        ('Finding title', f.finding_title or f.question_text), ('Classification', f.severity),
        ('Category', f.category or (item.category if item else '')), ('Priority', f.priority),
        ('Raised on', d(f.created_at)), ('Current status', am.status_label(f))]), fields([
            ('Finding description', f.description or f.auditor_comment),
            ('Applicable requirement', _join(f.question_ref or f.standard_ref, f.requirement, f.official_text)),
            ('Non-compliance details', f.auditor_comment or f.description),
            ('Objective evidence', f.evidence),
            ('Auditor observations', _join(item.comment if item else '', f.investigation_notes))]))

    whys = '\n'.join(f'Why {n}: {w}' for n, w in enumerate(am.whys_of(f), 1) if w)
    out += section(f'{ref} - Root cause analysis', fields([
            ('Root cause analysis (5 Whys)', whys),
            ('Root cause', f.root_cause),
            ('Contributing factors', f.contributing_factors),
            ('Analysis comments', f.rca_comments)]))
    out += section(f'{ref} - Corrective action plan', pairs([
        ('Action reference', f.linked_action_id or f'Held in finding {ref}'),
        ('Responsible person', f.action_owner or f.cap_responsible or manager),
        ('Responsible manager', manager), ('Responsible department', dept),
        ('Assigned on', d(f.assigned_date)), ('Due date', d(f.cap_due_date)),
        ('Target completion', d(f.action_target_date)), ('Priority', f.priority),
        ('Plan submitted', d(f.cap_submitted_at, True)),
        ('Shared with', ', '.join(am.user_name(i) for i in am.shared_ids(f)))]), fields([
            ('Immediate correction', f.immediate_action),
            ('Corrective action', _join(f.corrective_action, f.longterm_action)),
            ('Preventive action', f.preventive_action)]))
    out += linked_actions(f)
    out += section(f'{ref} - Documentation and implementation status', pairs([
        ('Auditor assessment', f.doc_impl or 'Not assessed'), ('Implementation status', f.impl_status)]), fields([
            ('Implementation description', f.action_description),
            ('Supporting documentation', _join(_names(_files(s.id, 'finding', f.id)), _old_files(f))),
            ('Verification comments', f.review_notes)]))

    files = _files(s.id, 'finding', f.id)
    out += grid(f'{ref} - Supporting evidence and attachments', ['No', 'File name', 'Uploaded by', 'Uploaded on'],
                [[P(n), P(x.filename), P(x.uploaded_by), P(d(x.uploaded_at, True))]
                 for n, x in enumerate(files, 1)], [12, 171, 50, 40])
    for x in files:
        if x.filename.rsplit('.', 1)[-1].lower() in ('png', 'jpg', 'jpeg'):
            try:
                data = x.data
                iw, ih = ImageReader(io.BytesIO(data)).getSize()
                k = min(150 * mm / iw, 95 * mm / ih, 1)
                out.append(KeepTogether([Spacer(1, 3 * mm), P(f'Attachment: {x.filename}', LABEL), Spacer(1, 1 * mm),
                                         Image(io.BytesIO(data), width=iw * k, height=ih * k, hAlign='LEFT')]))
            except Exception:                                    # a damaged picture stays listed by name
                out += [P(f'{x.filename}: the picture could not be shown.')]

    out += section(f'{ref} - Verification and closure', pairs([
        ('Reviewed by', f.reviewed_by), ('Review date', d(f.review_date)),
        ('Effectiveness result', f.effectiveness_result), ('Verified by', f.effectiveness_by),
        ('Verification date', d(f.effectiveness_date)), ('Closed by', f.closure_verified_by),
        ('Closure date', d(f.closure_date)), ('Final status', am.status_label(f))]), fields([
            ('Submitted evidence', _join(_names(files), _old_files(f))),
            ('Verification comments', f.review_notes),
            ('Returned with comments', f.revision_reason),
            ('Effectiveness review', f.effectiveness_notes),
            ('Closure comments', f.closure_notes)]))

    return out


def _standards(s, items):
    """Every standard recorded for the audit: plan, audit and checklist lines, each named once."""
    plan = s.plan
    names = [plan.audit_criteria if plan else '', plan.standard if plan else '', s.standard]
    names += [i.standard for i in items]
    return ', '.join(dict.fromkeys(x for x in names if x))


def audit_info(s):
    plan = s.plan
    form = ' / '.join(x for x in (am.setting('checklist_doc_ref'), am.setting('checklist_revision')) if x)
    month = f'{am.MONTHS[s.plan.month - 1]} {s.plan.year}' if s.plan and s.plan.month else ''
    title = s.title or f'{s.audit_type or ""} audit - {am.area_name(s)}'.strip()
    return section('Audit information', pairs([
        ('Company', am.setting('company_name')), ('Checklist document / revision', form),
        ('Audit reference', s.number or s.id), ('Audit title', title),
        ('Audit type', s.audit_type), ('Audited department', am.area_name(s)),
        ('Audited area', s.audited_area or am.area_name(s)), ('Location', s.location),
        ('Audit date', _join(d(s.scheduled_date), s.audit_time)), ('Planned month', month),
        ('Actual audit date', d(s.actual_date)), ('Completion date', d(s.closure_date)),
        ('Lead auditor', s.lead_auditor), ('Participating auditors', s.audit_team),
        ('Auditee', am.user_name(s.responsible_id) if s.responsible_id else ''),
        ('Auditee contact', plan.auditee_contact if plan else ''),
        ('Audit status', am.display_status(s)), ('Audit closed by', s.closed_by),
        ('Opening meeting', d(s.opening_meeting)), ('Closing meeting', d(s.closing_meeting)),
        ('Audit result', s.audit_result), ('Follow-up required', s.followup_required),
        ('Report issued', d(s.report_issued_date)), ('Issued by', s.report_issued_by)]), fields([
            ('Applicable standards and references', _standards(s, am.checklist_items(s))),
            ('Audit scope', s.scope or (plan.scope if plan else '')),
            ('Audit objectives', s.objectives or (plan.objectives if plan else '')),
            ('Audit summary', s.summary), ('Final remarks', s.final_remarks)]))


def opening_meeting(s):
    """Meeting record. The audit module does not yet capture time, place, chair, agenda or minutes."""
    plan = s.plan
    standards = [s.standard, plan.standard if plan else '', plan.audit_criteria if plan else '']
    standards += [i.standard for i in am.checklist_items(s)]
    standards = ', '.join(dict.fromkeys(x for x in standards if x))
    people = [('Lead auditor', s.lead_auditor)]
    people += [('Auditor', n.strip()) for n in (s.audit_team or '').split(',') if n.strip()]
    if s.responsible_id:
        people.append(('Auditee representative', am.user_name(s.responsible_id)))
    if plan and plan.auditee_contact:
        people.append(('Auditee contact', plan.auditee_contact))
    out = section('Opening meeting', pairs([
        ('Meeting date', d(s.opening_meeting)), ('Meeting time', ''),
        ('Meeting location', ''), ('Chairperson', '')]), fields([
            ('Audit objectives', s.objectives or (plan.objectives if plan else '')),
            ('Audit scope', s.scope or (plan.scope if plan else '')),
            ('Applicable standards and references', standards),
            ('Agenda', ''), ('Audit methodology', ''), ('Responsibilities and communication', ''),
            ('Minutes', ''), ('Additional comments', '')]))
    out += grid('Audit team and auditee (assigned to the audit; meeting attendance is not recorded)',
                ['Role', 'Name'], [[P(r), P(n)] for r, n in people if n], [90, 183])
    return out


def signatures(rows):
    return grid('Signatures', ['Role', 'Name', 'Signature', 'Date'],
                [[P(r), P(n), Spacer(1, 9 * mm), ''] for r, n in rows], [60, 90, 83, 40])


def _blank(value):
    """Checklist cells stay empty, ready for handwriting, when nothing has been recorded."""
    text = str(value or '').strip()
    return Paragraph(clean(text), CELL) if text else ''


def _saved_questions(s):
    """The department's saved checklist, for printing before it has been added to the audit. Nothing is written."""
    q = AuditQuestion.query.filter(AuditQuestion.is_active.is_(True), or_(
        AuditQuestion.department_id == s.department_id, AuditQuestion.department_id.is_(None)))
    return [SimpleNamespace(id=None, category=am.area_name(s), reference=x.reference, item_ref='',
                            question=x.question, official_text=x.official_text, standard=x.standard,
                            evidence='', evidence_filename='', comment='', result=None, response=None,
                            linked_finding_id=None) for x in q.order_by(AuditQuestion.reference, AuditQuestion.id)]


def checklist_report(s, who):
    """The checklist of one audit: blank for handwriting, or with the recorded answers. None if there is none."""
    items = am.checklist_items(s) or _saved_questions(s)
    if not items:
        return None
    plan = s.plan
    findings = {f.id: f.finding_ref for f in s.findings}
    by_item = {f.checklist_id: f.finding_ref for f in s.findings if f.checklist_id}
    rows = []
    for n, i in enumerate(items, 1):
        result = am.item_result(i)
        answer = {'Compliant': 'Yes', 'Non-compliant': 'No', 'Not Applicable': 'N/A',
                  'Observation': 'Yes\n(Observation)'}.get(result) or '[   ] Yes\n[   ] No\n[   ] N/A'
        evidence = _join(i.evidence, i.evidence_filename,
                         _names(_files(s.id, 'checklist', i.id)) if i.id else '')
        pending = not (result or evidence or i.comment)
        rows.append([P(n), P(i.category or am.area_name(s)), _blank(i.reference or i.item_ref), P(i.question),
                     _blank(_join(i.official_text, f'Standard: {i.standard}' if i.standard else '')),
                     _blank(evidence), _blank(i.comment) or (Spacer(1, 17 * mm) if pending else ''),
                     P(answer), _blank(findings.get(i.linked_finding_id) or by_item.get(i.id))])

    month = f'{am.MONTHS[plan.month - 1]} {plan.year}' if plan and plan.month else ''
    standards = _standards(s, items)
    title = s.title or f'{s.audit_type or ""} audit - {am.area_name(s)}'.strip()
    company = am.setting('company_name')
    doc_ref, revision = am.setting('checklist_doc_ref'), am.setting('checklist_revision')
    story = [bar('AUDIT CHECKLIST', dark=True), Spacer(1, 3 * mm), Paragraph(clean(title), TITLE)]
    story += section('Audit information', pairs([
        ('Company', company), ('Audit reference', s.number or s.id),
        ('Audit title', title), ('Audit type', s.audit_type),
        ('Audited department', am.area_name(s)), ('Audited area', s.audited_area or am.area_name(s)),
        ('Audit location', s.location), ('Planned audit date', _join(d(s.scheduled_date), s.audit_time) if s.scheduled_date else month),
        ('Actual audit date', d(s.actual_date)), ('Audit status', am.display_status(s)),
        ('Lead auditor', s.lead_auditor), ('Participating auditors', s.audit_team),
        ('Auditee', am.user_name(s.responsible_id) if s.responsible_id else ''),
        ('Document reference / revision', ' / '.join(x for x in (doc_ref, revision) if x))]), fields([
            ('Audit scope', s.scope), ('Audit objectives', s.objectives),
            ('Applicable standards and references', standards)]))
    story += grid('Checklist items', ['No', 'Section / category', 'Checklist reference', 'Checklist question',
                                      'Requirement text', 'Objective evidence', 'Auditor comments',
                                      'Response', 'Finding ref.'],
                  rows, [9, 23, 22, 55, 48, 37, 40, 17, 22])
    people = [('Lead auditor', s.lead_auditor)]
    people += [('Participating auditor', n.strip()) for n in (s.audit_team or '').split(',') if n.strip()]
    people += [('Auditee / department representative',
                am.user_name(s.responsible_id) if s.responsible_id else '')]
    story += grid('Signatures', ['Role', 'Name', 'Signature', 'Date'],
                  [[P(r), _blank(n), Spacer(1, 9 * mm), ''] for r, n in people], [60, 90, 83, 40])
    right = [f'Audit {s.number or s.id}', f'Issue date: {d(datetime.utcnow())}']
    if doc_ref or revision:
        right.insert(1, ' '.join(x for x in (doc_ref, f'Rev {revision}' if revision else '') if x))
    return _build(story, 'Audit Checklist', company or f'{s.number or s.id} - {am.area_name(s)}', right,
                  f'{s.number or s.id} | printed by {who} | AviaS')


def _canvas(title, subtitle, right, foot):
    class Numbered(Canvas):
        """Holds the pages back until the total is known, then stamps header and footer."""

        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.pages = []

        def showPage(self):
            self.pages.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            for state in self.pages:
                self.__dict__.update(state)
                self.frame_page(len(self.pages))
                Canvas.showPage(self)
            Canvas.save(self)

        def frame_page(self, total):
            top = PAGE_H - 9 * mm
            self.setStrokeColor(LINE)
            self.line(MARGIN, top - 21 * mm, PAGE_W - MARGIN, top - 21 * mm)
            for x in (MARGIN + W / 3, MARGIN + 2 * W / 3):
                self.line(x, top, x, top - 21 * mm)
            self.setFillColor(INK)
            self.setFont('B612-Bold', 8.5)
            self.drawString(MARGIN, top - 10 * mm, title)
            self.drawString(MARGIN, top - 14 * mm, subtitle)
            for n, line in enumerate(right):
                self.drawRightString(PAGE_W - MARGIN, top - (8 + 4 * n - 2 * (len(right) > 3)) * mm, line)
            box_x, box_y, box_w, box_h = MARGIN + W / 3 + 2 * mm, top - 20 * mm, W / 3 - 4 * mm, 19.5 * mm
            self.saveState()
            clip = self.beginPath()
            clip.rect(box_x, box_y, box_w, box_h)
            self.clipPath(clip, stroke=0, fill=0)
            self.setFillColor(NAVY)
            self.rect(box_x, box_y, box_w, box_h, stroke=0, fill=1)
            left, upper, right_, lower = LOGO_ART
            k = 17 * mm / (lower - upper)
            self.drawImage(LOGO, box_x + box_w / 2 - (left + right_) / 2 * k,
                           box_y + box_h / 2 - (LOGO_SIZE[1] - (upper + lower) / 2) * k,
                           LOGO_SIZE[0] * k, LOGO_SIZE[1] * k)
            self.restoreState()
            self.setFont('B612', 7)
            self.drawString(MARGIN, 8 * mm, foot)
            self.drawRightString(PAGE_W - MARGIN, 8 * mm, f'Page {self._pageNumber} / {total}')

    return Numbered


def _build(story, title, subtitle, right, foot):
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=(PAGE_W, PAGE_H), leftMargin=MARGIN - 6, rightMargin=MARGIN - 6,
                            topMargin=31 * mm, bottomMargin=13 * mm, title=f'{title} {subtitle}')
    doc.build(story, canvasmaker=_canvas(title, subtitle, right, foot))
    buf.seek(0)
    return buf


def _issue(s):
    return f'Issued: {d(s.report_issued_date)}' if s.report_issued_date else 'DRAFT - not yet issued'


def finding_report(s, f, who):
    """The report for one finding: its audit, the original checklist item, then the whole finding record."""
    ref = f.finding_ref or f.id
    item = _checklist_item(s, f)
    story = [bar('AUDIT FINDING REPORT', dark=True), Spacer(1, 3 * mm),
             Paragraph(clean(f'{ref} - {s.audit_type or ""} audit of {am.area_name(s)}'), TITLE)]
    story += audit_info(s)
    if item:
        story += checklist_block(s, [item], 'Original checklist item')
    else:                                       # a finding raised without a checklist line keeps its copy
        story += section('Original checklist item', fields([
            ('Section / category', f.category), ('Reference', f.question_ref or f.standard_ref),
            ('Checklist question', f.question_text), ('Requirement text', f.official_text or f.requirement),
            ('Objective evidence', f.evidence), ('Auditor comment', f.auditor_comment)]))
    story += finding_block(s, f)
    story += signatures([('Lead auditor', f.sig_auditor or s.lead_auditor),
                         ('Responsible manager', f.sig_dept_manager
                          or (am.user_name(f.responsible_id) if f.responsible_id else '')),
                         ('Safety / Quality manager', f.sig_safety_manager or '')])
    return _build(story, 'Audit Finding Report', am.setting('company_name') or f'{s.number or s.id} - {am.area_name(s)}',
                  [f'Report {ref}', f'Audit {s.number or s.id}', _issue(s), f'Printed: {d(datetime.utcnow())}'],
                  f'{ref} | {s.number or s.id} | printed by {who} | AviaS')


def audit_report(s, who):
    """The whole audit: information, the complete checklist, then every finding and observation in full."""
    items, counts = am.summary(s)
    story = [bar('AUDIT REPORT', dark=True), Spacer(1, 3 * mm),
             Paragraph(clean(f'{s.number or s.id} - {s.audit_type or ""} audit of {am.area_name(s)}'), TITLE)]
    story += audit_info(s)
    story += opening_meeting(s)
    story += grid('Checklist summary', list(counts) + ['Total'],
                  [[P(v) for v in counts.values()] + [P(len(items))]] if items else [],
                  [273 / (len(counts) + 1)] * (len(counts) + 1))
    story += checklist_block(s, items, 'Checklist items')
    records = sorted(s.findings, key=lambda f: f.finding_ref or '')
    for f in records:
        story += finding_block(s, f)
    if not records:
        story += section('Findings and observations', fields([('Findings', 'None raised.')]))
    am_user = User.query.filter_by(role=am.ROLE_AM, is_active=True).first()
    qm_user = User.query.filter_by(role=am.ROLE_QM, is_active=True).first()
    story += signatures([('Lead auditor', s.lead_auditor),
                         ('Responsible manager', am.user_name(s.responsible_id) if s.responsible_id else ''),
                         ('Quality manager', qm_user.full_name if qm_user else ''),
                         ('Accountable manager', am_user.full_name if am_user else '')])
    return _build(story, 'Audit Report', am.setting('company_name') or f'{s.number or s.id} - {am.area_name(s)}',
                  [f'Report {s.number or s.id}', _issue(s), f'Printed: {d(datetime.utcnow())}'],
                  f'{s.number or s.id} | printed by {who} | AviaS')
