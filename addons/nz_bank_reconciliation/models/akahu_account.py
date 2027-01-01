# -*- coding: utf-8 -*-
import logging
from odoo import models, fields, api, _
from odoo.exceptions import UserError, AccessError
from .akahu_credential import (
    AkahuAPIError, AkahuAccountStatusError, _encrypt_token, _decrypt_token, _redact_secret,
)

_logger = logging.getLogger(__name__)

PROTECTED_FIELDS = {
    'user_token',
    'credential_id',
    'journal_id',
    'company_id',
}


class AkahuAccount(models.Model):
    """
    Represents one connected bank account in Akahu and maps to an Odoo journal.
    User access token is sourced from linked credentials by default, with
    account-level override retained for backward compatibility.

    SEC-01 FIX: user_token is encrypted at rest via AES-256-GCM.
    Use self._get_user_token() in server-side code — never read
    self.user_token directly and pass it to an API call.

    BUG FIX (multi-account): action_refresh_account_info() now raises
    a clear error when a user token maps to more than one Akahu account
    and no akahu_account_id is set yet, instead of silently picking
    items[0].
    """
    _name = 'akahu.account'
    _description = 'Akahu Connected Bank Account'
    _order = 'company_id, bank_name, akahu_account_name'

    # ── Odoo-side fields ──────────────────────────────────────────────────────
    name = fields.Char(
        string='Account Label',
        compute='_compute_name',
        store=True,
    )
    company_id = fields.Many2one(
        'res.company',
        string='Company',
        required=True,
        default=lambda self: self.env.company,
    )
    credential_id = fields.Many2one(
        'akahu.credential',
        string='Akahu Credentials',
        required=True,
        domain="[('company_id', '=', company_id)]",
        # VNZ-03 FIX: was 'cascade' — deleting a credential silently wiped
        # every connected bank account with no confirmation. 'restrict'
        # means the credential can't be deleted while accounts still
        # reference it; disconnect/archive the accounts first, or use the
        # Revoke Credentials wizard to clear tokens without deleting rows.
        ondelete='restrict',
    )
    journal_id = fields.Many2one(
        'account.journal',
        string='Odoo Bank Journal',
        domain="[('type', '=', 'bank'), ('company_id', '=', company_id)]",
        required=True,
        help='Transactions from this Akahu account will be imported into this journal.',
    )
    active = fields.Boolean(default=True)

    # ── Akahu-side fields ─────────────────────────────────────────────────────
    # SEC-01 FIX: stored encrypted — use _get_user_token() to read
    user_token = fields.Char(
        string='User Access Token',
        required=False,
        # VNZ-11 FIX: see akahu_credential.py — password=True is not a valid
        # Char parameter here; masking is applied via widget="password" in
        # views/akahu_account_views.xml instead.
        groups='base.group_erp_manager',
           help='Optional per-account override token. If empty, the token from '
               'linked Akahu Credentials is used. Stored encrypted. '
               'Visible to ERP Managers only.',
    )
    akahu_account_id = fields.Char(
        string='Akahu Account ID',
        readonly=True,
        help='Populated automatically after first sync (acc_...)',
    )
    akahu_account_name = fields.Char(string='Account Name (Akahu)', readonly=True)
    akahu_formatted_account = fields.Char(string='Bank Account Number', readonly=True)
    bank_name = fields.Char(string='Bank / Institution', readonly=True)
    akahu_status = fields.Selection([
        ('ACTIVE', 'Active'),
        ('INACTIVE', 'Inactive'),
        ('DISCONNECTED', 'Disconnected'),
        ('UNKNOWN', 'Unknown'),
    ], string='Akahu Status', default='UNKNOWN', readonly=True)
    api_connection_status = fields.Selection([
        ('untested', 'Not Verified'),
        ('connected', 'Connected'),
        ('auth_failed', 'Authentication / Authorization Failed'),
        ('disconnected', 'Disconnected / Revoked'),
        ('unknown', 'Connection Unverified'),
        ('error', 'Connection Error'),
    ], string='API Connection', default='untested', readonly=True, copy=False)
    display_akahu_status = fields.Selection([
        ('ACTIVE', 'Active'),
        ('INACTIVE', 'Inactive'),
        ('DISCONNECTED', 'Disconnected'),
        ('UNKNOWN', 'Unknown'),
    ], string='Akahu Status', compute='_compute_display_akahu_status',
       help='Shown as inactive when the API connection is not verified. '
            'The last status confirmed by Akahu is preserved separately.')
    api_last_checked = fields.Datetime(string='API Connection Last Checked', readonly=True, copy=False)
    status_last_checked = fields.Datetime(string='Account Status Last Verified', readonly=True, copy=False)
    status_error_code = fields.Integer(string='Last API HTTP Status', readonly=True, copy=False)
    status_error_message = fields.Char(string='Last API Check', readonly=True, copy=False)
    balance_available = fields.Float(string='Available Balance (NZD)', readonly=True)
    last_refreshed = fields.Datetime(string='Last Refreshed by Akahu', readonly=True)
    last_synced = fields.Datetime(string='Last Synced to Odoo', readonly=True)

    sync_cursor = fields.Char(
        string='Sync Cursor',
        readonly=True,
        help='Akahu pagination cursor. Used internally — do not edit.',
    )
    sync_failure_count = fields.Integer(
        string='Consecutive Sync Failures',
        default=0,
        readonly=True,
    )
    last_failure = fields.Datetime(
        string='Last Sync Failure',
        readonly=True,
    )
    last_failure_notification = fields.Datetime(
        string='Last Failure Notification',
        readonly=True,
    )
    has_user_token = fields.Boolean(
        compute='_compute_has_user_token',
    )

    _sql_constraints = [
        (
            'journal_unique',
            'UNIQUE(journal_id)',
            'Each Odoo journal can only be linked to one Akahu bank account. '
            'Please choose a different journal or edit the existing account.',
        ),
    ]

    # ── Encryption hooks ──────────────────────────────────────────────────────

    def write(self, vals):
        if PROTECTED_FIELDS.intersection(vals) and not self.env.user.has_group('base.group_erp_manager'):
            raise AccessError(_('Only ERP Managers can modify Akahu account configuration.'))

        # SEC-01: Encrypt user_token before persisting to the database.
        if 'user_token' in vals and vals['user_token']:
            vals['user_token'] = _encrypt_token(self.env, vals['user_token'])
        return super().write(vals)

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.user.has_group('base.group_erp_manager'):
            raise AccessError(_('Creating Akahu accounts is restricted to ERP Managers.'))

        for vals in vals_list:
            if vals.get('user_token'):
                vals['user_token'] = _encrypt_token(self.env, vals['user_token'])
        return super().create(vals_list)

    def unlink(self):
        if not self.env.user.has_group('base.group_erp_manager'):
            raise AccessError(_('Deleting Akahu accounts is restricted to ERP Managers.'))
        return super().unlink()

    def _get_user_token(self):
        """Return decrypted user token, preferring account override then credential token."""
        self.ensure_one()
        account = self.sudo()
        if account.user_token:
            return _decrypt_token(account.env, account.user_token)
        return account.credential_id._get_user_access_token()

    # ── Computed ──────────────────────────────────────────────────────────────
    @api.depends('akahu_status', 'api_connection_status')
    def _compute_display_akahu_status(self):
        for rec in self:
            rec.display_akahu_status = (
                (rec.akahu_status or 'UNKNOWN')
                if rec.api_connection_status == 'connected'
                else 'INACTIVE'
            )

    @api.depends('bank_name', 'akahu_account_name', 'akahu_formatted_account')
    def _compute_name(self):
        for rec in self:
            parts = [
                rec.bank_name or '',
                rec.akahu_account_name or '',
                rec.akahu_formatted_account or '',
            ]
            rec.name = ' — '.join(p for p in parts if p) or _('New Account')

    @api.depends('user_token')
    def _compute_has_user_token(self):
        for rec in self:
            rec.has_user_token = bool(rec.user_token or rec.credential_id.user_access_token)

    def _is_inactive_warning(self):
        return self.akahu_status in ('INACTIVE', 'DISCONNECTED')

    # ── Actions ───────────────────────────────────────────────────────────────

    def action_reconnect_akahu(self):
        self.ensure_one()
        return self.credential_id._build_oauth_start_action(flow_kind='reauthorize')

    def action_open_replace_user_token_wizard(self):
        if not self.env.user.has_group('base.group_erp_manager'):
            from odoo.exceptions import AccessError
            raise AccessError(_('Replacing user tokens is restricted to ERP Managers.'))

        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Replace User Token'),
            'res_model': 'akahu.account.replace.token.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_account_id': self.id},
        }

    def action_refresh_account_info(self):
        """
        Calls GET /accounts and updates account metadata & status.

        BUG FIX (multi-account): When no akahu_account_id is stored yet and
        the user token grants access to more than one Akahu account, we now
        raise a descriptive error listing the available account IDs rather
        than silently picking items[0].  The admin must set akahu_account_id
        manually (or via a future selection wizard) before the first sync.
        """
        # METHOD GUARD: Raises AccessError if the RPC caller is not an Accounting Manager.
        # This prevents unprivileged internal users from invoking this method directly
        # via XML-RPC or JSON-RPC, which bypasses the UI but not the ORM method layer.
        if not self.env.user.has_group('account.group_account_manager'):
            from odoo.exceptions import AccessError
            raise AccessError(_('This action is restricted to Accounting Managers.'))

        self.ensure_one()
        cred = self.credential_id
        scoped_credential = cred.with_context(
            akahu_account_id=self.id,
            akahu_token_scope='account' if self.sudo().user_token else 'credential',
        )
        try:
            data = scoped_credential._api_get(self._get_user_token(), '/accounts')
        except AkahuAPIError as e:
            message = str(e)
            return self._connection_notification(
                _('Akahu Account Status Not Refreshed'),
                message or _('Akahu account status could not be verified.'),
                level='danger', reload=True,
            )

        items = data.get('items', [])
        matched = None

        if self.akahu_account_id:
            # Known ID — find exact match
            matched = next((i for i in items if i.get('_id') == self.akahu_account_id), None)
            if not matched:
                message = _('Akahu account was not returned by the /accounts response. Its status could not be verified; review its mapping and permissions.')
                self.write({
                    'api_connection_status': 'unknown',
                    'status_error_code': False,
                    'status_error_message': message,
                })
                return self._connection_notification(_('Akahu Account Not Found'), message, level='warning', reload=True)
        else:
            # First-time resolution
            if len(items) == 0:
                message = _('Akahu connection succeeded, but returned no accounts. The existing bank account status was not changed.')
                self.write({
                    'api_connection_status': 'unknown',
                    'status_error_code': False,
                    'status_error_message': message,
                })
                return self._connection_notification(_('No Akahu Accounts Found'), message, level='warning', reload=True)
            if len(items) == 1:
                # Unambiguous — safe to auto-select
                matched = items[0]
            else:
                # BUG FIX: Multiple accounts — refuse to pick arbitrarily.
                # List available IDs so the admin can set the correct one.
                available = ', '.join(
                    '%s (%s)' % (i.get('_id', '?'), i.get('name', '?'))
                    for i in items
                )
                message = _(
                    'This User Token grants access to %d Akahu accounts:\n\n%s\n\n'
                    'Please enter the correct "Akahu Account ID" (acc_...) in the '
                    '"Akahu Account ID" field, then refresh again.'
                ) % (len(items), available)
                return self._connection_notification(_('Select Akahu Account'), message, level='warning', reload=True)

        vals = {
            'akahu_account_id': matched.get('_id'),
            'akahu_account_name': matched.get('name'),
            'akahu_formatted_account': matched.get('formatted_account'),
            'bank_name': matched.get('connection', {}).get('name'),
            'akahu_status': matched.get('status') if matched.get('status') in ('ACTIVE', 'INACTIVE') else 'UNKNOWN',
            'balance_available': matched.get('balance', {}).get('available', 0.0),
            'api_connection_status': 'connected',
            'status_last_checked': fields.Datetime.now(),
            'status_error_code': False,
            'status_error_message': False,
        }
        refreshed_ts = matched.get('refreshed', {}).get('transactions')
        if refreshed_ts:
            vals['last_refreshed'] = fields.Datetime.from_string(
                refreshed_ts.replace('T', ' ').split('.')[0]
            )
        self.write(vals)

        status_msg = (
            '✅ Active' if vals['akahu_status'] == 'ACTIVE'
            else '⚠️ %s — reconnection required!' % (vals['akahu_status'] or 'Inactive')
        )
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Account Info Refreshed'),
                'message': '%s | %s | Status: %s' % (
                    vals['bank_name'], vals['akahu_formatted_account'], status_msg
                ),
                'type': 'success' if vals['akahu_status'] == 'ACTIVE' else 'warning',
                'sticky': vals['akahu_status'] in ('INACTIVE', 'DISCONNECTED'),
                'next': {'type': 'ir.actions.client', 'tag': 'reload'},
            }
        }

    def _connection_notification(self, title, message, level='warning', reload=False):
        self.ensure_one()
        params = {
            'title': title,
            'message': message,
            'type': level,
            'sticky': True,
        }
        if reload:
            params['next'] = {'type': 'ir.actions.client', 'tag': 'reload'}
        return {'type': 'ir.actions.client', 'tag': 'display_notification', 'params': params}

    def action_sync_transactions(self):
        """Manual trigger to sync transactions for this account."""
        # METHOD GUARD: Raises AccessError if the RPC caller is not an Accounting Manager.
        # This prevents unprivileged internal users from invoking this method directly
        # via XML-RPC or JSON-RPC, which bypasses the UI but not the ORM method layer.
        if not self.env.user.has_group('account.group_account_manager'):
            from odoo.exceptions import AccessError
            raise AccessError(_('This action is restricted to Accounting Managers.'))

        self.ensure_one()
        engine = self.env['akahu.sync.engine']
        try:
            result = engine.sync_account(self, trigger_source='manual_account')
        except (AkahuAPIError, AkahuAccountStatusError) as exc:
            message = str(exc)
            return self._connection_notification(_('Akahu Sync Failed'), message, level='danger', reload=True)
        if result.get('failed') or result.get('skipped_lock') or result.get('skipped_disconnected'):
            return self._connection_notification(
                _('Akahu Sync Incomplete'),
                _('The synchronization did not complete successfully. Check the Akahu sync logs.'),
                level='warning', reload=True,
            )
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Sync Complete'),
                'message': _('%d new transaction(s) imported for %s.') % (
                    result.get('imported', 0), self.name
                ),
                'type': 'success',
                'next': {'type': 'ir.actions.client', 'tag': 'reload'},
            }
        }
