"""Safety Promotion: publishing, notification, reading confirmation and monitoring.

Content stays in the existing tables. Confirmations stay in SafetyPromoAck and notifications use the
existing app log, web bell and push sender. Only an explicit "I HAVE READ THIS" counts as read.
"""
import io
import json
import re
from datetime import datetime, timedelta

from flask import abort, current_app, flash, redirect, render_template, request, send_file, session, url_for
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

import rbac
import storage
from models import (db, AuditNotification, Department, DeviceToken, Employee, EmployeeNotificationLog,
                    SafetyBulletin, SafetyNewsletter, SafetyPromoAck, SafetySurvey, SpAudience,
                    SpPublication, SurveyResponse, Training, User)

DUE_DAYS = 7
# content type: (model, statuses that mean "published", label, plural)
TYPES = {
    'bulletin':   (SafetyBulletin,   ('Active', 'Archived'),    'Safety Bulletin',   'Safety Bulletins'),
    'newsletter': (SafetyNewsletter, ('Published', 'Archived'), 'Safety Newsletter', 'Safety Newsletters'),
    'survey':     (SafetySurvey,     ('Active', 'Closed'),      'Safety Survey',     'Safety Surveys'),
}
_push = None


def kind(ctype):
    return 'bulletin' if ctype == 'alert' else ctype


def get_item(ctype, cid):
    if kind(ctype) not in TYPES:
        return None
    model = TYPES[kind(ctype)][0]
    if model is not SafetyBulletin:
        if not str(cid).isdigit():
            return None
        cid = int(cid)
    return db.session.get(model, cid)


def is_published(ctype, item):
    return item is not None and item.status in TYPES[kind(ctype)][1]


def can_manage():
    return rbac.has('promotion.manage')


def me():
    return rbac.current_user()


def is_employee(u):
    """Employees and flight crew never see who has or has not read, whatever boxes they hold."""
    kinds = {r.base_type for r, _ in rbac.user_roles(u)} or {u.role or 'employee'}
    return kinds <= {'employee', 'flight_crew'}


def _scope_of(user):
    """None = whole organisation; a set of department ids = a manager; False = no monitoring."""
    if user is None or is_employee(user):
        return False
    perms = rbac.effective(user)
    if 'promotion.manage' in perms:
        return None
    if user.role == 'dept_manager' or 'tasks.view_department' in perms:
        return set(rbac.managed_departments(user))
    return False


def monitor_scope():
    return _scope_of(me())


# ── Publishing ───────────────────────────────────────────────────────────────

def active_people():
    """Every active account, one entry per person (User Management and Employees)."""
    depts = {d.id: d.name for d in Department.query.all()}
    people = {}
    for u in User.query.filter(User.is_active.is_(True)).all():
        roles = ', '.join(r.name for r, _ in rbac.user_roles(u))
        people[u.username.lower()] = dict(
            user_id=f'usr_{u.id}', alt_user_id=None, full_name=u.full_name or u.username,
            department_id=u.department_id, department_name=depts.get(u.department_id, ''),
            role=roles or (u.role or 'employee').replace('_', ' ').capitalize())
    for e in Employee.query.filter(Employee.is_active.is_(True)).all():
        key = (e.username or f'emp{e.id}').lower()
        if key in people:
            people[key]['alt_user_id'] = f'emp_{e.id}'
        else:
            people[key] = dict(
                user_id=f'emp_{e.id}', alt_user_id=None, full_name=e.full_name,
                department_id=e.department_id, department_name=depts.get(e.department_id, ''),
                role=(e.role or 'employee').replace('_', ' ').capitalize())
    return list(people.values())


