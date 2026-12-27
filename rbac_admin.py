"""Administration screens: users, roles, departments, access preview and the access log.

Every change is written to rbac_log. Nobody can hand out more access than they hold.
"""
import json
import re

from flask import (Blueprint, abort, flash, redirect, render_template, request, session, url_for)

from sqlalchemy.exc import IntegrityError

import rbac
from models import (db, User, Department, ApiToken, TaskAssignment, TaskEvent, RbacRole, RbacUserRole,
                    RbacOverride, RbacProfile, RbacDepartment, RbacLog)

admin = Blueprint('access', __name__, url_prefix='/admin/access')
_app = {}          # password helpers that live in app.py


@admin.before_request
def signed_in():
    if not session.get('admin_logged_in'):
        return redirect(url_for('admin_login', next=request.path))


def name_of(u):
    return (u.full_name or u.username) if u else ''


def log(target, operation, old='', new=''):
    db.session.add(RbacLog(actor=session.get('admin_user', 'system'), target=str(target)[:120],
                           operation=operation[:80], old_value=str(old or ''), new_value=str(new or ''),
                           ip=(request.headers.get('X-Forwarded-For', request.remote_addr) or '')[:45]))


def is_sys():
    return session.get('admin_role') == 'admin'


def can_grant(perms):
    """A delegated administrator may only give what they hold themselves."""
    return is_sys() or set(perms) <= rbac.current_permissions()


def protected(u):
    """Why the current user may not change this account, or None."""
    if u.role == 'admin' and not is_sys():
        return 'Only a System Administrator can change a System Administrator account.'
    if not is_sys() and not can_grant(rbac.effective(u) if u.is_active else []):
        return 'This account has more access than yours.'
    return None


def profile(u):
    p = RbacProfile.query.get(u.id)
    if p is None:
        p = RbacProfile(user_id=u.id)
        db.session.add(p)
    return p


def status_of(u):
    if u.is_active:
        return 'Active'
    p = RbacProfile.query.get(u.id)
    return 'Suspended' if p and p.suspended else 'Inactive'


def revoke_tokens(u):
    """Sign the account out of API clients."""
    ApiToken.query.filter_by(user_id=f'usr_{u.id}').delete(synchronize_session=False)


def sync_user(u):
    """Keep the existing users.role / users.permissions columns in step with the assigned roles."""
    db.session.flush()
    roles = rbac.user_roles(u)
    if not roles:
        return
    primary = next((r for r, main in roles if main), roles[0][0])
    u.role = 'admin' if any(r.key == 'system_admin' for r, _ in roles) else primary.base_type
    db.session.flush()
    u.permissions = None if u.role == 'admin' else json.dumps(rbac.module_boxes(rbac.effective(u) if u.is_active
                                                                                else set()))


def _names(ids, model=RbacRole):
    return ', '.join(sorted(r.name for r in model.query.filter(model.id.in_(ids or [0])).all()))


def _describe_overrides(ov):
    return ', '.join(f"{'+' if a else '-'}{k}" for k, a in sorted(ov.items()))


# ── Users ────────────────────────────────────────────────────────────────────

def users_page(new_creds=None):
    a = request.args
    q, role_f, dept_f, status_f = (a.get('q', '').lower(), a.get('role', type=int), a.get('dept', type=int),
                                   a.get('status', ''))
    roles = {r.id: r for r in RbacRole.query.order_by(RbacRole.name).all()}
    links = {}
    for x in RbacUserRole.query.all():
        links.setdefault(x.user_id, []).append(x)
    profiles = {p.user_id: p for p in RbacProfile.query.all()}
    everyone = User.query.order_by(User.full_name, User.username).all()
    by_id = {u.id: u for u in everyone}
    depts = {d.id: d for d in Department.query.all()}
    rows = []
    for u in everyone:
        mine = sorted(links.get(u.id, []), key=lambda x: not x.is_primary)
        p = profiles.get(u.id)
        state = 'Active' if u.is_active else ('Suspended' if p and p.suspended else 'Inactive')
        if q and q not in f'{u.username} {u.full_name or ""} {u.email or ""} {p.position if p else ""}'.lower():
            continue
        if (role_f and role_f not in [x.role_id for x in mine]) or (dept_f and u.department_id != dept_f) \
                or (status_f and state != status_f):
            continue
        rows.append(dict(u=u, state=state, position=p.position if p else '',
                         roles=[roles[x.role_id].name for x in mine if x.role_id in roles],
                         manager=name_of(by_id.get(p.manager_id)) if p and p.manager_id else '',
                         dept=depts[u.department_id].name if u.department_id in depts else ''))
    return render_template('rbac/users.html', rows=rows, roles=roles.values(), new_creds=new_creds,
                           departments=sorted(depts.values(), key=lambda d: d.name), total=len(everyone))


