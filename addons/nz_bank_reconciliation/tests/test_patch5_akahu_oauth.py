# -*- coding: utf-8 -*-
from unittest import mock
import zlib
import requests

from odoo import fields
from odoo.tests import tagged
from odoo.tests.common import TransactionCase
from odoo.exceptions import ValidationError, UserError

from odoo.addons.nz_bank_reconciliation.controllers.akahu_oauth import AkahuOAuthController, OAUTH_STATE_SESSION_KEY
from odoo.addons.nz_bank_reconciliation.models.akahu_credential import OAUTH_CALLBACK_PATH


@tagged('post_install', '-at_install')
class TestPatch5AkahuOAuth(TransactionCase):

    class _FakeSession(dict):
        def __init__(self, uid):
            super().__init__()
            self.uid = uid

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Credential = cls.env['akahu.credential'].sudo()
        cls.AccountModel = cls.env['akahu.account'].sudo()
        cls.JournalModel = cls.env['account.journal'].sudo()
        cls.WizardModel = cls.env['akahu.oauth.account.select.wizard'].sudo()
        cls.OptionModel = cls.env['akahu.oauth.account.select.wizard.option'].sudo()

        cls.company = cls.env.company
        cls.credential = cls.Credential.search([('company_id', '=', cls.company.id)], limit=1)
        if not cls.credential:
            cls.credential = cls.Credential.create({
                'company_id': cls.company.id,
                'app_token': 'app_token_patch5_test',
                'user_access_token': 'user_token_patch5_test',
                'app_secret': 'app_secret_patch5_test',
                'oauth_redirect_uri': 'https://example.nz/nz_bank_reconciliation/oauth/api_redirect',
            })
        else:
            cls.credential.write({
                'app_token': 'app_token_patch5_test',
                'user_access_token': 'user_token_patch5_test',
                'app_secret': 'app_secret_patch5_test',
                'oauth_redirect_uri': 'https://example.nz/nz_bank_reconciliation/oauth/api_redirect',
            })

    def _make_account(self, suffix='base'):
        journal = self.JournalModel.create({
            'name': 'PATCH5 Journal %s' % suffix,
            'code': 'P%04X' % (zlib.crc32(suffix.encode()) % 65536),
            'type': 'bank',
            'company_id': self.company.id,
        })
        return self.AccountModel.create({
            'company_id': self.company.id,
            'credential_id': self.credential.id,
            'journal_id': journal.id,
        })

    def _make_journal(self, suffix='base'):
        return self.JournalModel.create({
            'name': 'PATCH5 Free Journal %s' % suffix,
            'code': ('J5%s' % suffix.upper())[:5],
            'type': 'bank',
            'company_id': self.company.id,
        })

    def _callback_state(self, **overrides):
        values = {
            'state': 'expected-state',
            'credential_id': self.credential.id,
            'company_id': self.company.id,
            'user_id': self.env.uid,
            'redirect_uri': self.credential.oauth_redirect_uri,
            'flow_kind': 'connect',
            'created_at': fields.Datetime.to_string(fields.Datetime.now()),
        }
        values.update(overrides)
        return values

    def _mock_request(self, session_state=None):
        fake_request = mock.MagicMock()
        fake_request.session = self._FakeSession(self.env.uid)
        if session_state is not None:
            fake_request.session[OAUTH_STATE_SESSION_KEY] = session_state
        fake_request.make_response.side_effect = lambda body, headers=None: body
        fake_request.env = self.env
        return fake_request

    def test_oauth_authorization_url_contains_required_params(self):
        url = self.credential._build_oauth_authorization_url('state123')
        self.assertIn('https://oauth.akahu.nz?', url)
        self.assertIn('response_type=code', url)
        self.assertIn('client_id=', url)
        self.assertIn('redirect_uri=', url)
        self.assertIn('scope=ENDURING_CONSENT', url)
        self.assertIn('state=state123', url)

    def test_redirect_uri_must_match_canonical_callback(self):
        self.credential.write({'oauth_redirect_uri': 'https://example.nz/wrong/callback'})
        with self.assertRaisesRegex(ValidationError, OAUTH_CALLBACK_PATH):
            self.credential._get_oauth_redirect_uri()
        self.credential.write({'oauth_redirect_uri': 'https://example.nz/nz_bank_reconciliation/oauth/api_redirect'})

    def test_oauth_state_is_generated_securely(self):
        from odoo.addons.nz_bank_reconciliation.controllers.akahu_oauth import _generate_oauth_state
        state = _generate_oauth_state()
        self.assertIsInstance(state, str)
        self.assertGreaterEqual(len(state), 32)

    def test_token_exchange_uses_server_side_secret_and_timeout(self):
        credential = self.credential
        captured = {}

        class Response:
            status_code = 200
            text = '{"access_token": "user_token_from_oauth"}'

            def json(self):
                return {'access_token': 'user_token_from_oauth'}

        def fake_post(url, data=None, timeout=None):
            captured['url'] = url
            captured['data'] = dict(data or {})
            captured['timeout'] = timeout
            return Response()

        with mock.patch('requests.post', side_effect=fake_post):
            token = credential._exchange_oauth_code('auth_code_123', redirect_uri=credential.oauth_redirect_uri)

        self.assertEqual(token, 'user_token_from_oauth')
        self.assertEqual(captured['url'], 'https://api.akahu.io/v1/token')
        self.assertEqual(captured['data']['grant_type'], 'authorization_code')
        self.assertEqual(captured['data']['code'], 'auth_code_123')
        self.assertEqual(captured['data']['redirect_uri'], credential.oauth_redirect_uri)
        self.assertEqual(captured['timeout'], 30)
        self.assertEqual(captured['data']['client_id'], credential._get_app_token())
        self.assertEqual(captured['data']['client_secret'], credential._get_app_secret())

    def test_oauth_authorization_requires_app_secret(self):
        with mock.patch.object(type(self.credential), '_get_app_secret', return_value=''):
            with self.assertRaisesRegex(ValidationError, 'App Secret is required'):
                self.credential._build_oauth_authorization_url('state123')

    def test_bad_oauth_secret_does_not_expose_response(self):
        account = self._make_account('oauth_bad_secret')
        account.write({'akahu_status': 'ACTIVE'})
        response = self._api_response(401, text='secret OAuth response body')
        with mock.patch('requests.post', return_value=response):
            with self.assertRaises(UserError) as raised:
                self.credential._exchange_oauth_code('bad_code', redirect_uri=self.credential.oauth_redirect_uri)
        self.assertNotIn('secret OAuth response body', str(raised.exception))
        self.assertEqual(self.credential.connection_status, 'auth_failed')
        self.assertEqual(account.akahu_status, 'ACTIVE')

    def test_existing_encrypted_token_storage_is_reused(self):
        other_company = self.env['res.company'].sudo().create({'name': 'PATCH5 Other Company'})
        credential = self.Credential.create({
            'company_id': other_company.id,
            'app_token': 'app_token_patch5_encrypt',
            'user_access_token': 'user_token_patch5_encrypt',
            'app_secret': 'app_secret_patch5_encrypt',
            'oauth_redirect_uri': 'https://example.nz/nz_bank_reconciliation/oauth/api_redirect',
        })
        self.assertTrue(credential.app_token.startswith('gcm1:'))
        self.assertTrue(credential.user_access_token.startswith('gcm1:'))
        self.assertTrue(credential.app_secret.startswith('gcm1:'))

    def test_accounts_fetch_uses_existing_api_headers(self):
        captured = {}

        def fake_api_get(user_token, path, params=None):
            captured['user_token'] = user_token
            captured['path'] = path
            return {'items': [
                {
                    '_id': 'acc_123',
                    'name': 'Everyday',
                    'formatted_account': '12-3456-7890123-00',
                    'connection': {'name': 'ANZ'},
                },
            ]}

        with mock.patch.object(type(self.credential), '_api_get', side_effect=fake_api_get):
            items = self.credential._fetch_oauth_accounts('user_token_oauth_123')

        self.assertEqual(captured['user_token'], 'user_token_oauth_123')
        self.assertEqual(captured['path'], '/accounts')
        self.assertEqual(items[0]['_id'], 'acc_123')

    def test_connect_and_reauthorize_share_same_oauth_start_engine(self):
        connect_action = self.credential.action_connect_akahu_oauth()
        replace_action = self.credential.action_reauthorize_akahu_oauth()
        self.assertIn('/nz_bank_reconciliation/akahu/oauth/start/%s' % self.credential.id, connect_action['url'])
        self.assertIn('/nz_bank_reconciliation/akahu/oauth/start/%s' % self.credential.id, replace_action['url'])
        self.assertIn('flow_kind=connect', connect_action['url'])
        self.assertIn('flow_kind=reauthorize', replace_action['url'])

    def test_wizard_updates_existing_account_for_journal(self):
        account = self._make_account('select')
        wizard = self.WizardModel.create({
            'credential_id': self.credential.id,
            'journal_id': account.journal_id.id,
        })
        option = self.OptionModel.create({
            'wizard_id': wizard.id,
            'akahu_account_id': 'acc_selected_123',
            'display_name': 'ANZ - 12-3456-7890123-00',
            'bank_name': 'ANZ',
            'account_name': 'Everyday',
            'formatted_account': '12-3456-7890123-00',
            'akahu_status': 'ACTIVE',
        })
        wizard.write({'selected_option_id': option.id})

        wizard.action_save()
        self.assertEqual(account.akahu_account_id, 'acc_selected_123')
        self.assertEqual(account.bank_name, 'ANZ')
        self.assertEqual(account.akahu_account_name, 'Everyday')
        self.assertEqual(account.akahu_formatted_account, '12-3456-7890123-00')
        self.assertEqual(account.akahu_status, 'ACTIVE')

    def test_wizard_creates_account_when_journal_has_no_mapping(self):
        journal = self._make_journal('create')
        wizard = self.WizardModel.create({
            'credential_id': self.credential.id,
            'journal_id': journal.id,
        })
        option = self.OptionModel.create({
            'wizard_id': wizard.id,
            'akahu_account_id': 'acc_created_123',
            'display_name': 'BNZ - 11-1111-1111111-00',
            'bank_name': 'BNZ',
            'account_name': 'Cheque',
            'formatted_account': '11-1111-1111111-00',
            'akahu_status': 'ACTIVE',
        })
        wizard.write({'selected_option_id': option.id})

        wizard.action_save()

        created = self.AccountModel.search([
            ('journal_id', '=', journal.id),
            ('company_id', '=', self.company.id),
        ], limit=1)
        self.assertTrue(created)
        self.assertEqual(created.akahu_account_id, 'acc_created_123')

    def test_duplicate_akahu_account_selection_is_rejected(self):
        existing = self._make_account('duplicate')
        existing.write({'akahu_account_id': 'acc_duplicate_123'})
        other_journal = self._make_journal('duplicate_other')
        wizard = self.WizardModel.create({
            'credential_id': self.credential.id,
            'journal_id': other_journal.id,
        })
        option = self.OptionModel.create({
            'wizard_id': wizard.id,
            'akahu_account_id': 'acc_duplicate_123',
            'display_name': 'Duplicate Account',
        })
        wizard.write({'selected_option_id': option.id})

        with self.assertRaisesRegex(ValidationError, 'already linked to another Odoo journal'):
            wizard.action_save()

    def test_authorization_url_includes_login_hint(self):
        self.env.user.email = 'ops@example.nz'
        url = self.credential._build_oauth_authorization_url('state-secret')
        self.assertIn('login_hint=ops%40example.nz', url)

    def test_authorization_url_does_not_expose_secret_values(self):
        url = self.credential._build_oauth_authorization_url('state-secret')
        self.assertNotIn('app_secret_patch5', url)
        self.assertNotIn('user_token_patch5', url)

    def test_old_token_is_revoked_when_akahu_user_identity_changes(self):
        self.credential.write({'user_access_token': 'user_token_old_identity'})
        self.credential._set_known_akahu_user_id('user_old_123')
        captured = {}

        class Response:
            status_code = 204
            text = ''

        with mock.patch.object(type(self.credential), '_fetch_akahu_current_user', return_value={'_id': 'user_new_456'}):
            with mock.patch.object(type(self.credential), '_get_user_access_token', return_value='user_token_old_identity'):
                with mock.patch('requests.delete', return_value=Response()) as delete_mock:
                    with self.assertRaisesRegex(UserError, 'user identity changed'):
                        self.credential._check_akahu_user_identity('user_token_new_identity')

        delete_mock.assert_called_once()
        self.assertEqual(self.credential.connection_status, 'disconnected')

    def test_user_switch_revokes_old_token_using_exchange_payload_identity(self):
        class TokenResponse:
            def __init__(self, token, user_id):
                self.status_code = 200
                self.text = '{"access_token": "%s", "user_id": "%s"}' % (token, user_id)
                self._token = token
                self._user_id = user_id

            def json(self):
                return {
                    'access_token': self._token,
                    'user_id': self._user_id,
                }

        class RevokeResponse:
            status_code = 204
            text = ''

        with mock.patch.object(type(self.credential), '_fetch_akahu_current_user', side_effect=UserError('down')):
            with mock.patch('requests.post', side_effect=[
                TokenResponse('user_token_first', 'user_first_123'),
                TokenResponse('user_token_second', 'user_second_456'),
            ]):
                with mock.patch('requests.delete', return_value=RevokeResponse()) as revoke_mock:
                    first_token = self.credential._exchange_oauth_code('code_one', redirect_uri=self.credential.oauth_redirect_uri)
                    self.credential.write({'user_access_token': first_token})

                    with self.assertRaisesRegex(UserError, 'user identity changed'):
                        self.credential._exchange_oauth_code('code_two', redirect_uri=self.credential.oauth_redirect_uri)

        revoke_mock.assert_called_once()

    def test_cron_sync_refreshes_live_status_and_blocks_inactive_accounts(self):
        account = self._make_account('cron_inactive_live')
        account.write({
            'akahu_account_id': 'acc_live_inactive_1',
            'akahu_status': 'ACTIVE',
        })

        sync_engine = self.env['akahu.sync.engine'].sudo()
        calls = []

        def fake_api_get(user_token, path, params=None):
            calls.append(path)
            if path == '/accounts':
                return {
                    'success': True,
                    'items': [{
                        '_id': 'acc_live_inactive_1',
                        'name': 'Everyday',
                        'formatted_account': '12-0000-0000015-00',
                        'connection': {'name': 'ANZ'},
                        'status': 'INACTIVE',
                    }],
                }
            if path == '/accounts/acc_live_inactive_1/transactions':
                self.fail('Transactions endpoint should not be called for INACTIVE account.')
            return {'success': True, 'items': []}

        with mock.patch.object(type(account), '_get_user_token', return_value='user_token_x'):
            with mock.patch.object(type(self.credential), '_api_get', side_effect=fake_api_get):
                sync_engine.cron_sync_all()

        self.assertIn('/accounts', calls)
        account = self.AccountModel.browse(account.id)
        self.assertEqual(account.akahu_status, 'INACTIVE')
        last_log = self.env['akahu.sync.log'].sudo().search([
            ('akahu_account_id', '=', account.id),
        ], order='id desc', limit=1)
        self.assertTrue(last_log)
        self.assertEqual(last_log.status, 'error')

    def test_failed_me_lookup_does_not_overwrite_valid_identity(self):
        self.credential._set_known_akahu_user_id('user_stable_001')
        with mock.patch.object(type(self.credential), '_fetch_akahu_current_user', side_effect=UserError('down')):
            self.credential._check_akahu_user_identity('user_token_stable')
        self.assertEqual(self.credential._get_known_akahu_user_id(), 'user_stable_001')

    def test_oauth_callback_handles_revoked_access(self):
        self.credential.write({'user_access_token': 'user_token_pre_revoke'})
        account = self._make_account('revoke')
        account.write({'user_token': 'account_token_pre_revoke'})
        controller = AkahuOAuthController()
        fake_request = self._mock_request(self._callback_state())

        with mock.patch('odoo.addons.nz_bank_reconciliation.controllers.akahu_oauth.request', fake_request):
            response = controller.akahu_oauth_callback(state='expected-state', event='REVOKE')

        self.assertIn('Akahu event received', response)
        self.assertTrue(self.credential._get_user_access_token())
        self.assertTrue(account.user_token)

    def test_401_response_preserves_user_access_token(self):
        self.credential.write({'user_access_token': 'user_token_stale'})

        class Response:
            status_code = 401
            text = '{"error": "revoked"}'
            headers = {}

        with mock.patch('requests.get', return_value=Response()):
            with self.assertRaisesRegex(UserError, 'Akahu authentication failed'):
                self.credential._api_get('user_token_stale', '/accounts')

        self.assertEqual(self.credential._get_user_access_token(), 'user_token_stale')
        self.assertEqual(self.credential.connection_status, 'auth_failed')

    def _api_response(self, status_code, payload=None, text=''):
        class Response:
            headers = {'Retry-After': '0'}

            def __init__(self):
                self.status_code = status_code
                self.text = text or ('{"success": true}' if payload is not None else '')

            def json(self):
                if payload is None:
                    raise ValueError('no JSON')
                return payload
        return Response()

    def _valid_accounts_payload(self, account_id, status='ACTIVE'):
        return {'success': True, 'items': [{
            '_id': account_id,
            'name': 'Everyday',
            'formatted_account': '12-0000-0000001-00',
            'connection': {'name': 'ANZ'},
            'status': status,
        }]}

    def test_display_status_follows_connection_without_overwriting_bank_status(self):
        account = self._make_account('display_status')
        account.write({'akahu_status': 'ACTIVE', 'api_connection_status': 'connected'})
        self.assertEqual(account.display_akahu_status, 'ACTIVE')

        for connection_status in ('untested', 'auth_failed', 'disconnected', 'unknown', 'error'):
            with self.subTest(connection_status=connection_status):
                account.write({'api_connection_status': connection_status})
                self.assertEqual(account.display_akahu_status, 'INACTIVE')
                self.assertEqual(account.akahu_status, 'ACTIVE')

        account.write({'api_connection_status': 'connected'})
        self.assertEqual(account.display_akahu_status, 'ACTIVE')
        for bank_status in ('INACTIVE', 'DISCONNECTED', 'UNKNOWN'):
            with self.subTest(bank_status=bank_status):
                account.write({'akahu_status': bank_status})
                self.assertEqual(account.display_akahu_status, bank_status)
                account.write({'api_connection_status': 'unknown'})
                self.assertEqual(account.display_akahu_status, 'INACTIVE')
                account.write({'api_connection_status': 'connected'})
                self.assertEqual(account.display_akahu_status, bank_status)

    def test_invalid_app_id_marks_auth_failed_not_bank_inactive(self):
        account = self._make_account('bad_app')
        account.write({'akahu_account_id': 'acc_bad_app', 'akahu_status': 'ACTIVE'})
        self.credential.write({'app_token': 'bad_app_id', 'connection_status': 'ok'})
        result = account.action_refresh_account_info()
        self.assertEqual(result['params']['type'], 'danger')
        self.assertEqual(self.credential.connection_status, 'auth_failed')
        self.assertEqual(account.api_connection_status, 'auth_failed')
        self.assertEqual(account.akahu_status, 'ACTIVE')

    def test_refresh_401_persists_auth_failure_and_preserves_bank_status(self):
        account = self._make_account('refresh_401')
        account.write({'akahu_account_id': 'acc_refresh_401', 'akahu_status': 'ACTIVE'})
        response = self._api_response(401, text='{"message":"Unauthorized"}')
        with mock.patch('requests.get', return_value=response):
            result = account.action_refresh_account_info()
        self.assertEqual(result['params']['type'], 'danger')
        self.assertTrue(result['params']['sticky'])
        self.assertEqual(self.credential.connection_status, 'auth_failed')
        self.assertTrue(self.credential._get_user_access_token())
        self.assertEqual(account.api_connection_status, 'auth_failed')
        self.assertEqual(account.akahu_status, 'ACTIVE')
        self.assertEqual(account.display_akahu_status, 'INACTIVE')
        self.assertEqual(account.status_error_code, 401)

    def test_refresh_403_marks_auth_failed_not_bank_inactive(self):
        account = self._make_account('refresh_403')
        account.write({'akahu_account_id': 'acc_refresh_403', 'akahu_status': 'ACTIVE'})
        with mock.patch('requests.get', return_value=self._api_response(403, text='secret response body')):
            result = account.action_refresh_account_info()
        self.assertEqual(result['params']['type'], 'danger')
        self.assertEqual(self.credential.connection_status, 'auth_failed')
        self.assertEqual(account.api_connection_status, 'auth_failed')
        self.assertEqual(account.akahu_status, 'ACTIVE')
        self.assertNotIn('secret response body', self.credential.error_message or '')

    def test_refresh_429_marks_unverified_not_inactive_and_retries(self):
        account = self._make_account('refresh_429')
        account.write({'akahu_account_id': 'acc_refresh_429', 'akahu_status': 'ACTIVE'})
        with mock.patch('requests.get', return_value=self._api_response(429)) as get_mock:
            with mock.patch('time.sleep'):
                result = account.action_refresh_account_info()
        self.assertEqual(get_mock.call_count, 4)
        self.assertEqual(result['params']['type'], 'danger')
        self.assertEqual(account.api_connection_status, 'unknown')
        self.assertEqual(account.akahu_status, 'ACTIVE')
        self.assertEqual(account.display_akahu_status, 'INACTIVE')
        self.assertEqual(account.status_error_code, 429)

    def test_refresh_500_marks_unknown_not_inactive(self):
        account = self._make_account('refresh_500')
        account.write({'akahu_account_id': 'acc_refresh_500', 'akahu_status': 'ACTIVE'})
        with mock.patch('requests.get', return_value=self._api_response(500, text='sensitive server body')):
            result = account.action_refresh_account_info()
        self.assertEqual(result['params']['type'], 'danger')
        self.assertEqual(account.api_connection_status, 'unknown')
        self.assertEqual(account.akahu_status, 'ACTIVE')
        self.assertNotIn('sensitive server body', account.status_error_message or '')

    def test_refresh_network_timeout_marks_unknown_not_inactive(self):
        account = self._make_account('refresh_timeout')
        account.write({'akahu_account_id': 'acc_refresh_timeout', 'akahu_status': 'ACTIVE'})
        with mock.patch('requests.get', side_effect=requests.exceptions.Timeout('network timeout')):
            result = account.action_refresh_account_info()
        self.assertEqual(result['params']['type'], 'danger')
        self.assertEqual(account.api_connection_status, 'unknown')
        self.assertEqual(account.akahu_status, 'ACTIVE')

    def test_successful_refresh_after_auth_failure_restores_connected_and_live_status(self):
        account = self._make_account('refresh_recover')
        account.write({'akahu_account_id': 'acc_refresh_recover', 'akahu_status': 'ACTIVE'})
        self.credential._invalidate_user_access('Previously revoked')
        self.credential.write({'user_access_token': 'user_token_recovered'})
        payload = self._valid_accounts_payload('acc_refresh_recover', 'INACTIVE')
        with mock.patch('requests.get', return_value=self._api_response(200, payload=payload)):
            result = account.action_refresh_account_info()
        self.assertEqual(result['params']['type'], 'warning')
        self.assertEqual(self.credential.connection_status, 'ok')
        self.assertEqual(account.api_connection_status, 'connected')
        self.assertEqual(account.akahu_status, 'INACTIVE')
        self.assertFalse(account.status_error_message)

    def test_auth_failure_does_not_mark_every_shared_account_inactive(self):
        first = self._make_account('shared_api_a')
        second = self._make_account('shared_api_b')
        first.write({'akahu_account_id': 'acc_shared_a', 'akahu_status': 'ACTIVE'})
        second.write({'akahu_account_id': 'acc_shared_b', 'akahu_status': 'INACTIVE'})
        with mock.patch('requests.get', return_value=self._api_response(401)):
            first.action_refresh_account_info()
        self.assertEqual(first.akahu_status, 'ACTIVE')
        self.assertEqual(second.akahu_status, 'INACTIVE')
        self.assertEqual(first.api_connection_status, 'auth_failed')
        self.assertEqual(second.api_connection_status, 'auth_failed')

    def test_override_failure_does_not_change_shared_credential_or_other_account(self):
        override = self._make_account('override_failure')
        other = self._make_account('other_token')
        override.write({'user_token': 'user_token_override', 'akahu_account_id': 'acc_override', 'akahu_status': 'ACTIVE'})
        other.write({'akahu_account_id': 'acc_other', 'akahu_status': 'ACTIVE', 'api_connection_status': 'connected'})
        self.credential.write({'connection_status': 'ok'})
        with mock.patch('requests.get', return_value=self._api_response(401, text='private response body')):
            result = override.action_refresh_account_info()
        self.env.flush_all()
        self.env.invalidate_all()
        self.assertEqual(result['params']['type'], 'danger')
        self.assertNotIn('private response body', result['params']['message'])
        self.assertEqual(override.api_connection_status, 'auth_failed')
        self.assertTrue(override.user_token)
        self.assertEqual(other.api_connection_status, 'connected')
        self.assertEqual(self.credential.connection_status, 'ok')

    def test_shared_auth_recovery_does_not_change_bank_status(self):
        first = self._make_account('recover_first')
        second = self._make_account('recover_second')
        first.write({'akahu_account_id': 'acc_recover_first', 'akahu_status': 'ACTIVE'})
        second.write({'akahu_account_id': 'acc_recover_second', 'akahu_status': 'INACTIVE'})
        with mock.patch('requests.get', return_value=self._api_response(401)):
            first.action_refresh_account_info()
        payload = self._valid_accounts_payload('acc_recover_first')
        with mock.patch('requests.get', return_value=self._api_response(200, payload=payload)):
            first.action_refresh_account_info()
        self.assertEqual(first.api_connection_status, 'connected')
        self.assertEqual(second.api_connection_status, 'connected')
        self.assertEqual(second.akahu_status, 'INACTIVE')

    def test_missing_account_preserves_bank_status_and_cursor(self):
        account = self._make_account('missing_account')
        account.write({'akahu_account_id': 'acc_missing', 'akahu_status': 'ACTIVE', 'sync_cursor': 'cursor_unchanged'})
        with mock.patch('requests.get', return_value=self._api_response(200, payload={'success': True, 'items': []})):
            result = account.action_refresh_account_info()
        self.assertEqual(result['params']['type'], 'warning')
        self.assertEqual(account.api_connection_status, 'unknown')
        self.assertEqual(account.akahu_status, 'ACTIVE')
        self.assertEqual(account.display_akahu_status, 'INACTIVE')
        self.assertEqual(account.sync_cursor, 'cursor_unchanged')

        payload = self._valid_accounts_payload('acc_missing', 'ACTIVE')
        with mock.patch('requests.get', return_value=self._api_response(200, payload=payload)):
            account.action_refresh_account_info()
        self.assertEqual(account.api_connection_status, 'connected')
        self.assertEqual(account.display_akahu_status, 'ACTIVE')
        self.assertEqual(account.sync_cursor, 'cursor_unchanged')

    def test_incomplete_sync_never_returns_success(self):
        account = self._make_account('incomplete')
        engine = self.env['akahu.sync.engine']
        for result in ({'failed': 1}, {'skipped_lock': True}, {'skipped_disconnected': True}):
            with mock.patch.object(type(engine), 'sync_account', return_value=result):
                action = account.action_sync_transactions()
            self.assertEqual(action['params']['type'], 'warning')

    def test_candidate_oauth_token_failure_preserves_existing_connection(self):
        account = self._make_account('oauth_candidate')
        account.write({'api_connection_status': 'connected', 'akahu_status': 'ACTIVE'})
        self.credential.write({'connection_status': 'ok'})
        with mock.patch('requests.get', return_value=self._api_response(401)):
            with self.assertRaises(UserError):
                self.credential._fetch_oauth_accounts('user_token_bad_candidate')
        self.assertEqual(self.credential.connection_status, 'ok')
        self.assertEqual(account.api_connection_status, 'connected')
        self.assertEqual(account.akahu_status, 'ACTIVE')

    def test_manual_sync_auth_failure_returns_error_and_logs_no_success(self):
        account = self._make_account('sync_401')
        account.write({'akahu_account_id': 'acc_sync_401', 'akahu_status': 'ACTIVE'})
        with mock.patch('requests.get', return_value=self._api_response(401)):
            result = account.action_sync_transactions()
        self.assertEqual(result['params']['type'], 'danger')
        self.assertEqual(account.akahu_status, 'ACTIVE')
        self.assertEqual(account.api_connection_status, 'auth_failed')
        sync_run = self.env['akahu.sync.run'].sudo().search([
            ('journal_id', '=', account.journal_id.id),
        ], order='id desc', limit=1)
        self.assertEqual(sync_run.status, 'error')
        sync_logs = self.env['akahu.sync.log'].sudo().search([
            ('akahu_account_id', '=', account.id),
        ])
        self.assertTrue(sync_logs)
        self.assertTrue(all(log.status == 'error' for log in sync_logs))

    def test_test_connection_uses_stored_token_not_oauth(self):
        with mock.patch.object(type(self.credential), '_api_get', return_value={'items': []}) as api_mock:
            self.credential.action_test_connection()
        api_mock.assert_called_once()

    def test_test_connection_401_survives_record_reload_and_stops_polling(self):
        self.credential.write({
            'user_access_token': 'user_token_revoked',
            'connection_status': 'ok',
        })
        account = self._make_account('persist401')
        account.write({'akahu_status': 'ACTIVE'})

        class Response:
            status_code = 401
            text = '{"error": "revoked"}'
            headers = {}

        with mock.patch('requests.get', return_value=Response()) as get_mock:
            # This must return normally, not raise an RPC error which rolls
            # back all writes made during the request.
            result = self.credential.action_test_connection()
            self.assertEqual(result['params']['type'], 'danger')
            self.assertTrue(result['params']['sticky'])
            self.env.flush_all()
            self.env.invalidate_all()
            self.assertEqual(self.credential.connection_status, 'auth_failed')
            self.assertTrue(self.credential._get_user_access_token())
            self.assertEqual(account.akahu_status, 'ACTIVE')
            self.assertEqual(account.api_connection_status, 'auth_failed')
            self.env['akahu.sync.engine'].sudo().cron_sync_all()
            get_mock.assert_called_once()

    def test_cron_stops_selected_accounts_after_credential_invalidation(self):
        self.credential.write({'connection_status': 'ok'})
        for suffix in ('revoked_a', 'revoked_b'):
            account = self._make_account(suffix)
            account.write({'akahu_status': 'ACTIVE'})
        engine = self.env['akahu.sync.engine'].sudo()
        calls = []

        def fake_sync(account, trigger_source='manual'):
            if account.credential_id == self.credential:
                calls.append(account.id)
                self.credential._invalidate_user_access('Access revoked. Reconnect Akahu.')
                raise UserError('Akahu authentication failed (401).')
            return {'imported': 0}

        with mock.patch.object(type(engine), 'sync_account', side_effect=fake_sync):
            engine.cron_sync_all()
        self.assertEqual(len(calls), 1)

    def test_identity_lookup_invalidation_cannot_restore_connected_status(self):
        self.credential.write({'connection_status': 'ok'})

        def invalidate_identity(token):
            self.credential._invalidate_user_access('Access revoked. Reconnect Akahu.')

        with mock.patch.object(type(self.credential), '_api_get', return_value={'items': []}):
            with mock.patch.object(type(self.credential), '_check_akahu_user_identity', side_effect=invalidate_identity):
                result = self.credential.action_test_connection()
        self.assertEqual(result['params']['type'], 'danger')
        self.assertEqual(self.credential.connection_status, 'disconnected')
        self.assertFalse(self.credential.has_user_token)

    def test_empty_token_is_blocked_without_polling_but_new_oauth_token_is_allowed(self):
        self.credential._invalidate_user_access('Access revoked. Reconnect Akahu.')

        class Response:
            status_code = 200
            text = '{"success": true, "items": []}'
            headers = {}

            def json(self):
                return {'success': True, 'items': []}

        with mock.patch('requests.get', return_value=Response()) as get_mock:
            with self.assertRaisesRegex(UserError, 'disconnected'):
                self.credential._api_get('', '/accounts')
            get_mock.assert_not_called()
            self.credential._fetch_oauth_accounts('user_token_reconnected')
            get_mock.assert_called_once()

    def test_callback_rejects_invalid_state(self):
        controller = AkahuOAuthController()
        fake_request = self._mock_request(self._callback_state())

        with mock.patch('odoo.addons.nz_bank_reconciliation.controllers.akahu_oauth.request', fake_request):
            response = controller.akahu_oauth_callback(state='wrong-state', code='code123')

        self.assertIn('Invalid OAuth state', response)

    def test_callback_handles_missing_authorization_code(self):
        controller = AkahuOAuthController()
        fake_request = self._mock_request(self._callback_state())

        with mock.patch('odoo.addons.nz_bank_reconciliation.controllers.akahu_oauth.request', fake_request):
            response = controller.akahu_oauth_callback(state='expected-state')

        self.assertIn('Missing authorization code', response)

    def test_callback_handles_denied_authorization(self):
        controller = AkahuOAuthController()
        fake_request = self._mock_request(self._callback_state(flow_kind='reauthorize'))

        with mock.patch('odoo.addons.nz_bank_reconciliation.controllers.akahu_oauth.request', fake_request):
            response = controller.akahu_oauth_callback(state='expected-state', error='access_denied')

        self.assertIn('Akahu OAuth cancelled', response)

    def test_callback_response_escapes_html(self):
        controller = AkahuOAuthController()
        fake_request = self._mock_request(self._callback_state())

        with mock.patch('odoo.addons.nz_bank_reconciliation.controllers.akahu_oauth.request', fake_request):
            response = controller.akahu_oauth_callback(
                state='expected-state',
                error='bad',
                error_description='<script>alert(1)</script>',
            )

        self.assertNotIn('<script>', response)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', response)

    def test_callback_rejects_expired_state(self):
        controller = AkahuOAuthController()
        fake_request = self._mock_request(self._callback_state(created_at='2000-01-01 00:00:00'))

        with mock.patch('odoo.addons.nz_bank_reconciliation.controllers.akahu_oauth.request', fake_request):
            response = controller.akahu_oauth_callback(state='expected-state', code='code123')

        self.assertIn('OAuth session expired', response)

    def test_callback_rejects_wrong_company_state(self):
        other_company = self.env['res.company'].sudo().create({'name': 'PATCH5 Wrong Company'})
        controller = AkahuOAuthController()
        fake_request = self._mock_request(self._callback_state(company_id=other_company.id))

        with mock.patch('odoo.addons.nz_bank_reconciliation.controllers.akahu_oauth.request', fake_request):
            response = controller.akahu_oauth_callback(state='expected-state', code='code123')

        self.assertIn('do not have access to the company', response)

    def test_replayed_callback_is_rejected_after_successful_completion(self):
        controller = AkahuOAuthController()
        fake_request = self._mock_request(self._callback_state())
        with mock.patch('odoo.addons.nz_bank_reconciliation.controllers.akahu_oauth.request', fake_request):
            with mock.patch.object(type(self.credential), '_exchange_oauth_code', return_value='user_token_x'):
                with mock.patch.object(type(self.credential), '_fetch_oauth_accounts', return_value=[{
                    '_id': 'acc_replay_1',
                    'name': 'Everyday',
                    'formatted_account': '12-3456-7890123-00',
                    'connection': {'name': 'ANZ'},
                    'status': 'ACTIVE',
                }]):
                    controller.akahu_oauth_callback(state='expected-state', code='code123')
                    response = controller.akahu_oauth_callback(state='expected-state', code='code123')

        self.assertIn('No pending OAuth session', response)

    def test_failed_reauthorization_keeps_existing_token(self):
        self.credential.write({'user_access_token': 'user_token_existing_before_failure'})
        old_blob = self.credential.user_access_token
        controller = AkahuOAuthController()
        fake_request = self._mock_request(self._callback_state(flow_kind='reauthorize'))

        with mock.patch('odoo.addons.nz_bank_reconciliation.controllers.akahu_oauth.request', fake_request):
            with mock.patch.object(type(self.credential), '_exchange_oauth_code', side_effect=ValidationError('exchange failed')):
                response = controller.akahu_oauth_callback(state='expected-state', code='code123')

        self.assertIn('Akahu OAuth completed but the token exchange or account retrieval failed', response)
        self.assertEqual(self.credential.user_access_token, old_blob)

    def test_callback_handles_zero_accounts(self):
        self.credential.write({'user_access_token': 'user_token_existing_before_zero_accounts'})
        old_blob = self.credential.user_access_token
        controller = AkahuOAuthController()
        fake_request = self._mock_request(self._callback_state())
        before_count = self.WizardModel.search_count([])

        with mock.patch('odoo.addons.nz_bank_reconciliation.controllers.akahu_oauth.request', fake_request):
            with mock.patch.object(type(self.credential), '_exchange_oauth_code', return_value='user_token_x'):
                with mock.patch.object(type(self.credential), '_fetch_oauth_accounts', return_value=[]):
                    with mock.patch.object(type(self.credential), '_revoke_user_token', return_value=True) as revoke_mock:
                        response = controller.akahu_oauth_callback(state='expected-state', code='code123')

        self.assertIn('did not return any connected accounts', response)
        self.assertEqual(self.WizardModel.search_count([]), before_count)
        self.assertEqual(self.credential.user_access_token, old_blob)
        revoke_mock.assert_not_called()

    def test_callback_revokes_previous_token_after_successful_rotation(self):
        self.credential.write({'user_access_token': 'user_token_old_callback'})
        controller = AkahuOAuthController()
        fake_request = self._mock_request(self._callback_state(flow_kind='reauthorize'))

        with mock.patch('odoo.addons.nz_bank_reconciliation.controllers.akahu_oauth.request', fake_request):
            with mock.patch.object(type(self.credential), '_exchange_oauth_code', return_value='user_token_new_callback'):
                with mock.patch.object(type(self.credential), '_fetch_oauth_accounts', return_value=[{
                    '_id': 'acc_rotate_1',
                    'name': 'Everyday',
                    'formatted_account': '12-0000-0000017-00',
                    'connection': {'name': 'ANZ'},
                    'status': 'ACTIVE',
                }]):
                    with mock.patch.object(type(self.credential), '_revoke_user_token', return_value=True) as revoke_mock:
                        controller.akahu_oauth_callback(state='expected-state', code='code123')

        self.assertEqual(self.credential._get_user_access_token(), 'user_token_new_callback')
        revoke_mock.assert_called_once_with('user_token_old_callback')

    def test_callback_one_account_reuses_existing_mapping(self):
        account = self._make_account('reuse_one')
        account.write({'akahu_account_id': 'acc_reuse_1'})
        controller = AkahuOAuthController()
        fake_request = self._mock_request(self._callback_state())
        before_count = self.WizardModel.search_count([])

        with mock.patch('odoo.addons.nz_bank_reconciliation.controllers.akahu_oauth.request', fake_request):
            with mock.patch.object(type(self.credential), '_exchange_oauth_code', return_value='user_token_x'):
                with mock.patch.object(type(self.credential), '_fetch_oauth_accounts', return_value=[{
                    '_id': 'acc_reuse_1',
                    'name': 'Business',
                    'formatted_account': '12-0000-0000001-00',
                    'connection': {'name': 'ASB'},
                    'status': 'ACTIVE',
                }]):
                    response = controller.akahu_oauth_callback(state='expected-state', code='code123')

        self.assertEqual(self.WizardModel.search_count([]), before_count)

    def test_callback_one_account_creates_mapping_wizard_with_selection(self):
        controller = AkahuOAuthController()
        fake_request = self._mock_request(self._callback_state())

        with mock.patch('odoo.addons.nz_bank_reconciliation.controllers.akahu_oauth.request', fake_request):
            with mock.patch.object(type(self.credential), '_exchange_oauth_code', return_value='user_token_x'):
                with mock.patch.object(type(self.credential), '_fetch_oauth_accounts', return_value=[{
                    '_id': 'acc_one_1',
                    'name': 'Business',
                    'formatted_account': '12-0000-0000002-00',
                    'connection': {'name': 'ASB'},
                    'status': 'ACTIVE',
                }]):
                    response = controller.akahu_oauth_callback(state='expected-state', code='code123')

        wizard = self.WizardModel.search([('credential_id', '=', self.credential.id)], order='id desc', limit=1)
        self.assertTrue(wizard)
        self.assertEqual(len(wizard.option_ids), 1)
        self.assertTrue(wizard.selected_option_id)
        self.assertEqual(wizard.selected_option_id.akahu_account_id, 'acc_one_1')

    def test_callback_multiple_accounts_creates_wizard_without_auto_selection(self):
        controller = AkahuOAuthController()
        fake_request = self._mock_request(self._callback_state())

        with mock.patch('odoo.addons.nz_bank_reconciliation.controllers.akahu_oauth.request', fake_request):
            with mock.patch.object(type(self.credential), '_exchange_oauth_code', return_value='user_token_x'):
                with mock.patch.object(type(self.credential), '_fetch_oauth_accounts', return_value=[
                    {
                        '_id': 'acc_multi_1',
                        'name': 'ASB Business',
                        'formatted_account': '12-0000-0000003-00',
                        'connection': {'name': 'ASB'},
                        'status': 'ACTIVE',
                    },
                    {
                        '_id': 'acc_multi_2',
                        'name': 'BNZ Working',
                        'formatted_account': '02-0000-0000004-00',
                        'connection': {'name': 'BNZ'},
                        'status': 'ACTIVE',
                    },
                ]):
                    response = controller.akahu_oauth_callback(state='expected-state', code='code123')

        self.assertEqual(response.get('type'), 'ir.actions.act_window')
        self.assertEqual(response.get('res_model'), 'akahu.oauth.account.select.wizard')
        wizard = self.WizardModel.search([('credential_id', '=', self.credential.id)], order='id desc', limit=1)
        self.assertTrue(wizard)
        self.assertEqual(len(wizard.option_ids), 2)
        self.assertFalse(wizard.selected_option_id)

    def test_multiple_selected_accounts_can_be_saved_in_one_session(self):
        journal_one = self._make_journal('multi_one')
        journal_two = self._make_journal('multi_two')
        wizard = self.WizardModel.create({'credential_id': self.credential.id})
        wizard.write({'option_ids': [
            (0, 0, {
                'selected': True,
                'company_id': self.company.id,
                'journal_id': journal_one.id,
                'akahu_account_id': 'acc_multi_one',
                'display_name': 'ANZ - Multi One',
                'bank_name': 'ANZ',
                'account_name': 'Multi One',
                'formatted_account': '12-0000-0000007-00',
                'akahu_status': 'ACTIVE',
            }),
            (0, 0, {
                'selected': True,
                'company_id': self.company.id,
                'journal_id': journal_two.id,
                'akahu_account_id': 'acc_multi_two',
                'display_name': 'BNZ - Multi Two',
                'bank_name': 'BNZ',
                'account_name': 'Multi Two',
                'formatted_account': '02-0000-0000008-00',
                'akahu_status': 'ACTIVE',
            }),
        ]})

        wizard.action_save()

        self.assertEqual(self.AccountModel.search_count([
            ('credential_id', '=', self.credential.id),
            ('akahu_account_id', 'in', ['acc_multi_one', 'acc_multi_two'])
        ]), 2)

    def test_only_selected_accounts_are_saved_and_unselected_accounts_remain_available(self):
        journal_one = self._make_journal('selected_one')
        journal_two = self._make_journal('selected_two')
        wizard = self.WizardModel.create({'credential_id': self.credential.id})
        wizard.write({'option_ids': [
            (0, 0, {
                'selected': True,
                'company_id': self.company.id,
                'journal_id': journal_one.id,
                'akahu_account_id': 'acc_selected_only',
                'display_name': 'ASB - Selected',
                'bank_name': 'ASB',
                'account_name': 'Selected',
                'formatted_account': '12-0000-0000009-00',
                'akahu_status': 'ACTIVE',
            }),
            (0, 0, {
                'selected': False,
                'company_id': self.company.id,
                'journal_id': journal_two.id,
                'akahu_account_id': 'acc_not_selected',
                'display_name': 'BNZ - Not Selected',
                'bank_name': 'BNZ',
                'account_name': 'Not Selected',
                'formatted_account': '02-0000-0000009-00',
                'akahu_status': 'ACTIVE',
            }),
        ]})

        wizard.action_save()

        self.assertEqual(self.AccountModel.search_count([('credential_id', '=', self.credential.id), ('akahu_account_id', '=', 'acc_selected_only')]), 1)
        self.assertEqual(self.AccountModel.search_count([('credential_id', '=', self.credential.id), ('akahu_account_id', '=', 'acc_not_selected')]), 0)
        self.assertEqual(len(wizard.option_ids), 2)
        self.assertFalse(wizard.option_ids.filtered(lambda r: r.akahu_account_id == 'acc_not_selected').selected)

    def test_multi_account_mapping_rejects_duplicate_akahu_accounts(self):
        journal_one = self._make_journal('duplicate_a')
        journal_two = self._make_journal('duplicate_b')
        wizard = self.WizardModel.create({'credential_id': self.credential.id})
        wizard.write({'option_ids': [
            (0, 0, {
                'selected': True,
                'company_id': self.company.id,
                'journal_id': journal_one.id,
                'akahu_account_id': 'acc_duplicate_same',
                'display_name': 'Duplicate A',
                'bank_name': 'ANZ',
                'account_name': 'Same',
                'formatted_account': '12-0000-0000010-00',
                'akahu_status': 'ACTIVE',
            }),
            (0, 0, {
                'selected': True,
                'company_id': self.company.id,
                'journal_id': journal_two.id,
                'akahu_account_id': 'acc_duplicate_same',
                'display_name': 'Duplicate B',
                'bank_name': 'BNZ',
                'account_name': 'Same',
                'formatted_account': '02-0000-0000010-00',
                'akahu_status': 'ACTIVE',
            }),
        ]})

        with self.assertRaisesRegex(ValidationError, 'selected more than once'):
            wizard.action_save()

    def test_multi_account_mapping_rejects_invalid_company_and_journal_combination(self):
        other_company = self.env['res.company'].sudo().create({'name': 'PATCH5 Multi Company'})
        wrong_journal = self.JournalModel.create({
            'name': 'PATCH5 Wrong Company Journal',
            'code': 'PCWJ',
            'type': 'bank',
            'company_id': other_company.id,
        })
        wizard = self.WizardModel.create({'credential_id': self.credential.id})
        wizard.write({'option_ids': [
            (0, 0, {
                'selected': True,
                'company_id': self.company.id,
                'journal_id': wrong_journal.id,
                'akahu_account_id': 'acc_wrong_company',
                'display_name': 'Wrong Company',
                'bank_name': 'Kiwibank',
                'account_name': 'Wrong',
                'formatted_account': '12-0000-0000011-00',
                'akahu_status': 'ACTIVE',
            }),
        ]})

        with self.assertRaisesRegex(ValidationError, 'must belong to the selected Odoo company'):
            wizard.action_save()

    def test_multi_account_mapping_preserves_existing_mappings_when_one_selected_row_fails(self):
        existing_journal = self._make_journal('existing_keep')
        existing_account = self.AccountModel.create({
            'company_id': self.company.id,
            'credential_id': self.credential.id,
            'journal_id': existing_journal.id,
            'akahu_account_id': 'acc_keep_existing',
            'bank_name': 'ASB',
            'akahu_account_name': 'Existing',
            'akahu_formatted_account': '12-0000-0000012-00',
            'akahu_status': 'ACTIVE',
        })
        valid_journal = self._make_journal('valid_keep')
        wizard = self.WizardModel.create({'credential_id': self.credential.id})
        wizard.write({'option_ids': [
            (0, 0, {
                'selected': True,
                'company_id': self.company.id,
                'journal_id': existing_journal.id,
                'akahu_account_id': 'acc_keep_existing_other',
                'display_name': 'Will Fail',
                'bank_name': 'ASB',
                'account_name': 'Other',
                'formatted_account': '12-0000-0000013-00',
                'akahu_status': 'ACTIVE',
            }),
            (0, 0, {
                'selected': True,
                'company_id': self.company.id,
                'journal_id': valid_journal.id,
                'akahu_account_id': 'acc_keep_valid',
                'display_name': 'Will Pass',
                'bank_name': 'ANZ',
                'account_name': 'Valid',
                'formatted_account': '12-0000-0000014-00',
                'akahu_status': 'ACTIVE',
            }),
        ]})

        with self.assertRaisesRegex(ValidationError, 'already linked to a different Akahu account'):
            wizard.action_save()

        existing_account = self.AccountModel.browse(existing_account.id)
        self.assertEqual(existing_account.akahu_account_id, 'acc_keep_existing')
        self.assertEqual(self.AccountModel.search_count([('credential_id', '=', self.credential.id), ('akahu_account_id', '=', 'acc_keep_valid')]), 0)

    def test_sync_404_preserves_bank_status(self):
        account = self._make_account('not_found')
        account.write({'akahu_account_id': 'acc_not_found', 'akahu_status': 'ACTIVE'})
        with mock.patch('requests.get', return_value=self._api_response(404)):
            result = account.action_sync_transactions()
        self.assertEqual(result['params']['type'], 'danger')
        self.assertEqual(account.api_connection_status, 'unknown')
        self.assertEqual(account.akahu_status, 'ACTIVE')

    def test_token_exchange_failure_is_safe(self):
        controller = AkahuOAuthController()
        fake_request = self._mock_request(self._callback_state())

        with mock.patch('odoo.addons.nz_bank_reconciliation.controllers.akahu_oauth.request', fake_request):
            with mock.patch.object(type(self.credential), '_exchange_oauth_code', side_effect=ValidationError('invalid code user_token_secret')):
                response = controller.akahu_oauth_callback(state='expected-state', code='code123')

        self.assertIn('Akahu OAuth completed but the token exchange or account retrieval failed', response)
        self.assertNotIn('user_token_secret', self.credential.error_message or '')

    def test_wizard_rejects_option_from_other_wizard(self):
        journal = self._make_journal('foreign_option')
        wizard_a = self.WizardModel.create({
            'credential_id': self.credential.id,
            'journal_id': journal.id,
        })
        wizard_b = self.WizardModel.create({
            'credential_id': self.credential.id,
            'journal_id': journal.id,
        })
        foreign_option = self.OptionModel.create({
            'wizard_id': wizard_b.id,
            'akahu_account_id': 'acc_foreign_123',
            'display_name': 'Foreign option',
        })
        wizard_a.write({'selected_option_id': foreign_option.id})

        with self.assertRaisesRegex(ValidationError, 'does not belong to this OAuth session'):
            wizard_a.action_save()

    def test_multiple_credentials_can_exist_for_same_company(self):
        credential_b = self.Credential.create({
            'company_id': self.company.id,
            'app_token': 'app_token_patch5_second_cfg',
            'app_secret': 'app_secret_patch5_second_cfg',
            'user_access_token': 'user_token_patch5_second_cfg',
            'oauth_redirect_uri': 'https://example.nz/nz_bank_reconciliation/oauth/api_redirect',
        })

        self.assertTrue(credential_b)
        self.assertEqual(credential_b.company_id.id, self.company.id)

    def test_wizard_does_not_overwrite_other_credential_mapping(self):
        journal = self._make_journal('isolation')
        account_a = self.AccountModel.create({
            'company_id': self.company.id,
            'credential_id': self.credential.id,
            'journal_id': journal.id,
            'akahu_account_id': 'acc_cfg_a',
        })
        credential_b = self.Credential.create({
            'company_id': self.company.id,
            'app_token': 'app_token_patch5_isolation_b',
            'app_secret': 'app_secret_patch5_isolation_b',
            'user_access_token': 'user_token_patch5_isolation_b',
            'oauth_redirect_uri': 'https://example.nz/nz_bank_reconciliation/oauth/api_redirect',
        })
        wizard_b = self.WizardModel.create({
            'credential_id': credential_b.id,
            'journal_id': journal.id,
        })
        option_b = self.OptionModel.create({
            'wizard_id': wizard_b.id,
            'akahu_account_id': 'acc_cfg_b',
            'display_name': 'Isolated Account B',
        })
        wizard_b.write({'selected_option_id': option_b.id})

        with self.assertRaisesRegex(ValidationError, 'already linked to another Akahu credential configuration'):
            wizard_b.action_save()

        account_a = self.AccountModel.browse(account_a.id)
        self.assertEqual(account_a.credential_id.id, self.credential.id)
        self.assertEqual(account_a.akahu_account_id, 'acc_cfg_a')

    def test_oauth_callback_for_credential_b_does_not_modify_credential_a(self):
        credential_a = self.credential
        credential_a.write({'user_access_token': 'user_token_credential_a_before'})

        credential_b = self.Credential.create({
            'company_id': self.company.id,
            'app_token': 'app_token_patch5_cb_isolation_b',
            'app_secret': 'app_secret_patch5_cb_isolation_b',
            'user_access_token': 'user_token_credential_b_before',
            'oauth_redirect_uri': 'https://example.nz/nz_bank_reconciliation/oauth/api_redirect',
        })
        journal_b = self._make_journal('cb_isolation_b')
        account_b = self.AccountModel.create({
            'company_id': self.company.id,
            'credential_id': credential_b.id,
            'journal_id': journal_b.id,
            'akahu_account_id': 'acc_cfg_b_only',
        })

        controller = AkahuOAuthController()
        state_b = self._callback_state(
            credential_id=credential_b.id,
            redirect_uri=credential_b.oauth_redirect_uri,
        )
        fake_request = self._mock_request(state_b)

        with mock.patch('odoo.addons.nz_bank_reconciliation.controllers.akahu_oauth.request', fake_request):
            with mock.patch.object(type(self.credential), '_exchange_oauth_code', return_value='user_token_credential_b_after'):
                with mock.patch.object(type(self.credential), '_fetch_oauth_accounts', return_value=[{
                    '_id': 'acc_cfg_b_only',
                    'name': 'BNZ B1',
                    'formatted_account': '02-0000-0000005-00',
                    'connection': {'name': 'BNZ'},
                    'status': 'ACTIVE',
                }]):
                    response = controller.akahu_oauth_callback(state='expected-state', code='code123')

        credential_a = self.Credential.browse(credential_a.id)
        credential_b = self.Credential.browse(credential_b.id)
        account_b = self.AccountModel.browse(account_b.id)
        self.assertEqual(credential_a._get_user_access_token(), 'user_token_credential_a_before')
        self.assertEqual(credential_b._get_user_access_token(), 'user_token_credential_b_after')
        self.assertEqual(account_b.credential_id.id, credential_b.id)

    def test_replace_credentials_action_remains_credential_scoped(self):
        credential_b = self.Credential.create({
            'company_id': self.company.id,
            'app_token': 'app_token_patch5_replace_scope_b',
            'app_secret': 'app_secret_patch5_replace_scope_b',
            'user_access_token': 'user_token_patch5_replace_scope_b',
            'oauth_redirect_uri': 'https://example.nz/nz_bank_reconciliation/oauth/api_redirect',
        })

        action_a = self.credential.action_open_replace_credentials_wizard()
        action_b = credential_b.action_open_replace_credentials_wizard()

        self.assertEqual(action_a.get('res_model'), 'akahu.credential.replace.wizard')
        self.assertEqual(action_b.get('res_model'), 'akahu.credential.replace.wizard')
        self.assertEqual(action_a.get('context', {}).get('default_credential_id'), self.credential.id)
        self.assertEqual(action_b.get('context', {}).get('default_credential_id'), credential_b.id)

    def test_manual_refresh_updates_live_inactive_status(self):
        account = self._make_account('manual_inactive_live')
        account.write({
            'akahu_account_id': 'acc_manual_inactive_1',
            'akahu_status': 'ACTIVE',
        })

        def fake_api_get(user_token, path, params=None):
            if path == '/accounts':
                return {
                    'success': True,
                    'items': [{
                        '_id': 'acc_manual_inactive_1',
                        'name': 'Everyday',
                        'formatted_account': '12-0000-0000016-00',
                        'connection': {'name': 'ANZ'},
                        'status': 'INACTIVE',
                    }],
                }
            return {'success': True, 'items': []}

        with mock.patch.object(type(account), '_get_user_token', return_value='user_token_x'):
            with mock.patch.object(type(self.credential), '_api_get', side_effect=fake_api_get):
                result = account.action_refresh_account_info()

        account = self.AccountModel.browse(account.id)
        self.assertEqual(account.akahu_status, 'INACTIVE')
        self.assertEqual(result['params']['type'], 'warning')
        self.assertTrue(result['params']['sticky'])