def _record(ctype, item, by, published_at, backfilled):
    """Store the publication and its audience. None when it was already stored."""
    cid = str(item.id)
    old = SpPublication.query.filter_by(content_type=ctype, content_id=cid).first()
    if old is not None:
        born = getattr(item, 'created_at', None)
        if not (born and old.published_at and born > old.published_at):
            return None
        # A deleted item's number was used again: keep the old history under its own key.
        retired = f'{cid}~{old.id}'
        SafetyPromoAck.query.filter(SafetyPromoAck.content_id == cid,
                                    SafetyPromoAck.content_type.in_(_ack_types(ctype))
                                    ).update({'content_id': retired}, synchronize_session=False)
        old.content_id = retired
        db.session.flush()
    pub = SpPublication(content_type=ctype, content_id=cid, title=(item.title or '')[:200],
                        published_at=published_at, published_by=by, backfilled=backfilled,
                        due_at=datetime.utcnow() + timedelta(days=DUE_DAYS))
    try:
        db.session.add(pub)
        db.session.flush()
        for p in active_people():
            db.session.add(SpAudience(publication_id=pub.id, **p))
        db.session.commit()
    except IntegrityError:                      # published by another request at the same moment
        db.session.rollback()
        return None
    return pub


def publish(ctype, item):
    """Call after the item's published status is saved. Notifies every active user once."""
    by = session.get('admin_name') or session.get('admin_user') or ''
    pub = _record(ctype, item, by, datetime.utcnow(), False)
    if pub is None:
        return 0
    label = TYPES[ctype][2]
    title = f'{label}: {pub.title}'[:200]
    body = f'Please read and confirm within {DUE_DAYS} days.'
    link = f'/safety-promotion/read/{ctype}/{pub.content_id}'
    rows = SpAudience.query.filter_by(publication_id=pub.id).all()
    ids = []
    for r in rows:
        for uid in (r.user_id, r.alt_user_id):
            if not uid:
                continue
            ids.append(uid)
            db.session.add(EmployeeNotificationLog(
                employee_user_id=uid, title=title, body=body, notification_type='safety_promo',
                content_type=ctype, content_id=pub.content_id))
        if r.user_id.startswith('usr_'):
            db.session.add(AuditNotification(user_id=int(r.user_id[4:]), dedupe_key=f'sp:{pub.id}',
                                             title=title, body=body, link=link))
    pub.notified_at = datetime.utcnow()
    db.session.commit()
    _send_push(ids, title, body, ctype, pub.content_id)
    return len(rows)


def _send_push(user_ids, title, body, ctype, cid):
    try:
        tokens = [t.fcm_token for t in
                  DeviceToken.query.filter(DeviceToken.user_id.in_(user_ids)).all()]
        if tokens and _push:
            _push(tokens, title, body, {'type': ctype, 'id': str(cid), 'ntype': 'safety_promo'})
    except Exception:
        db.session.rollback()


def notify_training(t):
    """Training assigned to a User Management account (Employees are already notified)."""
    name = (t.employee_name or '').strip().lower()
    if not name:
        return
    u = User.query.filter(User.is_active.is_(True), db.or_(db.func.lower(User.full_name) == name,
                                                           db.func.lower(User.username) == name)).first()
    if u is None or AuditNotification.query.filter_by(user_id=u.id, dedupe_key=f'training:{t.id}').first():
        return
    title = f'Training assigned: {t.training_program}'[:200]
    body = f'Scheduled for {t.scheduled_date or t.training_date or "TBD"}. Please review your training plan.'
    db.session.add(AuditNotification(user_id=u.id, dedupe_key=f'training:{t.id}', title=title,
                                     body=body, link='/user/my-training'))
    db.session.add(EmployeeNotificationLog(employee_user_id=f'usr_{u.id}', title=title, body=body,
                                           notification_type='action_assigned',
                                           content_type='training', content_id=str(t.id)))
    db.session.commit()
    _send_push([f'usr_{u.id}'], title, body, 'training', t.id)


# ── Reading confirmation ─────────────────────────────────────────────────────

def _ack_types(ctype):
    return ('bulletin', 'alert') if ctype == 'bulletin' else (ctype,)