def user_form(u=None):
    """Create (u=None) or edit one account."""
    if u is not None and request.method == 'POST':
        why = protected(u)
        if why:
            flash(why, 'error')
            return redirect(url_for('admin_users'))
    if request.method == 'POST':
        done = _save_user(u)
        if done is not None:
            return done
    links = RbacUserRole.query.filter_by(user_id=u.id).all() if u else []
    primary = next((x.role_id for x in links if x.is_primary), None)
    roles = RbacRole.query.order_by(RbacRole.name).all()
    ctx = dict(
        u=u, p=RbacProfile.query.get(u.id) if u else None, state=status_of(u) if u else 'Active',
        roles=roles, primary=primary, extra=[x.role_id for x in links if not x.is_primary],
        overrides=rbac.overrides(u) if u else {}, departments=Department.query.order_by(Department.name).all(),
        managers=[x for x in User.query.filter(User.is_active.is_(True)).order_by(User.full_name).all()
                  if not u or x.id != u.id],
        catalogue=rbac.CATALOGUE, role_map={r.id: sorted(rbac.role_perms(r)) for r in roles},
        current=sorted(rbac.effective(u)) if u else [],
        legacy=sorted(rbac.legacy_permissions(u)) if u else [],
        may_override=rbac.has('roles.manage'), history=[], events=[], self_edit=bool(u) and
        u.username == session.get('admin_user'))
    if u:
        ctx['history'] = TaskAssignment.query.filter_by(assigned_to=u.id).order_by(TaskAssignment.id.desc()).limit(30).all()
        ctx['events'] = RbacLog.query.filter(RbacLog.target == f'user:{u.username}').order_by(
            RbacLog.id.desc()).limit(30).all()
    return render_template('rbac/user_form.html', **ctx)


