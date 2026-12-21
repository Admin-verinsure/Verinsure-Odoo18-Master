# -*- coding: utf-8 -*-
"""Read-only preflight for source-scoped Akahu transaction identities.

This runs before ORM creates the new source-account columns. It only SELECTs
until every old Akahu line/identity is provably assigned to one source account.
If not, it aborts without changing schema or accounting records.
"""
from psycopg2 import sql

_SOURCE_ALIAS_CTE = """
    WITH source_alias AS (
        SELECT a.id AS source_account_id, a.akahu_account_id AS remote_id
          FROM akahu_account a
         WHERE a.akahu_account_id IS NOT NULL AND a.akahu_account_id != ''
        UNION
        SELECT a.id, s.current_akahu_account_id
          FROM akahu_account a JOIN akahu_sync_state s ON s.journal_id = a.journal_id
         WHERE s.current_akahu_account_id IS NOT NULL AND s.current_akahu_account_id != ''
        UNION
        SELECT a.id, s.previous_akahu_account_id
          FROM akahu_account a JOIN akahu_sync_state s ON s.journal_id = a.journal_id
         WHERE s.previous_akahu_account_id IS NOT NULL AND s.previous_akahu_account_id != ''
    ), line_scope AS (
        SELECT l.id AS line_id, alias.source_account_id
          FROM account_bank_statement_line l
          JOIN source_alias alias ON alias.remote_id = l.akahu_account_id
        UNION
        SELECT l.id, alias.source_account_id
          FROM account_bank_statement_line l
          JOIN akahu_transaction_identity i ON i.statement_line_id = l.id
          JOIN source_alias alias ON alias.remote_id = i.akahu_account_id
    ), identity_scope AS (
        SELECT i.id AS identity_id, alias.source_account_id
          FROM akahu_transaction_identity i
          JOIN source_alias alias ON alias.remote_id = i.akahu_account_id
        UNION
        SELECT i.id, ls.source_account_id
          FROM akahu_transaction_identity i
          JOIN line_scope ls ON ls.line_id = i.statement_line_id
    )
"""


def _abort_if_row(cr, reason, query):
    cr.execute(query)
    row = cr.fetchone()
    if row:
        raise RuntimeError('%s Example row: %s. No schema or accounting data changed.' % (reason, row))