def acks_for(ctype, cid):
    rows = SafetyPromoAck.query.filter(SafetyPromoAck.content_id == str(cid),
                                       SafetyPromoAck.content_type.in_(_ack_types(ctype))).all()
    return {r.user_id: r.acked_at for r in rows}


def my_ids():
    u = me()
    if u is None:
        return []
    emp = Employee.query.filter(db.func.lower(Employee.username) == u.username.lower()).first()
    return [f'usr_{u.id}'] + ([f'emp_{emp.id}'] if emp else [])


def my_confirmation(ctype, cid):
    acks = acks_for(ctype, cid)
    return next((acks[i] for i in my_ids() if i in acks), None)


def confirm(ctype, cid):
    """Record the signed-in person's own confirmation, once."""
    u, item = me(), get_item(ctype, cid)
    if u is None or not is_published(ctype, item):
        abort(404)
    if my_confirmation(ctype, cid) is None:
        try:
            db.session.add(SafetyPromoAck(user_id=f'usr_{u.id}', full_name=u.full_name or u.username,
                                          content_type=ctype, content_id=str(cid), device_info='web'))
            db.session.commit()
        except IntegrityError:                  # double click
            db.session.rollback()


# ── Figures ──────────────────────────────────────────────────────────────────

def publications(scope, f):
    """[{pub, label, status, rows}] for published items, with the filters applied."""
    out = []
    now = datetime.utcnow()
    for pub in SpPublication.query.order_by(SpPublication.published_at.desc()).all():
        if f.get('item') and str(pub.id) != f['item']:
            continue
        if f.get('category') and pub.content_type != f['category']:
            continue
        day = pub.published_at.strftime('%Y-%m-%d')
        if (f.get('from') and day < f['from']) or (f.get('to') and day > f['to']):
            continue
        item = get_item(pub.content_type, pub.content_id)
        status = item.status if item is not None else 'Removed'
        if not f.get('item') and (item is None or status == 'Draft'):
            continue
        q = SpAudience.query.filter_by(publication_id=pub.id)
        if scope is not None:
            q = q.filter(SpAudience.department_id.in_(scope))
        if str(f.get('dept', '')).isdigit():
            q = q.filter(SpAudience.department_id == int(f['dept']))
        acks = acks_for(pub.content_type, pub.content_id)
        rows = []
        for a in q.order_by(SpAudience.full_name).all():
            at = acks.get(a.user_id) or acks.get(a.alt_user_id)
            state = 'Read' if at else 'Overdue' if now > pub.due_at else 'Pending'
            rows.append(dict(a=a, at=at, state=state, pub=pub))
        out.append(dict(pub=pub, label=TYPES[pub.content_type][2], status=status, rows=rows,
                        item=item, **totals(rows)))
    return out


def totals(rows):
    total = len(rows)
    read = sum(1 for r in rows if r['state'] == 'Read')
    overdue = sum(1 for r in rows if r['state'] == 'Overdue')
    return dict(total=total, read=read, overdue=overdue, unread=total - read,
                pct=round(100 * read / total) if total else 0)


def readership(ctype):
    """{content id: figures} of published items, for the category pages. Empty for non-monitors."""
    scope = monitor_scope()
    if scope is False:
        return {}
    return {p['pub'].content_id: p for p in publications(scope, {'category': ctype})}


def training_figures(scope, f):
    q = Training.query
    if scope is not None:
        q = q.filter(Training.department_id.in_(scope))
    if str(f.get('dept', '')).isdigit():
        q = q.filter(Training.department_id == int(f['dept']))
    rows = q.all()
    if f.get('from'):
        rows = [t for t in rows if t.created_at and t.created_at.strftime('%Y-%m-%d') >= f['from']]
    if f.get('to'):
        rows = [t for t in rows if t.created_at and t.created_at.strftime('%Y-%m-%d') <= f['to']]
    done = sum(1 for t in rows if t.status in ('Completed', 'Current', 'Due Soon'))
    expired = sum(1 for t in rows if t.status in ('Expired', 'Overdue'))
    return dict(total=len(rows), done=done, expired=expired, open=len(rows) - done - expired,
                pct=round(100 * done / len(rows)) if rows else 0)


