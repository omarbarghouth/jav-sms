"""Permanent storage for operational evidence. Nothing is kept on the server's temporary disk.

The details of every file (name, record, uploader, time, size, checksum) stay in PostgreSQL.
The bytes go to a private S3-compatible bucket when these settings exist:
    EVIDENCE_S3_ENDPOINT   e.g. https://<account>.r2.cloudflarestorage.com
    EVIDENCE_S3_BUCKET     EVIDENCE_S3_KEY_ID     EVIDENCE_S3_SECRET
    EVIDENCE_S3_REGION     optional, default "auto"
Without them, or if the bucket cannot be reached, the bytes stay in the database.
"""
import hashlib
import hmac
import io
import logging
import mimetypes
import os
import urllib.parse
import urllib.request
from datetime import datetime

from sqlalchemy import event

from models import db, AuditFile, FileObject

log = logging.getLogger(__name__)
TIMEOUT = 20


class Unavailable(Exception):
    """The file is recorded but its content cannot be read."""


# ── S3-compatible bucket (AWS signature version 4) ───────────────────────────

def config():
    c = {k: os.environ.get('EVIDENCE_S3_' + k.upper(), '').strip()
         for k in ('endpoint', 'bucket', 'key_id', 'secret', 'region')}
    c['region'] = c['region'] or 'auto'
    return c if all(c[k] for k in ('endpoint', 'bucket', 'key_id', 'secret')) else None


def signed_headers(method, url, headers, payload_hash, key_id, secret, region, when):
    """Headers that authorise one request. Kept separate so it can be checked against AWS's example."""
    u = urllib.parse.urlsplit(url)
    stamp, day = when.strftime('%Y%m%dT%H%M%SZ'), when.strftime('%Y%m%d')
    h = {k.lower(): v.strip() for k, v in headers.items()}
    h.update({'host': u.netloc, 'x-amz-date': stamp, 'x-amz-content-sha256': payload_hash})
    names = ';'.join(sorted(h))
    canonical = '\n'.join([method, u.path or '/', u.query, ''.join(f'{k}:{h[k]}\n' for k in sorted(h)),
                           names, payload_hash])
    scope = f'{day}/{region}/s3/aws4_request'
    to_sign = '\n'.join(['AWS4-HMAC-SHA256', stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    key = ('AWS4' + secret).encode()
    for part in (day, region, 's3', 'aws4_request'):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    h['authorization'] = f'AWS4-HMAC-SHA256 Credential={key_id}/{scope}, SignedHeaders={names}, Signature={signature}'
    del h['host']
    return h


def _request(c, method, key, body=b'', content_type=None):
    url = f"{c['endpoint'].rstrip('/')}/{c['bucket']}/{urllib.parse.quote(key, safe='/-_.~')}"
    headers = {'content-type': content_type} if content_type else {}
    signed = signed_headers(method, url, headers, hashlib.sha256(body).hexdigest(), c['key_id'], c['secret'],
                            c['region'], datetime.utcnow())
    req = urllib.request.Request(url, data=body if method == 'PUT' else None, headers=signed, method=method)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read()


# ── Keeping and reading ──────────────────────────────────────────────────────

def _safe(name):
    return ''.join(ch if ch.isalnum() or ch in '-_.' else '_' for ch in name)[-100:] or 'file'


@event.listens_for(AuditFile, 'after_insert')
def _place(mapper, connection, rec):
    """Every new evidence row, from any module: record its checksum and move it to the bucket if there is one."""
    data = rec._data
    if data is None:
        return
    digest = hashlib.sha256(data).hexdigest()
    row = dict(file_id=rec.id, backend='database', object_key='', size=len(data), sha256=digest,
               stored_name=getattr(rec, '_stored_name', None))
    c = config()
    if c:
        key = f'evidence/{datetime.utcnow():%Y/%m}/{rec.id}-{digest[:16]}-{_safe(rec.filename or "file")}'
        try:
            _request(c, 'PUT', key, data, rec.content_type or 'application/octet-stream')
            row.update(backend='s3', object_key=key)
        except Exception:
            log.exception('evidence %s kept in the database: the bucket could not be written', rec.id)
    # an id can come round again after a delete on some databases: drop the stale description first
    connection.execute(FileObject.__table__.delete().where(FileObject.__table__.c.file_id == rec.id))
    connection.execute(FileObject.__table__.insert().values(**row))
    if row['backend'] == 's3':
        connection.execute(AuditFile.__table__.update().where(AuditFile.__table__.c.id == rec.id).values(data=None))


def content(rec):
    """The bytes of an evidence row, checked against the checksum taken when it was uploaded."""
    data = rec._data
    info = db.session.get(FileObject, rec.id) if rec.id else None
    if data is None and info and info.backend == 's3':
        c = config()
        if not c:
            raise Unavailable('The storage bucket is not configured.')
        try:
            data = _request(c, 'GET', info.object_key)
        except Exception as e:
            raise Unavailable(f'The storage bucket could not be read ({type(e).__name__}).')
    if data is None:
        raise Unavailable('No content is stored for this file.')
    if info and hashlib.sha256(data).hexdigest() != info.sha256:
        raise Unavailable('The stored file does not match the checksum recorded at upload.')
    return data


def keep(upload, name, entity='upload', entity_id='', uploaded_by='', content_type=None):
    """Store an uploaded file (or bytes) under the name the record refers to it by."""
    data = upload if isinstance(upload, bytes) else upload.read()
    rec = AuditFile(audit_id='', entity=entity, entity_id=str(entity_id)[:40], filename=_original(name)[:200],
                    content_type=(content_type or getattr(upload, 'mimetype', None)
                                  or mimetypes.guess_type(name)[0] or 'application/octet-stream')[:100],
                    data=data, uploaded_by=uploaded_by[:100] if uploaded_by else '')
    rec._stored_name = name[:255]
    db.session.add(rec)
    db.session.flush()
    return rec


def _original(name):
    return name.split('_', 1)[-1] if '_' in name else name


def find(name):
    """The newest stored file kept under this name."""
    info = FileObject.query.filter_by(stored_name=name).order_by(FileObject.file_id.desc()).first()
    return db.session.get(AuditFile, info.file_id) if info else None


def import_disk_files(folder, names):
    """Copy files still on disk into permanent storage. The originals are not touched."""
    done = 0
    for name in names:
        path = os.path.join(folder, name)
        if name and os.path.isfile(path) and not find(name):
            with open(path, 'rb') as fh:
                keep(fh.read(), name, uploaded_by='Imported from server disk')
            done += 1
    if done:
        db.session.commit()
    return done


def send(name, folder):
    """Serve a file by its record name: permanent storage first, then an older copy on disk."""
    from flask import abort, send_file, send_from_directory
    rec = find(name)
    if not rec:
        return send_from_directory(folder, name)
    try:
        data = content(rec)
    except Unavailable:
        abort(404)
    inline = rec.content_type in ('application/pdf', 'image/png', 'image/jpeg', 'image/gif')
    resp = send_file(io.BytesIO(data), mimetype=rec.content_type, as_attachment=not inline, download_name=rec.filename)
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    return resp
