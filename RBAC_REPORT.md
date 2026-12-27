# AviaS – User Management and Role-Based Access

Built on the existing application. Not yet uploaded; not tested on the live PostgreSQL database.

## 1. Architecture before

- `users.role` (a text value) and `users.permissions` (module checkboxes) controlled access.
- A path-based check ran before each page; it skipped every `/api/` address.
- Managers and employees were limited to their own department.
- Four account types could be chosen on the user form.

## 2. Gaps found

| Gap | Now |
|---|---|
| Any signed-in web account could use the mobile-employee admin API (list, create, delete, reset password) | Needs the employee permissions |
| Ordinary employees could open pages to write bulletins and newsletters, the email log and everyone's training records | Needs the management permission |
| Uploaded evidence in `static/evidence` could be downloaded without signing in | Signed in, and allowed for that record |
| A disabled account stayed signed in for up to 7 days | Signed out on its next click |
| Pages not covered by a rule were open | Anything not listed is refused |

## 3. What was built

- `rbac.py`: permission list, roles, effective permissions, department scope, one server-side check for every request.
- `rbac_admin.py`: Users, Roles, Departments, Access preview, Access log.
- Nine editable role templates. A user has one primary role, any number of extra roles, and individual add/remove changes.
- Each role "behaves like" an existing account type, so existing workflows keep working.
- Department hierarchy and managers; each user has a position and a direct manager.
- One dashboard panel on both dashboards: personal tasks, deadlines, notifications, activity; team figures only with permission.
- Team task list with employee, module, status, priority and due-date filters.
- A Manager can give a team member a task on an audit finding they own.
- Nobody can give out more access than they hold. The last System Administrator cannot be removed.

Team rule: open tasks follow the employee's current department or direct manager. Completed tasks stay with the department where they were done.

## 4. Database

New tables only: `rbac_roles`, `rbac_user_roles`, `rbac_overrides`, `rbac_profiles`, `rbac_departments`, `rbac_log`.
One column added to `task_assignments` (the task table from the previous update).
`users` and `departments` are not altered. To reverse: restore the previous files; the new tables are then ignored.

## 5. Existing accounts after upload

No role is assigned automatically. Each account keeps what it had, except:

- Employees and Managers lose the content-writing and company-wide pages listed in section 2.
- Accountable Manager and Auditor accounts can no longer create actions, investigations, compliance items or promotion content.
- Quality, Accountable Manager and Auditor accounts now see the company-wide hazard, investigation, MOC and risk lists. Quality also sees compliance.

## 6. Tests

391 checks passed, 0 failed, on a local SQLite copy with made-up accounts.

| Scenario | Result |
|---|---|
| A. Ground employee sees only own tasks; changed IDs refused | Passed |
| B. Ground Manager sees own and team tasks, not Flight Operations | Passed |
| C. Flight Manager, the reverse | Passed |
| D. Finding work for an employee: notification, dashboard, workspace; finding and audit closed | Passed, using a task from the Manager (see below) |
| E. Two roles on one account | Passed |
| F. Department transfer keeps history and ownership | Passed |
| G. Unauthorised pages, API calls and file downloads blocked | Passed |

Also tested: every page for five roles, a read-only account sending every change request (nothing altered), and upgrading a database made by the previous version.

## 7. Differences from the request

- A finding's **owner** must still be a Department Manager (your earlier workflow). Employees receive a task on the finding.
- "Approve" and "Return" are one permission, **Review submissions**. Closing findings and actions is separate.
- There is one **Export** permission, not one per module. Attachment download follows access to the record.
- There is no separate "escalate" permission: overdue team tasks notify the manager automatically.

## 8. Limitations

- Not tested: the live PostgreSQL database, real email, the mobile app.
- Roles do not apply to mobile-app employee accounts or to the separate SAG sign-in.
- People still see their own department's records when their role allows viewing them.
- The public report-status lookup by reference number is unchanged.
- The default `admin` password is written in `app.py`. Change it.
- Already failing before this change, not fixed: Excel export of hazards, investigations, findings and bulletins; the SPI summary PDF; the governance dashboard widget.

## 9. Modified files

New: `rbac.py`, `rbac_admin.py`, `templates/rbac/` (9 files).
Changed: `app.py`, `models.py`, `tasks.py`, `audit_module.py`, `templates/base.html`, `templates/dashboard/dashboard.html`, `templates/user/dashboard.html`, `templates/tasks/list.html`, `templates/action/action_detail.html`, `templates/hazard/hazard_detail.html`, `templates/admin/safety_reports_combined.html`, `templates/risk/risk_register.html`.

`UPLOAD_FIX/` also holds the earlier files that were waiting to be uploaded.