def migrate(cr, version):
    # Stored remote account aliases must resolve to one stable Odoo source row.
    _abort_if_row(cr,
        'A stored Akahu account alias maps to multiple Odoo source accounts; upgrade blocked.',
        _SOURCE_ALIAS_CTE + """
        SELECT remote_id, ARRAY_AGG(DISTINCT source_account_id ORDER BY source_account_id)
          FROM source_alias
         GROUP BY remote_id
        HAVING COUNT(DISTINCT source_account_id) > 1
           AND (EXISTS (SELECT 1 FROM account_bank_statement_line l WHERE l.akahu_account_id = remote_id)
                OR EXISTS (SELECT 1 FROM akahu_transaction_identity i WHERE i.akahu_account_id = remote_id))
         LIMIT 1
        """)

    # Do not install source uniqueness while any existing Akahu record has zero
    # or multiple defensible source-account mappings.
    _abort_if_row(cr,
        'An Akahu statement line cannot be assigned to exactly one source account; upgrade blocked.',
        _SOURCE_ALIAS_CTE + """
        SELECT l.id, l.journal_id, l.akahu_account_id, l.akahu_transaction_id,
               l.unique_import_id, COUNT(DISTINCT ls.source_account_id) AS source_count
          FROM account_bank_statement_line l
          LEFT JOIN line_scope ls ON ls.line_id = l.id
         WHERE (COALESCE(l.akahu_transaction_id, '') != '' OR l.unique_import_id LIKE 'akahu-%')
         GROUP BY l.id, l.journal_id, l.akahu_account_id, l.akahu_transaction_id, l.unique_import_id
        HAVING COUNT(DISTINCT ls.source_account_id) != 1
         LIMIT 1
        """)
    _abort_if_row(cr,
        'An Akahu identity-registry row cannot be assigned to exactly one source account; upgrade blocked.',
        _SOURCE_ALIAS_CTE + """
        SELECT i.id, i.journal_id, i.akahu_account_id, i.akahu_transaction_id,
               COUNT(DISTINCT source.source_account_id) AS source_count
          FROM akahu_transaction_identity i
          LEFT JOIN identity_scope source ON source.identity_id = i.id
         WHERE i.akahu_transaction_id IS NOT NULL AND i.akahu_transaction_id != ''
         GROUP BY i.id, i.journal_id, i.akahu_account_id, i.akahu_transaction_id
        HAVING COUNT(DISTINCT source.source_account_id) != 1
         LIMIT 1
        """)

    # Same-row explicit ID and legacy key must agree.
    _abort_if_row(cr,
        'A statement line explicit Akahu ID conflicts with its legacy import key; upgrade blocked.',
        """
        SELECT id, journal_id, akahu_account_id, akahu_transaction_id, unique_import_id
          FROM account_bank_statement_line
         WHERE COALESCE(akahu_transaction_id, '') != ''
           AND unique_import_id LIKE 'akahu-%'
           AND unique_import_id != 'akahu-' || akahu_transaction_id
           AND NOT (unique_import_id LIKE 'akahu-src-%'
                    AND RIGHT(unique_import_id, LENGTH(akahu_transaction_id)) = akahu_transaction_id)
         LIMIT 1
        """)

    _abort_if_row(cr,
        'A source-namespaced import key names a different source account or transaction ID; upgrade blocked.',
        _SOURCE_ALIAS_CTE + """
        SELECT l.id, scope.source_account_id, l.akahu_transaction_id, l.unique_import_id
          FROM account_bank_statement_line l
          JOIN line_scope scope ON scope.line_id = l.id
         WHERE COALESCE(l.akahu_transaction_id, '') != ''
           AND l.unique_import_id LIKE 'akahu-src-%'
           AND l.unique_import_id != 'akahu-src-' || scope.source_account_id || '-' || l.akahu_transaction_id
         LIMIT 1
        """)

    # Explicit transaction ID and its legacy key cannot designate two different
    # lines, including across destination journals after card routing.
    _abort_if_row(cr,
        'An explicit Akahu ID and legacy import ID identify different statement lines; upgrade blocked.',
        _SOURCE_ALIAS_CTE + """
        SELECT explicit.id, legacy.id, explicit.akahu_transaction_id,
               explicit.journal_id, legacy.journal_id, src.source_account_id
          FROM account_bank_statement_line explicit
          JOIN line_scope src ON src.line_id = explicit.id
          JOIN account_bank_statement_line legacy
            ON legacy.id != explicit.id
           AND legacy.unique_import_id IN (
                'akahu-' || explicit.akahu_transaction_id,
                'akahu-src-' || src.source_account_id || '-' || explicit.akahu_transaction_id
           )
          JOIN line_scope legacy_scope
            ON legacy_scope.line_id = legacy.id
           AND legacy_scope.source_account_id = src.source_account_id
         WHERE COALESCE(explicit.akahu_transaction_id, '') != ''
         LIMIT 1
        """)

    # Akahu documents settled transaction IDs as unique in its system; reject
    # any duplicate ID, including across source accounts or destination journals.
    _abort_if_row(cr,
      'Duplicate globally unique Akahu transaction IDs exist on statement lines; upgrade blocked.',
      """
      SELECT l.akahu_transaction_id, ARRAY_AGG(l.id ORDER BY l.id),
           ARRAY_AGG(DISTINCT l.journal_id)
          FROM account_bank_statement_line l
         WHERE l.akahu_transaction_id IS NOT NULL
       GROUP BY l.akahu_transaction_id
      HAVING COUNT(*) > 1
         LIMIT 1
        """)
    _abort_if_row(cr,
      'Duplicate globally unique Akahu transaction IDs exist in the identity registry; upgrade blocked.',
      """
      SELECT i.akahu_transaction_id, ARRAY_AGG(i.id ORDER BY i.id),
           ARRAY_AGG(DISTINCT i.journal_id)
          FROM akahu_transaction_identity i
         WHERE i.akahu_transaction_id IS NOT NULL
       GROUP BY i.akahu_transaction_id
      HAVING COUNT(*) > 1
         LIMIT 1
        """)

    # All data checks passed. Drop only the old .8.3 journal-scoped constraints;
    # Odoo schema sync then installs the source-account-scoped constraints.
    obsolete = {
        'account_bank_statement_line': 'UNIQUE (journal_id, akahu_transaction_id)',
        'akahu_transaction_identity': 'UNIQUE (journal_id, akahu_transaction_id)',
    }
    for table, definition in obsolete.items():
        cr.execute("""
            SELECT conname
              FROM pg_constraint
             WHERE conrelid = %s::regclass
               AND contype = 'u'
               AND pg_get_constraintdef(oid) = %s
        """, (table, definition))
        for (constraint_name,) in cr.fetchall():
            cr.execute(sql.SQL('ALTER TABLE {} DROP CONSTRAINT {}').format(
                sql.Identifier(table), sql.Identifier(constraint_name),
            ))