def _departments(scope):
    q = Department.query.order_by(Department.name)
    return [d for d in q.all() if scope is None or d.id in scope]


def _filters():
    return {k: request.args.get(k, '').strip()
            for k in ('item', 'category', 'from', 'to', 'dept', 'role', 'status', 'q', 'tab')}


# ── Pages ────────────────────────────────────────────────────────────────────

def home():
    if monitor_scope() is False:
        return my_reading()
    scope, f = monitor_scope(), _filters()
    f['item'] = ''
    pubs = publications(scope, f)
    rows = [r for p in pubs for r in p['rows']]
    cats = []
    for key, (_, _, _, plural) in TYPES.items():
        mine = [p for p in pubs if p['pub'].content_type == key]
        cats.append(dict(key=key, name=plural, items=len(mine),
                         **totals([r for p in mine for r in p['rows']])))
    return render_template(
        'safety_promo/dashboard.html', f=f, pubs=pubs, kpi=totals(rows), cats=cats,
        targeted=len({r['a'].user_id for r in rows}), latest=pubs[:5],
        pending=sorted([p for p in pubs if p['unread']], key=lambda p: -p['unread'])[:5],
        training=training_figures(scope, f), departments=_departments(scope),
        manage=can_manage(), types=TYPES)


def _record_rows():
    scope = monitor_scope()
    if scope is False:
        abort(403)
    f = _filters()
    f['tab'] = 'unread' if f['tab'] == 'unread' else 'read'
    pubs = publications(scope, f)
    everyone = [r for p in pubs for r in p['rows']]
    rows = [r for r in everyone if (r['state'] == 'Read') == (f['tab'] == 'read')]
    if f['role']:
        rows = [r for r in rows if r['a'].role == f['role']]
    if f['status']:
        rows = [r for r in rows if r['state'] == f['status']]
    if f['q']:
        rows = [r for r in rows if f['q'].lower() in (r['a'].full_name or '').lower()]
    return scope, f, pubs, everyone, rows


def records():
    """The readership dashboard of one published item."""
    scope, f, pubs, everyone, rows = _record_rows()
    if not f['item'] or not pubs:
        return redirect(url_for('safety_promotion'))
    return render_template(
        'safety_promo/records.html', f=f, rows=rows, one=pubs[0], sums=totals(everyone),
        roles=sorted({r['a'].role for r in everyone if r['a'].role}),
        departments=_departments(scope), types=TYPES, can_export=rbac.has('data.export'),
        query={k: v for k, v in f.items() if v and k != 'tab'})


def export():
    if not rbac.has('data.export'):
        abort(403)
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    _, f, _, _, rows = _record_rows()
    wb = Workbook()
    ws = wb.active
    ws.title = 'Read list' if f['tab'] == 'read' else 'Non-read list'
    last = (['Confirmation date', 'Confirmation time (UTC)'] if f['tab'] == 'read'
            else ['Publication date', 'Deadline'])
    ws.append(['Content title', 'Category', 'User name', 'Department', 'User role'] + last + ['Status'])
    for r in rows:
        a, pub = r['a'], r['pub']
        when = ([r['at'].strftime('%Y-%m-%d'), r['at'].strftime('%H:%M')] if r['at']
                else [pub.published_at.strftime('%Y-%m-%d'), pub.due_at.strftime('%Y-%m-%d')])
        line = [pub.title, TYPES[pub.content_type][2], a.full_name, a.department_name, a.role] + when + [r['state']]
        ws.append([("'" + v) if isinstance(v, str) and v[:1] in '=+-@' else v for v in line])
    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='172B3A')
    for col, width in zip('ABCDEFGH', (38, 20, 26, 24, 22, 18, 22, 12)):
        ws.column_dimensions[col].width = width
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f'safety_{f["tab"]}_list.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


