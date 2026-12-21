# -*- coding: utf-8 -*-
"""Backfill identity registry provenance without changing accounting rows."""
import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    cr.execute("""
        WITH source_alias AS (
            SELECT id AS source_id, akahu_account_id AS remote_id
              FROM akahu_account WHERE COALESCE(akahu_account_id, '') != ''
            UNION
            SELECT a.id, s.current_akahu_account_id FROM akahu_account a
              JOIN akahu_sync_state s ON s.journal_id = a.journal_id
             WHERE COALESCE(s.current_akahu_account_id, '') != ''
            UNION
            SELECT a.id, s.previous_akahu_account_id FROM akahu_account a
              JOIN akahu_sync_state s ON s.journal_id = a.journal_id
             WHERE COALESCE(s.previous_akahu_account_id, '') != ''
        ), identity_scope AS (
            SELECT i.id AS identity_id, alias.source_id
              FROM akahu_transaction_identity i
              JOIN source_alias alias ON alias.remote_id = i.akahu_account_id
            UNION
            SELECT i.id, alias.source_id
              FROM akahu_transaction_identity i
              JOIN account_bank_statement_line l ON l.id = i.statement_line_id
              JOIN source_alias alias ON alias.remote_id = l.akahu_account_id
        ), unambiguous AS (
            SELECT identity_id, MIN(source_id) AS source_id
              FROM identity_scope GROUP BY identity_id
            HAVING COUNT(DISTINCT source_id) = 1
        )
        UPDATE akahu_transaction_identity i
           SET source_account_id = scope.source_id
          FROM unambiguous scope
         WHERE i.id = scope.identity_id AND i.source_account_id IS NULL
    """)
    _logger.info('Akahu migration: assigned %s existing registry source links; no accounting rows changed.', cr.rowcount)