def _save_user(u):
    f = request.form
    new = u is None
    first, last = f.get('first_name', '').strip(), f.get('last_name', '').strip()
    email = f.get('email', '').strip().lower()
    username = f.get('username', '').strip()
    back = url_for('admin_users') if new else url_for('admin_user_edit', uid=u.id)

    def fail(msg):
        db.session.rollback()
        flash('⚠ ' + msg, 'error')
        return redirect(back)

    if not (first and username) or (new and not email):
        return fail('First name, username and email are required.')
    if email and '@' not in email:
        return fail('Enter a valid email address.')
    taken = User.query.filter_by(username=username).first()
    if taken and (new or taken.id != u.id):
        return fail('Username already exists.')
    role_id = f.get('primary_role', type=int)
    extra = [i for i in f.getlist('extra_roles', type=int) if i != role_id]
    chosen = RbacRole.query.filter(RbacRole.id.in_([i for i in [role_id, *extra] if i] or [0])).all()
    if new and not role_id:
        return fail('Choose a primary role.')
    if not role_id and extra:
        return fail('Choose a primary role before adding more roles.')
    old_links = [] if new else RbacUserRole.query.filter_by(user_id=u.id).all()
    old_primary = next((x.role_id for x in old_links if x.is_primary), None)
    old_extra = sorted(x.role_id for x in old_links if not x.is_primary)
    roles_changed = (role_id, sorted(extra)) != (old_primary, old_extra)
    myself = not new and u.username == session.get('admin_user')
    if roles_changed:
        if myself and not is_sys():
            return fail('You cannot change your own roles.')
        for r in chosen:
            if not can_grant(rbac.role_perms(r)) or (r.key == 'system_admin' and not is_sys()):
                return fail(f'You cannot give the role "{r.name}": it has more access than yours.')

    old_ov = {} if new else rbac.overrides(u)
    ov = dict(old_ov)
    if rbac.has('roles.manage') and f.get('overrides_shown'):
        ov = {k: v == 'allow' for k in rbac.ALL for v in [f.get(f'ov_{k}')] if v in ('allow', 'deny')}
        if ov != old_ov:
            if myself and not is_sys():
                return fail('You cannot change your own permissions.')
            added = {k for k, v in ov.items() if v and old_ov.get(k) is not True}
            added |= {k for k, v in old_ov.items() if not v and ov.get(k) is not False}
            if not can_grant(added):
                return fail('You cannot add a permission that you do not have.')

    manager_id = f.get('manager_id', type=int)
    if manager_id and not new:
        seen, step = {u.id}, manager_id
        while step:
            if step in seen:
                return fail('That manager reports to this user, which would make a loop.')
            seen.add(step)
            step = getattr(RbacProfile.query.get(step), 'manager_id', None)
    dept_id = f.get('department_id', type=int)
    state = f.get('status', 'Active')
    if state not in ('Active', 'Inactive', 'Suspended'):
        state = 'Active'
    if myself and state != 'Active':
        return fail('You cannot disable your own account.')

    password = ''
    if new:
        password = f.get('password', '').strip()
        if len(password) < 8:
            password = _app['generate']()
        u = User(username=username, password_hash=_app['hash'](password), is_active=True, role='employee')
        db.session.add(u)
        before = {}
    else:
        p0 = RbacProfile.query.get(u.id)
        before = dict(username=u.username, name=u.full_name, email=u.email, department=u.department_id,
                      position=p0.position if p0 else None, manager=p0.manager_id if p0 else None,
                      status=status_of(u))
    was_admin = u.role == 'admin' and u.is_active and not new
    u.username, u.first_name, u.last_name = username, first, last
    u.full_name = f'{first} {last}'.strip()
    u.email = email or None
    u.department_id = dept_id
    u.is_active = state == 'Active'
    db.session.flush()
    p = profile(u)
    p.position = f.get('position', '').strip()[:120] or None
    p.manager_id = manager_id
    p.suspended = state == 'Suspended'

    if roles_changed:
        RbacUserRole.query.filter_by(user_id=u.id).delete()
        if role_id:
            db.session.add(RbacUserRole(user_id=u.id, role_id=role_id, is_primary=True))
            for i in extra:
                db.session.add(RbacUserRole(user_id=u.id, role_id=i))
        elif was_admin:
            u.role = 'employee'
    if ov != old_ov:
        RbacOverride.query.filter_by(user_id=u.id).delete()
        for k, v in ov.items():
            db.session.add(RbacOverride(user_id=u.id, permission=k, allow=v))
    sync_user(u)
    db.session.flush()
    if was_admin and not User.query.filter_by(role='admin', is_active=True).count():
        return fail('There must always be one active System Administrator.')

    target = f'user:{u.username}'
    if new:
        log(target, 'User created', new=f'{u.full_name} <{u.email}>')
    else:
        after = dict(username=u.username, name=u.full_name, email=u.email, department=u.department_id,
                     position=p.position, manager=p.manager_id, status=state)
        for key, label in (('username', 'Username changed'), ('name', 'User modified'), ('email', 'User modified'),
                           ('position', 'User modified'), ('department', 'Department changed'),
                           ('manager', 'Manager changed'), ('status', 'Account status changed')):
            old, val = before[key], after[key]
            if (old or None) != (val or None):
                if key == 'department':
                    old, val = _names([old], Department), _names([val], Department)
                if key == 'manager':
                    old, val = name_of(User.query.get(old or 0)), name_of(User.query.get(val or 0))
                log(target, label, old, val)
    if roles_changed:
        log(target, 'Roles changed', _names([old_primary, *old_extra]), _names([role_id, *extra]))
    if ov != old_ov:
        log(target, 'Permission overrides changed', _describe_overrides(old_ov), _describe_overrides(ov))
    if not u.is_active:
        revoke_tokens(u)
    db.session.commit()

    if new:
        if f.get('send_email') == '1':
            sent, err = _app['email'](u, password)
            if sent:
                flash(f'✓ {u.full_name} created. Login details emailed to {u.email}.', 'success')
                return redirect(url_for('admin_users'))
            flash(f'✓ {u.full_name} created, but the system could not email them ({err}). '
                  'Use the button below to send the login details from your own Gmail.', 'warning')
        else:
            flash(f'✓ {u.full_name} created. Use the button below to send them their login details.', 'success')
        _app['stash'](u, password)
    else:
        flash(f'✓ {u.full_name} saved.', 'success')
    return redirect(url_for('admin_users'))