def my_reading():
    category = request.args.get('category', '')
    ids, now, items = my_ids(), datetime.utcnow(), []
    for pub in SpPublication.query.order_by(SpPublication.published_at.desc()).all():
        item = get_item(pub.content_type, pub.content_id)
        if not is_published(pub.content_type, item) or (category and pub.content_type != category):
            continue
        acks = acks_for(pub.content_type, pub.content_id)
        at = next((acks[i] for i in ids if i in acks), None)
        items.append(dict(pub=pub, label=TYPES[pub.content_type][2], at=at,
                          state='Read' if at else 'Overdue' if now > pub.due_at else 'Pending'))
    return render_template('safety_promo/my.html', items=items, category=category, types=TYPES,
                           monitor=monitor_scope() is not False)


def read_page(ctype, cid):
    item = get_item(ctype, cid)
    if ctype not in TYPES or not is_published(ctype, item):
        abort(404)
    pub = SpPublication.query.filter_by(content_type=ctype, content_id=str(cid)).first()
    u = me()
    if u is not None and pub is not None:
        # Opening clears the bell only. It is not a reading confirmation.
        AuditNotification.query.filter_by(user_id=u.id, dedupe_key=f'sp:{pub.id}').update({'is_read': True})
        db.session.commit()
    return render_template('safety_promo/read.html', item=item, ctype=ctype, cid=str(cid), pub=pub,
                           label=TYPES[ctype][2], at=my_confirmation(ctype, cid),
                           monitor=monitor_scope() is not False)


def confirm_view(ctype, cid):
    if ctype not in TYPES:
        abort(404)
    confirm(ctype, cid)
    flash('✓ Your reading confirmation was recorded.', 'success')
    return redirect(url_for('sp_read', ctype=ctype, cid=cid))


# Readers never see the editing pages, which also list drafts.
_READER_LIST = re.compile(r'^/safety-promotion/(bulletin|newsletter|survey)s$')
_READER_ITEM = re.compile(r'^/safety-promotion/(bulletin|newsletter|survey)/([^/]+)(/print)?$')


def _reader_guard():
    if not session.get('admin_logged_in') or request.method != 'GET' or can_manage():
        return None
    m = _READER_LIST.match(request.path)
    if m and monitor_scope() is False:      # managers may open the lists, without edit controls
        return redirect(url_for('sp_my', category=m.group(1)))
    m = _READER_ITEM.match(request.path)
    if m and m.group(2) != 'new':
        ctype, cid, printing = m.groups()
        if not is_published(ctype, get_item(ctype, cid)):
            abort(404)
        if not printing:
            return redirect(url_for('sp_read', ctype=ctype, cid=cid))
    return None


# ── Mobile app ───────────────────────────────────────────────────────────────
# Same figures and rules as the web pages, answered for the signed-in app account.

_identity = _ok = _err = None
FILE_MINUTES = 10


def _app_account():
    """(identity, every id this person confirms under, User or None) from the Bearer token."""
    who = _identity(request.headers.get('Authorization', '').replace('Bearer ', ''))
    if not who:
        return None, [], None
    uid, name = str(who['uid']), (who.get('username') or '').lower()
    user = None
    if not uid.startswith('emp_'):
        user = db.session.get(User, int(uid.replace('usr_', '')))
        if user is not None and not user.is_active:
            return None, [], None
    other = (Employee if not uid.startswith('emp_') else User).query.filter(
        db.func.lower((Employee if not uid.startswith('emp_') else User).username) == name).first()
    ids = [uid] + ([('emp_' if not uid.startswith('emp_') else 'usr_') + str(other.id)] if other else [])
    return who, ids, user


def _day(value):
    return value.strftime('%Y-%m-%d') if value else ''


def _stamp(value):
    return value.strftime('%Y-%m-%d %H:%M') if value else ''


