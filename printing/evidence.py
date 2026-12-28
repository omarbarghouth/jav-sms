"""The evidence register of a report, and the pages of the files that can be printed."""
import io
import os
from datetime import datetime

from flask import current_app

import storage
from models import db, AuditFile
from . import records

# limits of the free hosting plan; anything over them is listed, never dropped
MAX_BYTES = 30 * 1024 * 1024
MAX_PDF_PAGES = 60


class Item:
    number = ''

    def __init__(self, name, related, uploaded_by, uploaded_at, rec=None, data=None, problem=''):
        self.name, self.related, self.uploaded_by, self.uploaded_at = name, [related], uploaded_by, uploaded_at
        self.rec, self.problem, self._data = rec, problem, data
        self.verification, self.printed = 'Reference only', ''
        ext = name.rsplit('.', 1)[-1].lower() if '.' in name else ''
        self.kind = {'pdf': 'PDF', 'png': 'Image', 'jpg': 'Image', 'jpeg': 'Image', 'gif': 'Image', 'bmp': 'Image',
                     'doc': 'Word', 'docx': 'Word', 'xls': 'Excel', 'xlsx': 'Excel', 'csv': 'CSV',
                     'txt': 'Text', 'zip': 'Archive', 'mp4': 'Video', 'mov': 'Video'}.get(ext, ext.upper() or 'File')

    def data(self):
        if self._data is None and self.rec is not None:
            try:
                self._data = storage.content(self.rec)
            except storage.Unavailable as e:
                self.problem = f'File not available. {e}'
        return self._data


def _review_result(task, uploaded_at, act_id=None):
    """A file takes the result of the review it was submitted with."""
    events = records.decisions(task, act_id)
    after = [e for e in events if uploaded_at is None or e.at >= uploaded_at]
    for e in after:
        if e.event in ('Accepted', 'Returned'):
            return f'{e.event} {e.at.strftime("%d %b %Y")}'
    if any(e.event == 'Submitted' for e in after):
        return 'Awaiting review'
    return 'Not yet submitted'


def collect(actions=(), assessments=(), reports=(), risks=()):
    """Files held on records the caller has already been allowed to open."""
    items, by_id, names = [], {}, set()

    def add(rec, related, task=None):
        if rec.id in by_id:
            if related not in by_id[rec.id].related:
                by_id[rec.id].related.append(related)
            return
        item = Item(rec.filename or 'file', related, rec.uploaded_by or '', rec.uploaded_at, rec=rec)
        if task is not None:
            item.verification = _review_result(task, rec.uploaded_at,
                                              rec.entity_id if rec.entity in ('measure', 'action') else None)
        by_id[rec.id] = item
        items.append(item)

    def files(entity, ids):
        ids = [str(i) for i in ids]
        if not ids:
            return []
        return AuditFile.query.filter(AuditFile.entity == entity, AuditFile.entity_id.in_(ids)) \
            .order_by(AuditFile.uploaded_at, AuditFile.id).all()

    for act in actions:
        tasks = records.tasks_for_action(act)
        for t in tasks:
            for f in files('task', [t.id]):
                if t.source_type == 'ra':
                    continue          # listed with the assessment below
                add(f, act.id, t)
        lead = next((t for t in tasks if t.source_type == 'ra'), None)
        for f in files('measure', [act.id]):
            add(f, act.id, lead or (tasks[0] if tasks else None))
        for f in files('action', [act.id]):
            add(f, act.id, tasks[0] if tasks else None)
            names.add(f.filename)
        name = act.evidence_filename
        if name:
            found = storage.find(name)
            if found:
                add(found, act.id, tasks[0] if tasks else None)
            else:                       # attached before permanent storage existed
                path = os.path.join(current_app.config['UPLOAD_FOLDER'], name)
                shown = name.split('_', 1)[-1]
                if os.path.isfile(path):
                    with open(path, 'rb') as fh:
                        items.append(Item(shown, act.id, '', None, data=fh.read()))
                else:
                    items.append(Item(shown, act.id, '', None, problem='File not available on the server.'))
    for ra in assessments:
        for t in records.tasks_for_assessment(ra):
            for f in files('task', [t.id]):
                add(f, ra.control_number or ra.id, t)
    for rep in reports:
        for f in files('hazard_report', [rep.id]):
            add(f, rep.id)
    for risk in risks:
        for f in files('risk', [risk.id]):
            add(f, risk.id)
    items.sort(key=lambda i: (i.uploaded_at or datetime.min, i.name))
    for n, item in enumerate(items, 1):
        item.number = f'E-{n:02d}'
    return items


class Prepared:
    """What the appendix will show for one file."""

    def __init__(self, item):
        self.item = item
        self.kind = 'slip'          # slip / image / pdf
        self.image = None
        self.reader = None
        self.pages = 0
        self.why = ''


def prepare(items):
    """Open every file once; say plainly why one cannot be shown."""
    out, used, pdf_pages = [], 0, 0
    for item in items:
        p = Prepared(item)
        out.append(p)
        data = item.data()
        if data is None:
            p.why = item.problem or 'File not available.'
            continue
        if used + len(data) > MAX_BYTES:
            p.why = 'Too large to include in this report. Open it in AviaS.'
            continue
        try:
            if item.kind == 'PDF':
                from pypdf import PdfReader
                reader = PdfReader(io.BytesIO(data))
                if reader.is_encrypted and not reader.decrypt(''):
                    p.why = 'This PDF is protected by a password.'
                    continue
                n = len(reader.pages)
                if pdf_pages + n > MAX_PDF_PAGES:
                    p.why = f'This PDF has {n} pages, over the report limit. Open it in AviaS.'
                    continue
                p.kind, p.reader, p.pages = 'pdf', reader, n
                pdf_pages += n
            elif item.kind == 'Image':
                from PIL import Image, ImageOps
                im = Image.open(io.BytesIO(data))
                im.draft('RGB', (1400, 1980))
                im = ImageOps.exif_transpose(im)
                im.thumbnail((1400, 1980))
                if im.mode not in ('RGB', 'L'):
                    flat = Image.new('RGB', im.size, 'white')
                    flat.paste(im, mask=im.convert('RGBA').split()[-1])
                    im = flat
                buf = io.BytesIO()
                im.save(buf, 'JPEG', quality=85)
                p.kind, p.image = 'image', (buf.getvalue(), im.size)
            else:
                p.why = f'{item.kind} files have no fixed page layout, so the report does not include their content.'
                continue
            used += len(data)
        except Exception as e:
            current_app.logger.warning('evidence %s could not be read: %s', item.name, e)
            p.kind, p.why = 'slip', 'The file is damaged or cannot be read.'
    return out