def forget_user(u):
    """Before a user is deleted: remove their access rows (tasks and history stay)."""
    for model in (RbacUserRole, RbacOverride, RbacProfile):
        model.query.filter_by(user_id=u.id).delete()
    RbacProfile.query.filter_by(manager_id=u.id).update({'manager_id': None})
    RbacDepartment.query.filter_by(manager_id=u.id).update({'manager_id': None})
    revoke_tokens(u)


@admin.route('/preview/<int:uid>')
def preview(uid):
    u = User.query.get_or_404(uid)
    links = rbac.user_roles(u)
    eff, ov = rbac.effective(u), rbac.overrides(u)
    inherited = {}
    for r, _ in links:
        for k in rbac.role_perms(r):
            inherited.setdefault(k, []).append(r.name)
    if not links:
        for k in rbac.legacy_permissions(u):
            inherited[k] = ['Existing account settings']
    p = RbacProfile.query.get(u.id)
    depts = {d.id: d.name for d in Department.query.all()}
    return render_template(
        'rbac/preview.html', u=u, state=status_of(u), links=links, p=p, inherited=inherited, ov=ov, eff=eff,
        catalogue=rbac.CATALOGUE, dept=depts.get(u.department_id, ''),
        manager=name_of(User.query.get(p.manager_id)) if p and p.manager_id else '',
        scope=sorted(depts[i] for i in rbac.managed_departments(u) if i in depts),
        team=[x for x in User.query.order_by(User.full_name).all() if x.id in rbac.team_member_ids(u)])


# ── Roles ────────────────────────────────────────────────────────────────────

@admin.route('/roles')
def roles():
    holders = {}
    for x in RbacUserRole.query.all():
        holders[x.role_id] = holders.get(x.role_id, 0) + 1
    return render_template('rbac/roles.html', roles=RbacRole.query.order_by(RbacRole.name).all(),
                           holders=holders, count={r.id: len(rbac.role_perms(r)) for r in RbacRole.query.all()},
                           bases=dict(rbac.BASE_TYPES, admin='System administrator'))


@admin.route('/roles/new', methods=['GET', 'POST'])
@admin.route('/roles/<int:rid>', methods=['GET', 'POST'])
def role_form(rid=None):
    role = RbacRole.query.get_or_404(rid) if rid else None
    copy = RbacRole.query.get(request.args.get('copy', type=int) or 0) if not rid else None
    locked = bool(role) and role.key == 'system_admin'
    if request.method == 'POST':
        if locked:
            abort(403)
        f = request.form
        name = f.get('name', '').strip()[:80]
        perms = sorted(set(f.getlist('perm')) & set(rbac.ALL))
        base = f.get('base_type')
        if base not in dict(rbac.BASE_TYPES):
            base = 'employee'
        old = rbac.role_perms(role) if role else set()
        if not name:
            flash('Give the role a name.', 'error')
        elif not (can_grant(set(perms) - old) and (not role or can_grant(old))):
            flash('You cannot add or manage permissions that you do not have.', 'error')
        elif RbacRole.query.filter(db.func.lower(RbacRole.name) == name.lower(),
                                   RbacRole.id != (rid or 0)).first():
            flash('A role with that name already exists.', 'error')
        else:
            if role is None:
                key = re.sub(r'[^a-z0-9]+', '_', name.lower()).strip('_')[:34] or 'role'
                n = 1
                while RbacRole.query.filter_by(key=key if n == 1 else f'{key}_{n}').first():
                    n += 1
                role = RbacRole(key=key if n == 1 else f'{key}_{n}', permissions='[]')
                db.session.add(role)
                log(f'role:{name}', 'Role created', new=', '.join(perms))
            else:
                if old != set(perms):
                    log(f'role:{name}', 'Role permissions changed',
                        ', '.join(sorted(old - set(perms))) and 'removed: ' + ', '.join(sorted(old - set(perms))),
                        ', '.join(sorted(set(perms) - old)) and 'added: ' + ', '.join(sorted(set(perms) - old)))
                if (role.name, role.base_type) != (name, base):
                    log(f'role:{name}', 'Role modified', f'{role.name} / {role.base_type}', f'{name} / {base}')
            role.name, role.description, role.base_type = name, f.get('description', '').strip()[:250], base
            role.permissions = json.dumps(perms)
            db.session.flush()
            for link in RbacUserRole.query.filter_by(role_id=role.id).all():
                holder = User.query.get(link.user_id)
                if holder:
                    sync_user(holder)
            db.session.commit()
            flash(f'✓ Role "{name}" saved.', 'success')
            return redirect(url_for('access.roles'))
    source = role or copy
    return render_template('rbac/role_form.html', role=role, locked=locked, bases=rbac.BASE_TYPES,
                           name=role.name if role else (f'{copy.name} (copy)' if copy else ''),
                           desc=source.description if source else '',
                           base=source.base_type if source else 'employee',
                           chosen=rbac.role_perms(source) if source else set(), catalogue=rbac.CATALOGUE,
                           holders=[User.query.get(x.user_id) for x in
                                    RbacUserRole.query.filter_by(role_id=role.id)] if role else [])