def _figures(p):
    return {k: p[k] for k in ('total', 'read', 'unread', 'overdue', 'pct')}


def app_my():
    who, ids, user = _app_account()
    if who is None:
        return _err('Unauthorized', 401)
    now, items = datetime.utcnow(), []
    for pub in SpPublication.query.order_by(SpPublication.published_at.desc()).all():
        item = get_item(pub.content_type, pub.content_id)
        if not is_published(pub.content_type, item):
            continue
        acks = acks_for(pub.content_type, pub.content_id)
        at = next((acks[i] for i in ids if i in acks), None)
        items.append(dict(type=pub.content_type, id=pub.content_id, title=item.title or '',
                          published=_day(pub.published_at), due=_day(pub.due_at), confirmed_at=_stamp(at),
                          state='Read' if at else 'Overdue' if now > pub.due_at else 'Pending'))
    return _ok({'items': items, 'can_monitor': _scope_of(user) is not False})


def app_item(ctype, cid):
    who, ids, user = _app_account()
    if who is None:
        return _err('Unauthorized', 401)
    ctype = kind(ctype)
    item = get_item(ctype, cid)
    if ctype not in TYPES or not is_published(ctype, item):
        return _err('This item is not available.', 404)
    pub = SpPublication.query.filter_by(content_type=ctype, content_id=str(cid)).first()
    acks = acks_for(ctype, cid)
    at = next((acks[i] for i in ids if i in acks), None)
    out = dict(type=ctype, id=str(cid), title=item.title or '', label=TYPES[ctype][2],
               published=_day(pub.published_at) if pub else '', due=_day(pub.due_at) if pub else '',
               confirmed_at=_stamp(at), summary='', content='', recommendations='', questions=[],
               survey_open=False, already_responded=False, attachment_name='', attachment_path='',
               feed_type=ctype)
    if ctype == 'bulletin':
        out.update(content=item.content or '', recommendations=item.recommendations or '')
        if (item.bulletin_type or '').lower() in ('safety alert', 'alert'):
            out['feed_type'] = 'alert'
    elif ctype == 'newsletter':
        out.update(summary=item.summary or '', content=item.content or '')
    else:
        try:
            questions = json.loads(item.questions) if item.questions else []
        except ValueError:
            questions = []
        out.update(content=item.description or '', questions=questions,
                   survey_open=item.status == 'Active',
                   already_responded=SurveyResponse.query.filter(
                       SurveyResponse.survey_id == item.id,
                       SurveyResponse.respondent_email.in_(ids)).first() is not None)
    if item.attachment:
        token = URLSafeTimedSerializer(current_app.secret_key, salt='sp-file').dumps(item.attachment)
        out.update(attachment_name=item.attachment.split('_', 1)[-1],
                   attachment_path=f'/api/mobile/safety/file/{token}')
    return _ok(out)


def app_file(token):
    """The app opens attachments outside itself, so the link carries a short-lived signature."""
    try:
        name = URLSafeTimedSerializer(current_app.secret_key, salt='sp-file').loads(
            token, max_age=FILE_MINUTES * 60)
    except BadData:
        return _err('This link has expired. Open the item again.', 403)
    return storage.send(name, current_app.config['UPLOAD_FOLDER'])


def app_training():
    who, _, _ = _app_account()
    if who is None:
        return _err('Unauthorized', 401)
    names = {n.strip().lower() for n in (who.get('name'), who.get('username')) if n}
    rows = Training.query.filter(db.func.lower(Training.employee_name).in_(names)
                                 ).order_by(Training.created_at.desc()).limit(100).all()
    return _ok({'items': [dict(
        name=t.training_program or t.training_type or 'Training', category=t.training_type or '',
        status=t.status or '', scheduled=t.scheduled_date or '', completed=t.training_date or '',
        expiry=t.expiry_date or '', provider=t.instructor or '') for t in rows]})


