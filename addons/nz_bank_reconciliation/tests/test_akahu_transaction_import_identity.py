# -*- coding: utf-8 -*-
from unittest import mock
import importlib.util
from pathlib import Path

from psycopg2 import IntegrityError
from odoo import api, fields
from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase


@tagged('post_install', '-at_install')
class TestAkahuTransactionImportIdentity(TransactionCase):
    """Run on a disposable Odoo database; all API calls below are mocked."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Engine = cls.env['akahu.sync.engine'].sudo()
        cls.Line = cls.env['account.bank.statement.line'].sudo()
        cls.Identity = cls.env['akahu.transaction.identity'].sudo()
        cls._journal_seq = 0
        cls.credential = cls.env['akahu.credential'].sudo().create({
            'company_id': cls.env.company.id,
            'app_token': 'app_token_identity_test',
            'user_access_token': 'user_token_identity_test',
        })

    def _account(self, suffix='one'):
        type(self)._journal_seq += 1
        journal = self.env['account.journal'].sudo().create({
            'name': 'Akahu identity %s' % suffix,
            'code': 'I%04d' % type(self)._journal_seq,
            'type': 'bank',
            'company_id': self.env.company.id,
        })
        return self.env['akahu.account'].sudo().create({
            'company_id': self.env.company.id,
            'credential_id': self.credential.id,
            'journal_id': journal.id,
            'akahu_account_id': 'acc_identity_%s' % suffix,
            'akahu_status': 'ACTIVE',
        })

    def _tx(self, tx_id='tx_identity_one', **extra):
        tx = {
            '_id': tx_id,
            'date': fields.Datetime.to_string(fields.Datetime.now()).replace(' ', 'T') + 'Z',
            'amount': -42.50,
            'type': 'TRANSFER',
            'description': 'Payment',
            'meta': {'reference': 'SAME', 'code': 'PAY', 'other_account': 'Counterparty'},
            '_connection': 'conn_identity_one',
        }
        tx.update(extra)
        return tx

    def _sync(self, account, transactions, **context):
        transactions = [
            dict(tx, _account=tx.get('_account') or account.akahu_account_id)
            for tx in transactions
        ]
        def api_get(token, path, params=None):
            if path == '/accounts':
                return {'success': True, 'items': [{
                    '_id': account.akahu_account_id, 'status': 'ACTIVE',
                }]}
            self.assertEqual(path, '/accounts/%s/transactions' % account.akahu_account_id)
            return {'success': True, 'items': transactions, 'cursor': {'current': 'cur_identity'}}

        with mock.patch.object(type(self.credential), '_api_get', side_effect=api_get):
            return self.Engine.with_context(**context).sync_account(account, trigger_source='manual_account')

    def _lines(self, account):
        return self.Line.search([('journal_id', '=', account.journal_id.id)])

    def _migration(self, name):
        path = Path(__file__).parents[1] / 'migrations' / '18.0.1.8.4' / name
        spec = importlib.util.spec_from_file_location('akahu_test_%s' % name.replace('-', '_'), path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _run_read_only_preflight(self):
        """Execute real preflight SELECTs on the isolated Odoo test DB, but no DDL."""
        self.env.flush_all()
        cr = self.env.cr

        class SelectOnlyCursor:
            constraint_query = False

            def execute(self, query, params=None):
                if 'FROM pg_constraint' in query:
                    self.constraint_query = True
                    return
                self.constraint_query = False
                if not query.lstrip().upper().startswith(('SELECT', 'WITH')):
                    raise AssertionError('The test preflight must not execute schema DDL')
                cr.execute(query, params)

            def fetchone(self):
                return cr.fetchone()

            def fetchall(self):
                return [] if self.constraint_query else cr.fetchall()

        self._migration('pre-migrate.py').migrate(SelectOnlyCursor(), '18.0.1.8.3')

    def test_migration_allows_unresolved_line_and_registry_without_changes(self):
        account = self._account('migration_unknown')
        tx = self._tx('trans_migration_unknown')
        vals = self.Engine._map_transaction_to_statement_line(tx, account)
        vals.update({
            'akahu_source_account_id': False,
            'akahu_account_id': False,
            'akahu_connection_id': False,
            'unique_import_id': 'akahu-trans_migration_unknown',
        })
        line = self.Line.create(vals)
        identity = self.Identity.create({
            'journal_id': account.journal_id.id,
            'company_id': self.env.company.id,
            'akahu_transaction_id': tx['_id'],
            'statement_line_id': line.id,
        })
        fields_to_check = ['id', 'move_id', 'amount', 'date', 'payment_ref', 'statement_id',
                           'is_reconciled', 'unique_import_id', 'akahu_transaction_id',
                           'akahu_account_id', 'akahu_connection_id', 'akahu_source_account_id']
        original_line = line.read(fields_to_check)
        self._run_read_only_preflight()
        self._run_read_only_preflight()
        post_migration = self._migration('post-migrate.py')
        post_migration.migrate(self.env.cr, '18.0.1.8.3')
        post_migration.migrate(self.env.cr, '18.0.1.8.3')
        identity.invalidate_recordset(['source_account_id', 'statement_line_id', 'akahu_transaction_id'])
        line.invalidate_recordset(fields_to_check)
        self.assertEqual(line.read(fields_to_check), original_line)
        self.assertFalse(identity.source_account_id)
        self.assertEqual(identity.statement_line_id, line)
        self.assertEqual(identity.akahu_transaction_id, tx['_id'])

    def test_migration_backfills_only_proven_registry_source_and_is_retry_safe(self):
        account = self._account('migration_known')
        tx = self._tx('trans_migration_known')
        vals = self.Engine._map_transaction_to_statement_line(tx, account)
        vals.update({'akahu_source_account_id': False, 'unique_import_id': 'akahu-trans_migration_known'})
        line = self.Line.create(vals)
        identity = self.Identity.create({
            'journal_id': account.journal_id.id,
            'company_id': self.env.company.id,
            'akahu_account_id': account.akahu_account_id,
            'akahu_transaction_id': tx['_id'],
            'statement_line_id': line.id,
        })
        fields_to_check = ['id', 'move_id', 'amount', 'date', 'unique_import_id',
                           'akahu_transaction_id', 'akahu_source_account_id']
        original_line = line.read(fields_to_check)
        self._run_read_only_preflight()
        post_migration = self._migration('post-migrate.py')
        post_migration.migrate(self.env.cr, '18.0.1.8.3')
        post_migration.migrate(self.env.cr, '18.0.1.8.3')
        identity.invalidate_recordset(['source_account_id', 'statement_line_id'])
        line.invalidate_recordset(fields_to_check)
        self.assertEqual(identity.source_account_id, account)
        self.assertEqual(identity.statement_line_id, line)
        self.assertEqual(line.read(fields_to_check), original_line)

    def test_migration_still_blocks_multiple_possible_source_accounts(self):
        first = self._account('migration_ambiguous_a')
        second = self._account('migration_ambiguous_b')
        second.write({'akahu_account_id': first.akahu_account_id})
        tx = self._tx('trans_migration_ambiguous')
        vals = self.Engine._map_transaction_to_statement_line(tx, first)
        vals.update({'akahu_source_account_id': False, 'unique_import_id': 'akahu-trans_migration_ambiguous'})
        line = self.Line.create(vals)
        with self.assertRaisesRegex(RuntimeError, 'multiple Odoo source accounts'):
            self._run_read_only_preflight()
        self.assertTrue(line.exists())
        self.assertFalse(line.akahu_source_account_id)

    def test_migration_still_blocks_contradictory_line_and_registry_owners(self):
        first = self._account('migration_evidence_a')
        second = self._account('migration_evidence_b')
        tx = self._tx('trans_migration_evidence')
        vals = self.Engine._map_transaction_to_statement_line(tx, first)
        vals.update({
            'akahu_source_account_id': False,
            'akahu_account_id': second.akahu_account_id,
            'unique_import_id': 'akahu-trans_migration_evidence',
        })
        line = self.Line.create(vals)
        identity = self.Identity.create({
            'journal_id': first.journal_id.id,
            'company_id': self.env.company.id,
            'akahu_account_id': first.akahu_account_id,
            'akahu_transaction_id': tx['_id'],
            'statement_line_id': line.id,
        })
        with self.assertRaisesRegex(RuntimeError, 'multiple possible source accounts'):
            self._run_read_only_preflight()
        self.assertFalse(line.akahu_source_account_id)
        self.assertFalse(identity.source_account_id)
        self.assertEqual(identity.statement_line_id, line)

    def test_migration_blocks_explicit_and_unresolved_legacy_key_conflict(self):
        account = self._account('migration_key_conflict')
        tx = self._tx('trans_migration_key_conflict')
        vals = self.Engine._map_transaction_to_statement_line(tx, account)
        vals.update({'akahu_source_account_id': False, 'akahu_account_id': False,
                     'unique_import_id': 'akahu-src-%s-%s' % (account.id, tx['_id'])})
        explicit = self.Line.create(vals)
        vals.update({'akahu_transaction_id': False, 'unique_import_id': 'akahu-%s' % tx['_id']})
        legacy = self.Line.create(vals)
        with self.assertRaisesRegex(RuntimeError, 'identify different statement lines'):
            self._run_read_only_preflight()
        self.assertTrue(explicit.exists())
        self.assertTrue(legacy.exists())

    def test_first_import_stores_actual_id_and_identity_metadata(self):
        account = self._account()
        tx = self._tx()
        result = self._sync(account, [tx])
        self.assertEqual(result['imported'], 1)
        line = self._lines(account)
        self.assertEqual(line.akahu_transaction_id, tx['_id'])
        self.assertEqual(line.unique_import_id, 'akahu-src-%s-%s' % (account.id, tx['_id']))
        self.assertEqual(line.akahu_account_id, account.akahu_account_id)
        self.assertEqual(line.akahu_connection_id, tx['_connection'])
        self.assertTrue(line.akahu_transaction_fingerprint)

    def test_same_id_replay_after_cache_reload_is_skipped(self):
        account = self._account()
        tx = self._tx()
        self._sync(account, [tx])
        self.env.flush_all()
        self.env.invalidate_all()
        result = self._sync(account, [tx])
        self.assertEqual(result['imported'], 0)
        self.assertEqual(result['skipped_by_id'], 1)
        self.assertEqual(len(self._lines(account)), 1)

    def test_token_rotation_does_not_change_transaction_identity(self):
        account = self._account()
        tx = self._tx()
        self._sync(account, [tx])
        self.credential.write({'user_access_token': 'user_token_identity_rotated'})
        result = self._sync(account, [tx])
        self.assertEqual(result['imported'], 0)
        self.assertEqual(len(self._lines(account)), 1)

    def test_revocation_reconnection_and_changed_account_ids_do_not_duplicate(self):
        account = self._account()
        tx = self._tx()
        self._sync(account, [tx])
        original = self._lines(account)
        self.credential._invalidate_user_access('Access revoked')
        self.credential.write({'user_access_token': 'user_token_identity_new', 'connection_status': 'ok'})
        account.write({'akahu_account_id': 'acc_identity_reconnected', 'akahu_status': 'ACTIVE'})
        tx['_connection'] = 'conn_identity_reconnected'
        result = self._sync(account, [tx])
        self.assertEqual(result['imported'], 0)
        self.assertEqual(self._lines(account), original)

    def test_historical_refetch_skips_same_id(self):
        account = self._account()
        tx = self._tx(date='2020-01-01T00:00:00Z')
        self._sync(account, [tx])
        result = self._sync(account, [tx])
        self.assertEqual(result['imported'], 0)
        self.assertEqual(len(self._lines(account)), 1)

    def test_distinct_ids_with_identical_metadata_both_import(self):
        account = self._account()
        first = self._tx('tx_distinct_one')
        second = dict(first, _id='tx_distinct_two')
        result = self._sync(account, [first, second])
        self.assertEqual(result['imported'], 2)
        self.assertEqual(set(self._lines(account).mapped('akahu_transaction_id')),
                         {'tx_distinct_one', 'tx_distinct_two'})

    def test_duplicate_id_in_single_api_page_imports_once(self):
        account = self._account()
        tx = self._tx()
        result = self._sync(account, [tx, dict(tx)])
        self.assertEqual(result['imported'], 1)
        self.assertEqual(result['skipped_by_id'], 1)
        self.assertEqual(len(self._lines(account)), 1)

    def test_legacy_explicit_id_is_found_despite_different_import_id(self):
        account = self._account()
        tx = self._tx()
        vals = self.Engine._map_transaction_to_statement_line(tx, account)
        vals['unique_import_id'] = 'legacy_bank_import_value'
        line = self.Line.create(vals)
        original = line.read(['amount', 'date', 'payment_ref', 'unique_import_id', 'move_id', 'statement_id', 'is_reconciled'])
        result = self._sync(account, [tx])
        self.assertEqual(result['imported'], 0)
        self.assertEqual(self._lines(account), line)
        self.assertEqual(line.read(['amount', 'date', 'payment_ref', 'unique_import_id', 'move_id', 'statement_id', 'is_reconciled']), original)
        identity = self.Identity.search([('source_account_id', '=', account.id)])
        self.assertEqual(identity.statement_line_id, line)

    def test_legacy_id_without_import_id_or_registry_is_skipped(self):
        account = self._account()
        tx = self._tx()
        vals = self.Engine._map_transaction_to_statement_line(tx, account)
        vals['unique_import_id'] = False
        line = self.Line.create(vals)
        self.assertEqual(self._sync(account, [tx])['imported'], 0)
        self.assertEqual(self._lines(account), line)
        self.assertFalse(line.unique_import_id)

    def test_legacy_import_id_with_null_akahu_id_is_skipped_without_rewrite(self):
        account = self._account()
        tx = self._tx()
        vals = self.Engine._map_transaction_to_statement_line(tx, account)
        vals['akahu_transaction_id'] = False
        line = self.Line.create(vals)
        self.assertEqual(self._sync(account, [tx])['imported'], 0)
        self.assertEqual(self._lines(account), line)
        self.assertFalse(line.akahu_transaction_id)

    def test_legacy_line_uses_registry_source_without_updating_accounting_row(self):
        account = self._account('registry_source')
        tx = self._tx('trans_registry_source')
        vals = self.Engine._map_transaction_to_statement_line(tx, account)
        vals.update({
            'akahu_source_account_id': False,
            'akahu_account_id': False,
            'unique_import_id': 'akahu-trans_registry_source',
        })
        line = self.Line.create(vals)
        self.Identity.create({
            'journal_id': account.journal_id.id,
            'company_id': self.env.company.id,
            'source_account_id': account.id,
            'akahu_transaction_id': tx['_id'],
            'statement_line_id': line.id,
        })
        before = line.read(['amount', 'date', 'payment_ref', 'move_id', 'akahu_source_account_id', 'akahu_account_id'])
        self.assertEqual(self._sync(account, [tx])['imported'], 0)
        self.assertEqual(line.read(['amount', 'date', 'payment_ref', 'move_id', 'akahu_source_account_id', 'akahu_account_id']), before)

    def test_unresolved_legacy_explicit_id_blocks_replay_and_preserves_line(self):
        account = self._account('unresolved_id')
        tx = self._tx('trans_unresolved_id')
        vals = self.Engine._map_transaction_to_statement_line(tx, account)
        vals.update({
            'akahu_source_account_id': False,
            'akahu_account_id': False,
            'akahu_connection_id': False,
            'unique_import_id': 'akahu-trans_unresolved_id',
        })
        line = self.Line.create(vals)
        original = line.read([
            'id', 'move_id', 'amount', 'date', 'payment_ref', 'statement_id',
            'is_reconciled', 'unique_import_id', 'akahu_transaction_id',
            'akahu_account_id', 'akahu_connection_id', 'akahu_source_account_id',
        ])
        state = self.Engine._get_or_create_sync_state(account)
        checkpoint = state.committed_cursor
        with self.assertRaisesRegex(UserError, 'unresolved source account'):
            self._sync(account, [tx])
        self.assertEqual(state.committed_cursor, checkpoint)
        self.assertEqual(line.read(list(original[0])), original)
        self.assertEqual(self.Line.search_count([('akahu_transaction_id', '=', tx['_id'])]), 1)

    def test_unresolved_legacy_import_key_blocks_other_account(self):
        first = self._account('unknown_one')
        second = self._account('unknown_two')
        tx = self._tx('trans_unresolved_import_key')
        vals = self.Engine._map_transaction_to_statement_line(tx, first)
        vals.update({
            'akahu_transaction_id': False,
            'akahu_source_account_id': False,
            'akahu_account_id': False,
            'akahu_connection_id': False,
            'unique_import_id': 'akahu-trans_unresolved_import_key',
        })
        line = self.Line.create(vals)
        before = line.read(['id', 'move_id', 'amount', 'unique_import_id', 'akahu_transaction_id'])
        state = self.Engine._get_or_create_sync_state(second)
        with self.assertRaisesRegex(UserError, 'unresolved source account'):
            self._sync(second, [tx])
        self.assertFalse(state.committed_cursor)
        self.assertEqual(line.read(list(before[0])), before)
        self.assertEqual(self.Line.search_count([('unique_import_id', '=', 'akahu-trans_unresolved_import_key')]), 1)

    def test_unresolved_registry_identity_never_suppresses_replay(self):
        account = self._account('unknown_registry')
        tx = self._tx('trans_unknown_registry')
        vals = self.Engine._map_transaction_to_statement_line(tx, account)
        vals.update({
            'akahu_source_account_id': False,
            'akahu_account_id': False,
            'akahu_connection_id': False,
            'unique_import_id': 'akahu-trans_unknown_registry',
        })
        line = self.Line.create(vals)
        identity = self.Identity.create({
            'journal_id': account.journal_id.id,
            'company_id': self.env.company.id,
            'akahu_transaction_id': tx['_id'],
            'statement_line_id': line.id,
        })
        state = self.Engine._get_or_create_sync_state(account)
        with self.assertRaisesRegex(UserError, 'unresolved historical source account'):
            self._sync(account, [tx])
        self.assertFalse(state.committed_cursor)
        self.assertFalse(identity.source_account_id)
        self.assertEqual(identity.statement_line_id, line)
        self.assertFalse(line.akahu_source_account_id)

    def test_unresolved_orphan_registry_identity_stops_instead_of_claiming_source(self):
        account = self._account('unknown_orphan')
        tx = self._tx('trans_unknown_orphan')
        identity = self.Identity.create({
            'journal_id': account.journal_id.id,
            'company_id': self.env.company.id,
            'akahu_transaction_id': tx['_id'],
        })
        with self.assertRaisesRegex(UserError, 'unresolved historical source account'):
            self._sync(account, [tx])
        self.assertFalse(identity.source_account_id)
        self.assertFalse(identity.statement_line_id)
        self.assertFalse(self.Line.search([('akahu_transaction_id', '=', tx['_id'])]))

    def test_known_remote_account_id_allows_safe_legacy_replay(self):
        account = self._account('known_legacy')
        tx = self._tx('trans_known_legacy')
        vals = self.Engine._map_transaction_to_statement_line(tx, account)
        vals.update({'akahu_source_account_id': False, 'unique_import_id': 'akahu-trans_known_legacy'})
        line = self.Line.create(vals)
        before = line.read(['id', 'move_id', 'amount', 'akahu_transaction_id',
                            'akahu_account_id', 'akahu_source_account_id', 'unique_import_id'])
        self.assertEqual(self._sync(account, [tx])['imported'], 0)
        self.assertEqual(line.read(list(before[0])), before)
        self.assertEqual(self.Identity.search([
            ('akahu_transaction_id', '=', tx['_id']),
        ]).statement_line_id, line)

    def test_ambiguous_remote_account_alias_does_not_claim_legacy_record(self):
        first = self._account('alias_a')
        second = self._account('alias_b')
        second.write({'akahu_account_id': first.akahu_account_id})
        tx = self._tx('trans_ambiguous_alias')
        vals = self.Engine._map_transaction_to_statement_line(tx, first)
        vals.update({'akahu_source_account_id': False, 'unique_import_id': 'akahu-trans_ambiguous_alias'})
        line = self.Line.create(vals)
        with self.assertRaisesRegex(UserError, 'unresolved source account'):
            self._sync(first, [tx])
        self.assertFalse(line.akahu_source_account_id)
        self.assertFalse(self.Identity.search([('akahu_transaction_id', '=', tx['_id'])]))

    def test_different_id_with_identical_details_does_not_match_unresolved_legacy_line(self):
        first = self._account('unknown_details_one')
        second = self._account('unknown_details_two')
        old_tx = self._tx('trans_unknown_old')
        vals = self.Engine._map_transaction_to_statement_line(old_tx, first)
        vals.update({
            'akahu_source_account_id': False,
            'akahu_account_id': False,
            'akahu_connection_id': False,
            'unique_import_id': 'akahu-trans_unknown_old',
        })
        line = self.Line.create(vals)
        incoming = dict(old_tx, _id='trans_distinct_new')
        result = self._sync(second, [incoming])
        self.assertEqual(result['imported'], 1)
        self.assertTrue(line.exists())
        self.assertFalse(line.akahu_source_account_id)
        self.assertEqual(self.Line.search_count([
            ('akahu_transaction_id', 'in', [old_tx['_id'], incoming['_id']]),
        ]), 2)

    def test_conflicting_registry_and_statement_source_stops_replay(self):
        first = self._account('conflicting_owner_a')
        second = self._account('conflicting_owner_b')
        tx = self._tx('trans_conflicting_owner')
        vals = self.Engine._map_transaction_to_statement_line(tx, first)
        vals.update({'akahu_source_account_id': second.id, 'akahu_account_id': second.akahu_account_id})
        line = self.Line.create(vals)
        identity = self.Identity.create({
            'journal_id': first.journal_id.id,
            'company_id': self.env.company.id,
            'source_account_id': first.id,
            'akahu_transaction_id': tx['_id'],
            'statement_line_id': line.id,
        })
        with self.assertRaisesRegex(UserError, 'conflicting source-account evidence'):
            self._sync(first, [tx])
        self.assertEqual(identity.source_account_id, first)
        self.assertEqual(line.akahu_source_account_id, second)

    def test_conflicting_remote_line_account_does_not_inherit_registry_owner(self):
        first = self._account('conflicting_remote_a')
        second = self._account('conflicting_remote_b')
        tx = self._tx('trans_conflicting_remote')
        vals = self.Engine._map_transaction_to_statement_line(tx, first)
        vals.update({'akahu_source_account_id': False, 'akahu_account_id': second.akahu_account_id})
        line = self.Line.create(vals)
        identity = self.Identity.create({
            'journal_id': first.journal_id.id,
            'company_id': self.env.company.id,
            'source_account_id': first.id,
            'akahu_account_id': first.akahu_account_id,
            'akahu_transaction_id': tx['_id'],
            'statement_line_id': line.id,
        })
        with self.assertRaisesRegex(UserError, 'conflicting remote account evidence'):
            self._sync(first, [tx])
        self.assertEqual(identity.statement_line_id, line)
        self.assertFalse(line.akahu_source_account_id)

    def test_scoped_registry_preserves_linked_legacy_reconnect_alias(self):
        account = self._account('linked_legacy_alias')
        tx = self._tx('trans_linked_legacy_alias')
        vals = self.Engine._map_transaction_to_statement_line(tx, account)
        vals.update({
            'akahu_source_account_id': False,
            'akahu_account_id': 'acc_previous_legacy_alias',
            'unique_import_id': 'akahu-trans_linked_legacy_alias',
        })
        line = self.Line.create(vals)
        self.Identity.create({
            'journal_id': account.journal_id.id,
            'company_id': self.env.company.id,
            'source_account_id': account.id,
            'akahu_account_id': account.akahu_account_id,
            'akahu_transaction_id': tx['_id'],
            'statement_line_id': line.id,
        })
        before = line.read(['id', 'move_id', 'amount', 'akahu_source_account_id', 'akahu_account_id'])
        self.assertEqual(self._sync(account, [tx])['imported'], 0)
        self.assertEqual(line.read(list(before[0])), before)

    def test_remote_alias_shared_by_other_registry_link_requires_review(self):
        first = self._account('linked_alias_a')
        second = self._account('linked_alias_b')
        old_alias = 'acc_shared_old_alias'
        for account, tx_id in ((first, 'trans_linked_alias_a'), (second, 'trans_linked_alias_b')):
            vals = self.Engine._map_transaction_to_statement_line(self._tx(tx_id), account)
            vals.update({
                'akahu_source_account_id': False,
                'akahu_account_id': old_alias,
                'unique_import_id': 'akahu-%s' % tx_id,
            })
            line = self.Line.create(vals)
            self.Identity.create({
                'journal_id': account.journal_id.id,
                'company_id': self.env.company.id,
                'source_account_id': account.id,
                'akahu_account_id': account.akahu_account_id,
                'akahu_transaction_id': tx_id,
                'statement_line_id': line.id,
            })
        with self.assertRaisesRegex(UserError, 'conflicting remote account evidence'):
            self._sync(first, [self._tx('trans_linked_alias_a')])

    def test_explicit_lineage_finds_legacy_id_without_registry(self):
        account = self._account()
        old_tx = self._tx('tx_old_lineage')
        line = self.Line.create(self.Engine._map_transaction_to_statement_line(old_tx, account))
        tx = dict(old_tx, _id='tx_new_lineage', _migrated='tx_old_lineage')
        result = self._sync(account, [tx])
        self.assertEqual(result['imported'], 0)
        self.assertEqual(result['skipped_lineage'], 1)
        self.assertEqual(self._lines(account), line)
        self.assertEqual(line.akahu_transaction_id, 'tx_old_lineage')

    def test_missing_ids_reject_page_without_creating_or_checkpointing(self):
        account = self._account()
        state = self.Engine._get_or_create_sync_state(account)
        for invalid_id in (None, '', '   ', 123):
            with self.subTest(invalid_id=invalid_id):
                with self.assertLogs('odoo.addons.nz_bank_reconciliation.models.akahu_sync_engine', level='WARNING'):
                    with self.assertRaisesRegex(UserError, 'valid _id'):
                        self._sync(account, [self._tx('tx_valid'), self._tx(invalid_id)])
                self.assertFalse(self._lines(account))
                self.assertFalse(state.committed_cursor)

    def test_sql_constraint_blocks_duplicate_global_transaction_id(self):
        account = self._account()
        identity_vals = {
            'journal_id': account.journal_id.id,
            'company_id': self.env.company.id,
            'source_account_id': account.id,
            'akahu_transaction_id': 'tx_scoped_unique',
        }
        self.Identity.create(identity_vals)
        other_account = self._account('globalunique')
        with self.assertRaises(IntegrityError):
            with self.env.cr.savepoint():
                self.Identity.create(dict(identity_vals,
                    journal_id=other_account.journal_id.id,
                    source_account_id=other_account.id,
                ))
        self.assertEqual(self.Identity.search_count([
            ('akahu_transaction_id', '=', 'tx_scoped_unique'),
        ]), 1)

    def test_statement_line_constraint_blocks_same_source_id_across_destinations(self):
        account = self._account('sourceguard')
        other_destination = self.env['account.journal'].sudo().create({
            'name': 'Alternate routed destination',
            'code': 'ARD1',
            'type': 'bank',
            'company_id': self.env.company.id,
        })
        vals = self.Engine._map_transaction_to_statement_line(self._tx('tx_cross_dest'), account)
        self.Line.create(vals)
        other_vals = dict(vals, journal_id=other_destination.id)
        with self.assertRaises(IntegrityError):
            with self.env.cr.savepoint():
                self.Line.create(other_vals)
        self.assertEqual(self.Line.search_count([
            ('akahu_source_account_id', '=', account.id),
            ('akahu_transaction_id', '=', 'tx_cross_dest'),
        ]), 1)

    def test_distinct_global_ids_from_two_source_accounts_both_import(self):
        first = self._account('first')
        second = self._account('next')
        self.assertEqual(self._sync(first, [self._tx('trans_global_first')])['imported'], 1)
        self.assertEqual(self._sync(second, [self._tx('trans_global_second')])['imported'], 1)

    def test_two_source_accounts_route_distinct_ids_to_same_card_journal(self):
        card_journal = self.env['account.journal'].sudo().create({
            'name': 'Shared Akahu Card Journal',
            'code': 'CC',
            'type': 'bank',
            'company_id': self.env.company.id,
        })
        source_one = self._account('cardone')
        source_two = self._account('cardtwo')
        tx_one = self._tx('trans_same_under_two_accounts', _account=source_one.akahu_account_id, type='CARD')
        tx_two = self._tx('trans_other_source_account', _account=source_two.akahu_account_id, type='CARD')

        one = self._sync(source_one, [tx_one])
        two = self._sync(source_two, [tx_two])
        replay = self._sync(source_one, [tx_one])

        self.assertEqual(one['imported'], 1)
        self.assertEqual(two['imported'], 1)
        self.assertEqual(replay['imported'], 0)
        lines = self.Line.search([
            ('journal_id', '=', card_journal.id),
            ('akahu_transaction_id', 'in', ['trans_same_under_two_accounts', 'trans_other_source_account']),
        ])
        self.assertEqual(len(lines), 2)
        self.assertEqual(set(lines.mapped('akahu_account_id')),
                         {source_one.akahu_account_id, source_two.akahu_account_id})
        self.assertEqual(self.Identity.search_count([
            ('source_account_id', 'in', [source_one.id, source_two.id]),
            ('akahu_transaction_id', 'in', ['trans_same_under_two_accounts', 'trans_other_source_account']),
        ]), 2)

    def test_same_global_id_under_different_source_account_is_stopped(self):
        first = self._account('globalidone')
        second = self._account('globalidtwo')
        tx_id = 'trans_global_reused'
        self.assertEqual(self._sync(first, [self._tx(tx_id, _account=first.akahu_account_id)])['imported'], 1)
        with self.assertRaisesRegex(UserError, 'different source account'):
            self._sync(second, [self._tx(tx_id, _account=second.akahu_account_id)])
        self.assertEqual(self.Line.search_count([('akahu_transaction_id', '=', tx_id)]), 1)

    def test_source_account_lock_is_independent_of_destination_journal(self):
        source_one = self._account('lockone')
        source_two = self._account('locktwo')
        self.assertTrue(self.Engine._try_acquire_source_account_lock(source_one.id))
        try:
            self.Engine._release_source_account_lock(source_one.id)
            with self.registry.cursor() as other_cr:
                other_env = api.Environment(other_cr, self.env.uid, {})
                self.assertFalse(other_env['akahu.sync.engine']._try_acquire_source_account_lock(source_one.id))
                self.assertTrue(other_env['akahu.sync.engine']._try_acquire_source_account_lock(source_two.id))
                other_env['akahu.sync.engine']._release_source_account_lock(source_two.id)
        finally:
            self.Engine._release_source_account_lock(source_one.id)

    def test_destination_journal_lock_serializes_different_source_accounts(self):
        account = self._account('destlock')
        journal_id = account.journal_id.id
        self.assertTrue(self.Engine._try_acquire_destination_journal_lock(journal_id))
        try:
            self.Engine._release_destination_journal_lock(journal_id)
            with self.registry.cursor() as other_cr:
                other_env = api.Environment(other_cr, self.env.uid, {})
                self.assertFalse(other_env['akahu.sync.engine']._try_acquire_destination_journal_lock(journal_id))
        finally:
            self.Engine._release_destination_journal_lock(journal_id)

    def test_conflicting_explicit_id_and_legacy_import_key_raise(self):
        account = self._account('conflict')
        tx = self._tx('trans_conflict')
        explicit_vals = self.Engine._map_transaction_to_statement_line(tx, account)
        explicit_vals['unique_import_id'] = 'akahu-src-%s-trans_conflict' % account.id
        explicit = self.Line.create(explicit_vals)
        legacy_vals = dict(explicit_vals)
        legacy_vals.update({
            'akahu_transaction_id': False,
            'unique_import_id': 'akahu-trans_conflict',
        })
        self.Line.create(legacy_vals)

        with self.assertRaisesRegex(UserError, 'Conflicting Akahu identities'):
            self.env['akahu.identity.resolver']._find_statement_line_by_tx_id(
                account.journal_id.id, 'trans_conflict', source_account=account,
            )
        self.assertTrue(explicit.exists())
        self.assertEqual(self.Line.search_count([('journal_id', '=', account.journal_id.id)]), 2)

    def test_registered_replay_checks_legacy_conflict_before_checkpoint(self):
        account = self._account('registryconflict')
        tx = self._tx('trans_registry_conflict')
        self.assertEqual(self._sync(account, [tx])['imported'], 1)
        state = self.Engine._get_or_create_sync_state(account)
        checkpoint = state.committed_cursor
        vals = self.Engine._map_transaction_to_statement_line(tx, account)
        vals.update({'akahu_transaction_id': False, 'unique_import_id': 'akahu-trans_registry_conflict'})
        self.Line.create(vals)
        with self.assertRaisesRegex(UserError, 'Conflicting Akahu identities'):
            self._sync(account, [tx])
        self.assertEqual(state.committed_cursor, checkpoint)
        self.assertEqual(self.Line.search_count([('journal_id', '=', account.journal_id.id)]), 2)

    def test_explicit_id_conflicting_with_import_id_on_same_line_raises(self):
        account = self._account('rowconflict')
        vals = self.Engine._map_transaction_to_statement_line(self._tx('trans_actual'), account)
        vals['unique_import_id'] = 'akahu-src-%s-trans_other' % account.id
        line = self.Line.create(vals)
        with self.assertRaisesRegex(UserError, 'Conflicting Akahu identities'):
            self.env['akahu.identity.resolver']._find_statement_line_by_tx_id(
                account.journal_id.id, 'trans_other', source_account=account,
            )
        self.assertTrue(line.exists())

    def test_migration_preflight_detects_identity_conflict_without_writes(self):
        migration_path = Path(__file__).parents[1] / 'migrations' / '18.0.1.8.4' / 'pre-migrate.py'
        spec = importlib.util.spec_from_file_location('akahu_identity_preflight_test', migration_path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)

        class FakeCursor:
            def __init__(self):
                self.queries = []

            def execute(self, query, params=None):
                self.queries.append(query)

            def fetchone(self):
                if 'legacy.unique_import_id =' in self.queries[-1]:
                    return (11, 22, 'trans_conflict', 3, 4, 7)
                return None

        cursor = FakeCursor()
        with self.assertRaisesRegex(RuntimeError, 'identify different statement lines'):
            migration.migrate(cursor, None)
        self.assertGreater(len(cursor.queries), 1)
        self.assertTrue(all(query.lstrip().upper().startswith(('SELECT', 'WITH')) for query in cursor.queries))

    def test_explicit_id_line_with_wrong_source_import_namespace_raises(self):
        account = self._account('keynamespace')
        vals = self.Engine._map_transaction_to_statement_line(self._tx('trans_key'), account)
        vals['unique_import_id'] = 'akahu-src-999-trans_key'
        self.Line.create(vals)
        with self.assertRaisesRegex(UserError, 'different Akahu import key'):
            self.env['akahu.identity.resolver']._find_statement_line_by_tx_id(
                account.journal_id.id, 'trans_key', source_account=account,
            )

    def test_two_database_sessions_cannot_hold_sync_lock_for_same_source_account(self):
        account = self._account()
        self.assertTrue(self.Engine._try_acquire_source_account_lock(account.id))
        try:
            with self.registry.cursor() as other_cr:
                other_env = api.Environment(other_cr, self.env.uid, {})
                other_engine = other_env['akahu.sync.engine']
                self.assertFalse(other_engine._try_acquire_source_account_lock(account.id))
        finally:
            self.Engine._release_source_account_lock(account.id)

    def test_failed_registry_creation_rolls_back_line_and_checkpoint(self):
        account = self._account()
        with mock.patch.object(type(self.Engine), '_register_identity_for_transaction', side_effect=RuntimeError('registry failed')):
            result = self._sync(account, [self._tx()])
        self.assertEqual(result['imported'], 0)
        self.assertEqual(result['failed'], 1)
        self.assertFalse(self._lines(account))
        self.assertFalse(self.Engine._get_or_create_sync_state(account).committed_cursor)

    def test_orphan_registry_does_not_suppress_reimport(self):
        account = self._account()
        identity = self.Identity.create({
            'journal_id': account.journal_id.id,
            'company_id': self.env.company.id,
            'source_account_id': account.id,
            'akahu_transaction_id': 'tx_identity_one',
        })
        result = self._sync(account, [self._tx()])
        self.assertEqual(result['imported'], 1)
        self.assertEqual(identity.statement_line_id, self._lines(account))