@admin.route('/roles/<int:rid>/delete', methods=['POST'])
def role_delete(rid):
    role = RbacRole.query.get_or_404(rid)
    if role.is_system or RbacUserRole.query.filter_by(role_id=rid).count():
        flash('Built-in roles and roles that are in use cannot be deleted.', 'error')
    elif not can_grant(rbac.role_perms(role)):
        flash('That role has more access than yours.', 'error')
    else:
        log(f'role:{role.name}', 'Role deleted', old=', '.join(sorted(rbac.role_perms(role))))
        db.session.delete(role)
        db.session.commit()
        flash('✓ Role deleted.', 'success')
    return redirect(url_for('access.roles'))


# ── Departments ──────────────────────────────────────────────────────────────

def _new_department(name, code):
    """Early departments were inserted with fixed ids, so the PostgreSQL counter can lag behind."""
    for attempt in range(30):
        d = Department(name=name, code=code)
        db.session.add(d)
        try:
            db.session.flush()
            return d
        except IntegrityError:
            db.session.rollback()
            if attempt == 29:
                raise


@admin.route('/departments', methods=['GET', 'POST'])
def departments():
    info = {d.department_id: d for d in RbacDepartment.query.all()}
    if request.method == 'POST':
        f = request.form
        did = f.get('id', type=int)
        name, code = f.get('name', '').strip()[:100], f.get('code', '').strip().upper()[:10]
        parent, manager = f.get('parent_id', type=int), f.get('manager_id', type=int)
        clash = Department.query.filter(Department.code == code, Department.id != (did or 0)).first()
        loop, step = False, parent
        while step and did:
            if step == did:
                loop = True
                break
            step = info[step].parent_id if step in info else None
        if not (name and code):
            flash('Name and code are required.', 'error')
        elif clash:
            flash('That code is already used.', 'error')
        elif loop:
            flash('A department cannot sit under itself.', 'error')
        else:
            d = Department.query.get_or_404(did) if did else _new_department(name, code)
            if not did:
                log(f'department:{name}', 'Department created', new=code)
            elif (d.name, d.code) != (name, code):
                log(f'department:{name}', 'Department modified', f'{d.name} ({d.code})', f'{name} ({code})')
            d.name, d.code = name, code
            meta = info.get(d.id) or RbacDepartment(department_id=d.id)
            if meta.parent_id != parent:
                log(f'department:{name}', 'Department hierarchy changed',
                    _names([meta.parent_id], Department), _names([parent], Department))
            if meta.manager_id != manager:
                log(f'department:{name}', 'Department manager changed',
                    name_of(User.query.get(meta.manager_id or 0)), name_of(User.query.get(manager or 0)))
            meta.parent_id, meta.manager_id = parent, manager
            db.session.add(meta)
            db.session.commit()
            flash(f'✓ {name} saved.', 'success')
        return redirect(url_for('access.departments'))
    rows = Department.query.order_by(Department.name).all()
    members = {}
    for u in User.query.filter(User.is_active.is_(True)).all():
        members.setdefault(u.department_id, []).append(u)
    return render_template('rbac/departments.html', rows=rows, info=info, members=members,
                           users=User.query.filter(User.is_active.is_(True)).order_by(User.full_name).all())


@admin.route('/log')
def access_log():
    q = request.args.get('q', '').strip()
    rows = RbacLog.query
    if q:
        like = f'%{q}%'
        rows = rows.filter(db.or_(RbacLog.target.ilike(like), RbacLog.actor.ilike(like),
                                  RbacLog.operation.ilike(like)))
    return render_template('rbac/log.html', rows=rows.order_by(RbacLog.id.desc()).limit(500).all(), q=q)


def init_app(app, *, hash_pw, generate, email, stash):
    _app.update(hash=hash_pw, generate=generate, email=email, stash=stash)
    app.register_blueprint(admin)