def app_monitor():
    who, _, user = _app_account()
    if who is None:
        return _err('Unauthorized', 401)
    scope = _scope_of(user)
    if scope is False:
        return _err('You do not have permission.', 403)
    f = _filters()
    f['item'] = ''
    pubs = publications(scope, f)
    rows = [r for p in pubs for r in p['rows']]
    cats = []
    for key, (_, _, _, plural) in TYPES.items():
        mine = [p for p in pubs if p['pub'].content_type == key]
        cats.append(dict(key=key, name=plural, items=len(mine),
                         **totals([r for p in mine for r in p['rows']])))
    return _ok(dict(
        published=len(pubs), targeted=len({r['a'].user_id for r in rows}), totals=totals(rows),
        categories=cats, training=training_figures(scope, f),
        departments=[dict(id=str(d.id), name=d.name) for d in _departments(scope)],
        items=[dict(id=p['pub'].id, type=p['pub'].content_type, title=p['pub'].title, label=p['label'],
                    published=_day(p['pub'].published_at), status=p['status'], **_figures(p))
               for p in pubs]))


def app_monitor_item(pid):
    who, _, user = _app_account()
    if who is None:
        return _err('Unauthorized', 401)
    scope = _scope_of(user)
    if scope is False:
        return _err('You do not have permission.', 403)
    pubs = publications(scope, {'item': str(pid), 'dept': request.args.get('dept', '')})
    if not pubs:
        return _err('Not found', 404)
    p = pubs[0]
    return _ok(dict(
        title=p['pub'].title, label=p['label'], published=_day(p['pub'].published_at), status=p['status'],
        **_figures(p),
        users=[dict(name=r['a'].full_name, department=r['a'].department_name or '', role=r['a'].role or '',
                    state=r['state'], confirmed_at=_stamp(r['at'])) for r in p['rows']]))


# ── Start-up ─────────────────────────────────────────────────────────────────

def migrate():
    """Additive only: two new tables and one new column. Nothing is changed or removed."""
    SpPublication.__table__.create(db.engine, checkfirst=True)
    SpAudience.__table__.create(db.engine, checkfirst=True)
    if 'attachment' not in {c['name'] for c in inspect(db.engine).get_columns('safety_surveys')}:
        with db.engine.begin() as conn:
            conn.execute(text('ALTER TABLE safety_surveys ADD COLUMN attachment VARCHAR(200)'))


def record_existing():
    """Content published before tracking gets an audience (today's active users) and NO notification."""
    for ctype, (model, published, _, _) in TYPES.items():
        for item in model.query.filter(model.status.in_(published)).all():
            _record(ctype, item, 'Published before tracking', item.created_at or datetime.utcnow(), True)


def init_app(app, require_login, push, identity, api_ok, api_err):
    global _push, _identity, _ok, _err
    _push, _identity, _ok, _err = push, identity, api_ok, api_err
    for rule, view in (('my', app_my), ('item/<ctype>/<cid>', app_item), ('file/<token>', app_file),
                       ('training', app_training), ('monitor', app_monitor),
                       ('monitor/<int:pid>', app_monitor_item)):
        app.add_url_rule(f'/api/mobile/safety/{rule}', f'sp_{view.__name__}', view, methods=['GET'])
    app.before_request(_reader_guard)
    app.jinja_env.globals['sp_readership'] = readership
    app.jinja_env.globals['sp_monitor'] = lambda: monitor_scope() is not False
    for rule, name, view, methods in (
            ('/safety-promotion/my', 'sp_my', my_reading, ['GET']),
            ('/safety-promotion/read/<ctype>/<cid>', 'sp_read', read_page, ['GET']),
            ('/safety-promotion/confirm/<ctype>/<cid>', 'sp_confirm', confirm_view, ['POST']),
            ('/safety-promotion/records', 'sp_records', records, ['GET']),
            ('/safety-promotion/records/export', 'sp_records_export', export, ['GET'])):
        app.add_url_rule(rule, name, require_login(view), methods=methods)
