"""
AviaS Demo Data Cleanup Script
================================
Run this ONCE against your production PostgreSQL to audit and optionally
remove all demonstration / sample records.

Usage:
  1. Set DATABASE_URL to your Render PostgreSQL connection string.
  2. Run:  python cleanup_demo_data.py --audit        (see what's there, touch nothing)
           python cleanup_demo_data.py --clean        (delete after showing summary + confirm)
           python cleanup_demo_data.py --clean --yes  (non-interactive, skip the prompt)

What is PRESERVED:
  - users          (all login accounts)
  - departments    (FO / ME / GO / CC / SD — system config)
  - safety_roles   (role definitions)
  - doc_categories (document category definitions)

What is CLEARED (all data records across every operational table):
  Every other table is truncated in dependency order.
"""

import os, sys, argparse
import sqlalchemy as sa

# ── Connection ─────────────────────────────────────────────────────────────────
DATABASE_URL = os.environ.get('DATABASE_URL', '')
if not DATABASE_URL:
    # Try local SQLite fallback for testing
    DATABASE_URL = 'sqlite:///sms.db'

# SQLAlchemy uses postgresql:// but Render gives postgres://
if DATABASE_URL.startswith('postgres://'):
    DATABASE_URL = DATABASE_URL.replace('postgres://', 'postgresql://', 1)

engine = sa.create_engine(DATABASE_URL)

# ── Tables that must NOT be deleted (system config) ───────────────────────────
PRESERVE = {
    'users',
    'departments',
    'safety_roles',
    'doc_categories',
}

# ── Deletion order (children before parents to respect FK constraints) ─────────
# Any table not listed here but found in the DB will be appended at the end.
DELETE_ORDER = [
    # Action / workflow leaves
    'audit_verification_items',
    'audit_checklists',
    'audit_findings',
    'audit_actions',
    'audit_schedules',
    'audits',
    'audit_plans',
    'checklist_template_items',
    'checklist_templates',

    # Risk / SRM leaves
    'ra_checklist_items',
    'ra_controls',
    'ra_mitigations',
    'ra_review_cycles',
    'ra_reviews',
    'ra_rows',
    'risk_actions',
    'risk_occurrences',
    'risk_acceptances',
    'controls',
    'risks',
    'hazards',
    'risk_assessments',

    # Reporting
    'report_feedback',
    'confidential_access_logs',
    'confidential_reports',
    'voluntary_reports',
    'asr_reports',
    'hazard_reports',

    # Investigation
    'investigation_events',
    'investigation_timelines',
    'findings',
    'investigations',

    # Actions (corrective)
    'action_history',
    'actions',

    # MOC
    'moc_hazards',
    'moc_milestones',
    'moc_stakeholders',
    'moc_updates',
    'moc',

    # SPI
    'spi_escalations',
    'spi_data',
    'spi_indicators',
    'leading_indicator_configs',

    # Safety promotion
    'survey_responses',
    'safety_surveys',
    'safety_promo_reads',
    'safety_promo_acks',
    'safety_campaigns',
    'safety_newsletters',
    'safety_bulletins',
    'lessons_learned',
    'trainings',

    # Document management
    'doc_read_records',
    'doc_acknowledgements',
    'doc_distributions',
    'doc_versions',
    'document_links',
    'distribution_lists',
    'controlled_docs',
    'sms_documents',

    # Governance
    'srb_decisions',
    'srb_attendees',
    'srb_agenda_items',
    'srb_meetings',
    'just_culture_policies',
    'safety_policies',
    'compliance_obligations',
    'regulatory_notifications',
    'safety_recommendations',
    'governance_audit_log',
    'risk_assessments',  # duplicate safe — skipped if already processed

    # People / org
    'employee_notification_log',
    'employees',
    'safety_personnel',
    'accountable_executives',

    # ERP / emergency
    'erp_drills',
    'erp_activations',
    'erp',

    # Auth / sessions
    'sod_violation_blocks',
    'api_tokens',
    'device_tokens',

    # Misc
    'email_logs',
    'demo_leads',       # demo request leads from book-a-demo form — safe to clear
]

def get_all_tables(conn):
    insp = sa.inspect(engine)
    return set(insp.get_table_names())

def audit(conn, tables):
    print('\n' + '='*62)
    print('  AviaS — Demo Data Audit Report')
    print('='*62)
    non_empty = {}
    empty     = []
    preserved = []
    for t in sorted(tables):
        if t in PRESERVE:
            count = conn.execute(sa.text(f'SELECT COUNT(*) FROM "{t}"')).scalar()
            preserved.append((t, count))
        else:
            count = conn.execute(sa.text(f'SELECT COUNT(*) FROM "{t}"')).scalar()
            if count > 0:
                non_empty[t] = count
            else:
                empty.append(t)

    print(f'\n  PRESERVED (will NOT be deleted):')
    for t, c in preserved:
        print(f'    ✅  {t:<35} {c:>6} row(s)')

    if non_empty:
        print(f'\n  WILL BE CLEARED ({len(non_empty)} table(s) with data):')
        total = 0
        for t, c in sorted(non_empty.items(), key=lambda x: -x[1]):
            print(f'    🗑️   {t:<35} {c:>6} row(s)')
            total += c
        print(f'\n    Total records to delete: {total:,}')
    else:
        print(f'\n  ✅  No data records found in operational tables — database is already clean.')

    if empty:
        print(f'\n  ALREADY EMPTY ({len(empty)} table(s)):')
        for t in sorted(empty):
            print(f'    —   {t}')

    print()
    return non_empty

def clean(conn, non_empty, yes=False):
    if not non_empty:
        print('Nothing to delete. Done.')
        return

    if not yes:
        answer = input('  Proceed with deletion? Type YES to confirm: ').strip()
        if answer != 'YES':
            print('  Aborted — no data deleted.')
            return

    print('\n  Deleting records…')
    seen = set()
    ordered = [t for t in DELETE_ORDER if t in non_empty and t not in seen and not seen.add(t)]
    # Append any table in non_empty not covered by DELETE_ORDER
    for t in non_empty:
        if t not in seen:
            ordered.append(t)
            seen.add(t)

    deleted = {}
    for t in ordered:
        try:
            result = conn.execute(sa.text(f'DELETE FROM "{t}"'))
            deleted[t] = result.rowcount
            print(f'    ✅  {t:<35} {result.rowcount:>6} row(s) deleted')
        except Exception as e:
            print(f'    ❌  {t:<35} ERROR: {e}')
            conn.rollback()

    conn.commit()
    total = sum(deleted.values())
    print(f'\n  ✅  Cleanup complete. {total:,} records removed.')
    print('  Departments and user accounts preserved.\n')

def main():
    parser = argparse.ArgumentParser(description='AviaS demo data audit / cleanup')
    parser.add_argument('--audit', action='store_true', help='Audit only — touch nothing')
    parser.add_argument('--clean', action='store_true', help='Delete demo data after audit')
    parser.add_argument('--yes',   action='store_true', help='Skip confirmation prompt')
    args = parser.parse_args()

    if not args.audit and not args.clean:
        parser.print_help()
        sys.exit(0)

    print(f'\n  Connecting to: {DATABASE_URL[:40]}…')
    with engine.connect() as conn:
        tables = get_all_tables(conn)
        non_empty = audit(conn, tables)
        if args.clean:
            clean(conn, non_empty, yes=args.yes)

if __name__ == '__main__':
    main()
