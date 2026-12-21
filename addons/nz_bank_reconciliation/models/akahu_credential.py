# -*- coding: utf-8 -*-
import base64
import binascii
import logging
import os
import time
import requests
from pathlib import Path
from urllib.parse import urlencode, urlparse

from odoo import models, fields, api, _
from odoo.exceptions import UserError, ValidationError
from odoo.tools import config as odoo_config
from ..utils.log_redaction import sanitize_log_value

_logger = logging.getLogger(__name__)

OAUTH_CALLBACK_PATH = '/nz_bank_reconciliation/oauth/api_redirect'

# VNZ-19 FIX: shared redaction helper so every place that stores/returns
# error text uses the same denylist consistently. This is defense-in-depth,
# not the primary control (secrets are never intentionally echoed back) —
# the denylist can still miss a secret with unusual characters or under 20
# chars, so this narrows exposure rather than eliminating it.
import re as _re


def _redact_secret(text):
    if not text:
        return text
    return _re.sub(r'[a-zA-Z0-9_]{20,}', '[REDACTED]', text)


AKAHU_BASE_URL = 'https://api.akahu.io/v1'

# RISK-01 FIX: Retry configuration for HTTP 429 (rate-limit) responses.
_MAX_RETRIES = 4
_RETRY_BACKOFF = [1, 2, 4, 8]  # seconds between attempts


class AkahuAPIError(UserError):
    """Sanitized API failure that can safely be handled at an RPC boundary."""


class AkahuAccountStatusError(UserError):
    """Authoritative account status prevents synchronization."""

# ---------------------------------------------------------------------------
# Token encryption helpers
# ---------------------------------------------------------------------------
# SEC-01 FIX: Tokens are encrypted at rest using AES-256-GCM (via the
# `cryptography` package that ships with Odoo 16+). The symmetric key is
# sourced from AKAHU_TOKEN_KEY (if set) or from an instance-local key file
# under Odoo's data_dir. It is never stored in PostgreSQL.
# ---------------------------------------------------------------------------

def _get_encryption_key(env):
    """Return the 32-byte AES key used to encrypt/decrypt tokens.

    VNZ-06 FIX: encryption-at-rest must survive a database compromise.
    Priority: (1) AKAHU_TOKEN_KEY env var, (2) instance-local key file.
    The key is never persisted in PostgreSQL.
    """
    env_key_b64 = os.environ.get('AKAHU_TOKEN_KEY')
    if env_key_b64:
        key = _decode_key_material(env_key_b64, source_label='AKAHU_TOKEN_KEY')
    else:
        key = _read_or_create_file_key()

    # One-time migration path for installations that still carry the
    # historical database-stored key. We only use it to re-encrypt existing
    # ciphertext and immediately remove it from ir.config_parameter.
    _migrate_legacy_db_key(env, key)
    return key


# VNZ-13 FIX: an explicit version marker on every ciphertext blob so
# "is this value already encrypted?" is a prefix check, not a guess based on
# byte length/shape. Previously a plaintext App Secret that happened to be
# valid base64 of 28+ bytes was silently classified as "already encrypted"
# and left in plaintext (see migration script).
_CIPHERTEXT_MARKER = 'gcm1:'

_LEGACY_PLAINTEXT_PARAM_KEYS = (
    'akahu.access_token',
    'akahu.api_key',
    'akahu.app_id',
    'akahu.account_id',
    'akahu.user_id',
)
_LEGACY_PLAINTEXT_CLEANUP_DONE_KEY = 'akahu.legacy_plaintext_cleanup_done'

_KEY_FILE_NAME = 'akahu_token.key'
_KEY_FILE_DIR = 'nz_bank_reconciliation'


def _get_key_file_path():
    data_dir = odoo_config.get('data_dir')
    if not data_dir:
        raise UserError(_(
            'Odoo data_dir is not configured. Configure data_dir so the '
            'Akahu encryption key file can be stored outside PostgreSQL.'
        ))
    return Path(data_dir) / _KEY_FILE_DIR / _KEY_FILE_NAME


def _decode_key_material(raw_key_b64, source_label='encryption key'):
    try:
        if isinstance(raw_key_b64, str):
            raw_key_b64 = raw_key_b64.encode()
        key = base64.urlsafe_b64decode(raw_key_b64)
    except (binascii.Error, ValueError, TypeError):
        raise UserError(_(
            'The Akahu %s is invalid. It must be a base64-encoded 32-byte key.'
        ) % source_label)

    if len(key) != 32:
        raise UserError(_(
            'The Akahu %s has invalid length. It must decode to exactly '
            '32 bytes for AES-256-GCM.'
        ) % source_label)
    return key


def _read_or_create_file_key():
    key_path = _get_key_file_path()
    if key_path.exists():
        try:
            key_b64 = key_path.read_bytes().strip()
        except OSError as e:
            raise UserError(_(
                'Cannot read Akahu encryption key file at %s: %s'
            ) % (str(key_path), str(e)))

        try:
            key = _decode_key_material(key_b64, source_label='key file')
        except UserError:
            raise UserError(_(
                'The Akahu key file at %s is invalid or corrupt. Restore the '
                'original key file from backup, or set AKAHU_TOKEN_KEY to the '
                'original key value used to encrypt existing tokens.'
            ) % str(key_path))
        try:
            os.chmod(str(key_path), 0o600)
        except OSError:
            # Non-POSIX filesystems may not support chmod semantics.
            pass
        return key

    key_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        from cryptography.fernet import Fernet
        key_b64 = Fernet.generate_key()
    except Exception:
        # Fallback preserves the same 32-byte key size expected by AES-256-GCM.
        key_b64 = base64.urlsafe_b64encode(os.urandom(32))

    try:
        with open(key_path, 'xb') as fp:
            fp.write(key_b64)
            fp.write(b'\n')
        os.chmod(str(key_path), 0o600)
    except FileExistsError:
        # Race-safe: another worker created the key file first.
        key_b64 = key_path.read_bytes().strip()
    except OSError as e:
        raise UserError(_(
            'Cannot create Akahu encryption key file at %s: %s'
        ) % (str(key_path), str(e)))

    return _decode_key_material(key_b64, source_label='key file')


def _encrypt_token_with_key(plaintext, key):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = os.urandom(12)  # 96-bit nonce recommended for GCM
    ct = AESGCM(key).encrypt(nonce, plaintext.encode(), None)
    return _CIPHERTEXT_MARKER + base64.b64encode(nonce + ct).decode()


def _decrypt_token_with_key(blob, key):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    payload = blob[len(_CIPHERTEXT_MARKER):]
    raw = base64.b64decode(payload)
    nonce, ct = raw[:12], raw[12:]
    return AESGCM(key).decrypt(nonce, ct, None).decode()


def _migrate_legacy_db_key(env, active_key):
    """One-time migration: re-encrypt ciphertext from legacy DB key to active key."""
    ICP = env['ir.config_parameter'].sudo()

    def _has_verified_encrypted_credentials():
        has_encrypted_app_token = bool(
            env['akahu.credential'].sudo().search([
                ('app_token', '=like', _CIPHERTEXT_MARKER + '%'),
            ], limit=1)
        )

        has_encrypted_user_token = bool(
            env['akahu.account'].sudo().search([
                ('user_token', '=like', _CIPHERTEXT_MARKER + '%'),
            ], limit=1)
        )

        return has_encrypted_app_token and has_encrypted_user_token

    def _cleanup_legacy_plaintext_params():
        if ICP.get_param(_LEGACY_PLAINTEXT_CLEANUP_DONE_KEY) == '1':
            return

        legacy_params = ICP.search([('key', 'in', list(_LEGACY_PLAINTEXT_PARAM_KEYS))])
        if not legacy_params:
            ICP.set_param(_LEGACY_PLAINTEXT_CLEANUP_DONE_KEY, '1')
            return

        if not _has_verified_encrypted_credentials():
            return

        legacy_params.unlink()
        ICP.set_param(_LEGACY_PLAINTEXT_CLEANUP_DONE_KEY, '1')
        _logger.info('Removed obsolete plaintext configuration.')

    legacy_b64 = ICP.get_param('akahu.token_key')

    if legacy_b64:
        legacy_key = _decode_key_material(legacy_b64, source_label='legacy database key')

        def _rewrite_table(table, fields_to_process):
            select_cols = ', '.join(['id'] + fields_to_process)
            env.cr.execute('SELECT %s FROM %s' % (select_cols, table))
            rows = env.cr.fetchall()
            for row in rows:
                rec_id = row[0]
                updates = {}
                for idx, field_name in enumerate(fields_to_process, start=1):
                    value = row[idx]
                    if not value or not value.startswith(_CIPHERTEXT_MARKER):
                        continue
                    try:
                        plain = _decrypt_token_with_key(value, legacy_key)
                    except Exception:
                        # Already migrated or encrypted with a different key.
                        continue
                    updates[field_name] = _encrypt_token_with_key(plain, active_key)

                if updates:
                    set_sql = ', '.join('%s = %%s' % k for k in updates.keys())
                    params = list(updates.values()) + [rec_id]
                    env.cr.execute(
                        'UPDATE %s SET %s WHERE id = %%s' % (table, set_sql),
                        params,
                    )

        _rewrite_table('akahu_credential', ['app_token', 'app_secret'])
        _rewrite_table('akahu_account', ['user_token'])
        ICP.search([('key', '=', 'akahu.token_key')]).unlink()
        _logger.info('Migrated legacy Akahu credentials.')

    _cleanup_legacy_plaintext_params()


def _encrypt_token(env, plaintext):
    """Encrypt *plaintext* string; return a marker-prefixed base64 'nonce||ciphertext||tag' blob."""
    if not plaintext:
        return plaintext
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        _logger.error(
            'SEC-01: cryptography package not available — refusing to store token plaintext.'
        )
        raise UserError(_(
            'Cannot store Akahu credentials because the required encryption '
            'library is not installed on this server. Contact your administrator.'
        ))
    key = _get_encryption_key(env)
    return _encrypt_token_with_key(plaintext, key)


def _decrypt_token(env, blob):
    """Decrypt a blob produced by _encrypt_token; return the original string."""
    if not blob:
        return blob
    if not blob.startswith(_CIPHERTEXT_MARKER):
        # No marker: legacy plaintext value that predates SEC-01, or the
        # `cryptography` package was unavailable at write time. Return as-is
        # so existing credentials keep working after upgrade.
        return blob
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        # VNZ-12 FIX: this is a real error state (we have a marked ciphertext
        # but can't decrypt it), not a legacy-plaintext case — fail closed
        # instead of returning the raw ciphertext blob as if it were a token.
        _logger.error('SEC-01: cryptography package not available — cannot decrypt stored token.')
        raise UserError(_(
            'Cannot decrypt the stored Akahu token: the required encryption '
            'library is not installed on this server. Contact your administrator.'
        ))
    payload = blob[len(_CIPHERTEXT_MARKER):]
    try:
        key = _get_encryption_key(env)
        return _decrypt_token_with_key(_CIPHERTEXT_MARKER + payload, key)
    except Exception:
        # VNZ-12 FIX: previously this silently returned the raw ciphertext
        # blob, which was then sent to Akahu as a bearer token (a confusing
        # 401 instead of a clear error). Fail closed with a clear message —
        # this happens when the encryption key changed/was reset.
        _logger.error('SEC-01: failed to decrypt stored token — encryption key may have changed.')
        raise UserError(_(
            'Cannot decrypt the stored Akahu token. This usually means the '
            'server\'s encryption key was reset or changed. Please re-enter '
            'the App Token / App Secret / User Token to fix this.'
        ))


class AkahuCredential(models.Model):
    """
    Stores one Akahu App configuration (App Token/App Secret/User token set).
    Multiple independent credential records may exist per company.

    SEC-01 FIX: sensitive tokens are encrypted before being written to the
    database (AES-256-GCM). The raw values are never stored as plaintext.
    Use token getter helpers to retrieve decrypted values in server-side code.
    """
    _name = 'akahu.credential'
    _description = 'Akahu API Credentials'
    _rec_name = 'company_id'

    company_id = fields.Many2one(
        'res.company',
        string='Company',
        required=True,
        default=lambda self: self.env.company,
        ondelete='cascade',
    )
    # Stored encrypted — do NOT read .app_token directly in code; use _get_app_token()
    app_token = fields.Char(
        string='App Token',
        required=True,
        groups='base.group_erp_manager',
        help='Your Akahu App Token (starts with app_token_...). '
             'Stored encrypted. Visible to ERP Managers only.',
    )
    # Stored encrypted — do NOT read .user_access_token directly in code;
    # use _get_user_access_token()
    user_access_token = fields.Char(
        string='User Access Token',
        groups='base.group_erp_manager',
        help='Akahu User Access Token (user_token_...). Stored encrypted. '
             'Visible to ERP Managers only.',
    )
    # Legacy field retained for backward compatibility with existing databases.
    # New flow uses user_access_token instead.
    app_secret = fields.Char(
        string='App Secret (Legacy)',
        required=False,
        # VNZ-11 FIX: `password=True` is not a valid Char field parameter in
        # this Odoo version (it was silently ignored, logging an install
        # warning, and did NOT mask the field). Masking is now applied at
        # the view level with widget="password" instead — see
        # views/akahu_credential_views.xml.
        groups='base.group_erp_manager',
        help='Your Akahu App Secret. Stored encrypted. '
             'Visible to ERP Managers only — never sent to regular users.',
    )
    oauth_redirect_uri = fields.Char(
        string='OAuth Redirect URI',
        groups='base.group_erp_manager',
        help='Registered Akahu OAuth callback URI. Must exactly match the URI configured in Akahu.',
    )

    active = fields.Boolean(default=True)
    connection_status = fields.Selection([
        ('untested', 'Not Tested'),
        ('ok', 'Connected'),
        ('auth_failed', 'Authentication Failed'),
        ('disconnected', 'Disconnected / Revoked'),
        ('unknown', 'Connection Unverified'),
        ('error', 'Error'),
    ], string='Status', default='untested', readonly=True)
    last_tested = fields.Datetime(string='Last Tested', readonly=True)
    error_message = fields.Char(string='Last Error', readonly=True)
    has_credentials = fields.Boolean(
        compute='_compute_has_credential_flags',
    )
    has_app_token = fields.Boolean(
        compute='_compute_has_credential_flags',
    )
    has_app_secret = fields.Boolean(
        compute='_compute_has_credential_flags',
    )
    has_user_token = fields.Boolean(
        compute='_compute_has_credential_flags',
    )

    @api.depends('app_token', 'app_secret', 'user_access_token')
    def _compute_has_credential_flags(self):
        for rec in self:
            rec.has_app_token = bool(rec.app_token)
            rec.has_app_secret = bool(rec.app_secret)
            rec.has_user_token = bool(rec.user_access_token)
            rec.has_credentials = bool(rec.app_token and rec.user_access_token)

    # -------------------------------------------------------------------------
    # Encryption hooks
    # -------------------------------------------------------------------------

    def write(self, vals):
        # SEC-01: Encrypt tokens before persisting to DB.
        if 'app_token' in vals and vals['app_token']:
            vals['app_token'] = _encrypt_token(self.env, vals['app_token'])
        if 'user_access_token' in vals and vals['user_access_token']:
            vals['user_access_token'] = _encrypt_token(self.env, vals['user_access_token'])
        if 'app_secret' in vals and vals['app_secret']:
            vals['app_secret'] = _encrypt_token(self.env, vals['app_secret'])
        return super().write(vals)

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('app_token'):
                vals['app_token'] = _encrypt_token(self.env, vals['app_token'])
            if vals.get('user_access_token'):
                vals['user_access_token'] = _encrypt_token(self.env, vals['user_access_token'])
            if vals.get('app_secret'):
                vals['app_secret'] = _encrypt_token(self.env, vals['app_secret'])
        return super().create(vals_list)

    def unlink(self):
        # VNZ-03 FIX: the ACL now only grants unlink to base.group_erp_manager
        # (see security/ir.model.access.csv), but this explicit guard is kept
        # as defense-in-depth so the "can destroy, cannot restore" gap cannot
        # reopen from a future ACL edit alone. Deleting a credential while
        # bank accounts still reference it is blocked at the DB level too
        # (see akahu.account.credential_id, now ondelete='restrict').
        if not self.env.user.has_group('base.group_erp_manager'):
            from odoo.exceptions import AccessError
            raise AccessError(_(
                'Deleting Akahu credentials is restricted to ERP Managers. '
                'Use Revoke Credentials to clear tokens instead.'
            ))
        return super().unlink()

    def _get_app_token(self):
        """Return the decrypted app_token value."""
        self.ensure_one()
        cred = self.sudo()
        return _decrypt_token(cred.env, cred.app_token)

    def _get_app_secret(self):
        """Return the decrypted app_secret value."""
        self.ensure_one()
        cred = self.sudo()
        return _decrypt_token(cred.env, cred.app_secret)

    def _get_user_access_token(self):
        """Return the decrypted user access token value."""
        self.ensure_one()
        cred = self.sudo()
        return _decrypt_token(cred.env, cred.user_access_token)

    # -------------------------------------------------------------------------
    # SEC-03: Token revocation / rotation
    # -------------------------------------------------------------------------

    def action_revoke_credentials(self):
        """
        SEC-03 FIX (clause 2.2.1.d): Revoke and clear all stored credentials
        for this company so that fresh tokens can be re-entered.  A
        confirmation wizard is shown before any data is cleared.
        """
        # METHOD GUARD: Restricted to ERP Managers only (same group that can see the
        # credential fields). Prevents account managers from revoking credentials via RPC.
        if not self.env.user.has_group('base.group_erp_manager'):
            from odoo.exceptions import AccessError
            raise AccessError(_('Revoking credentials is restricted to ERP Managers.'))

        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Revoke Akahu Credentials'),
            'res_model': 'akahu.credential.revoke.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_credential_id': self.id},
        }

    def action_open_replace_credentials_wizard(self):
        """Open wizard to configure stored App Token / App Secret settings."""
        if not self.env.user.has_group('base.group_erp_manager'):
            from odoo.exceptions import AccessError
            raise AccessError(_('Replacing credentials is restricted to ERP Managers.'))

        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Replace Akahu Credentials'),
            'res_model': 'akahu.credential.replace.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_credential_id': self.id},
        }

    def _build_oauth_start_action(self, flow_kind='connect'):
        self.ensure_one()
        if flow_kind not in ('connect', 'reauthorize'):
            flow_kind = 'connect'
        return {
            'type': 'ir.actions.act_url',
            'url': '/nz_bank_reconciliation/akahu/oauth/start/%s?flow_kind=%s' % (self.id, flow_kind),
            'target': 'self',
        }

    def action_connect_akahu_oauth(self):
        """Start the server-side Akahu OAuth flow."""
        if not self.env.user.has_group('base.group_erp_manager'):
            from odoo.exceptions import AccessError
            raise AccessError(_('Connecting Akahu is restricted to ERP Managers.'))

        self.ensure_one()
        return self._build_oauth_start_action(flow_kind='connect')

    def action_reauthorize_akahu_oauth(self):
        """Restart Akahu OAuth without clearing the existing token first."""
        if not self.env.user.has_group('base.group_erp_manager'):
            from odoo.exceptions import AccessError
            raise AccessError(_('Replacing credentials is restricted to ERP Managers.'))

        self.ensure_one()
        return self._build_oauth_start_action(flow_kind='reauthorize')

    def _get_oauth_redirect_uri(self):
        self.ensure_one()
        redirect_uri = (self.oauth_redirect_uri or '').strip()
        if not redirect_uri:
            raise ValidationError(_('OAuth Redirect URI is required before connecting Akahu.'))

        parsed = urlparse(redirect_uri)
        if not parsed.scheme or not parsed.netloc:
            raise ValidationError(_('OAuth Redirect URI must be an absolute URL.'))
        if parsed.query or parsed.params or parsed.fragment:
            raise ValidationError(_('OAuth Redirect URI must not contain query parameters, params, or fragments.'))
        if parsed.path != OAUTH_CALLBACK_PATH:
            raise ValidationError(_('OAuth Redirect URI must exactly match %s') % OAUTH_CALLBACK_PATH)
        if parsed.scheme != 'https' and not redirect_uri.startswith('http://localhost'):
            raise ValidationError(_('OAuth Redirect URI must use HTTPS in production.'))
        return redirect_uri

    def _get_current_login_hint(self):
        self.ensure_one()
        user = self.env.user
        email = (user.email or '').strip()
        if email:
            return email
        partner_email = (user.partner_id.email or '').strip() if user.partner_id else ''
        if partner_email:
            return partner_email
        return False

    def _invalidate_user_access(self, reason):
        self.ensure_one()
        safe_reason = reason or _('Akahu access was revoked or expired. Reconnect to resume sync.')
        account_id = self.env.context.get('akahu_account_id')
        token_scope = self.env.context.get('akahu_token_scope') or 'credential'
        if token_scope == 'account' and account_id:
            account = self.env['akahu.account'].sudo().browse(account_id).exists()
            if account and account.credential_id == self:
                account.write({
                    'user_token': '',
                    'api_connection_status': 'disconnected',
                    'api_last_checked': fields.Datetime.now(),
                    'status_error_code': False,
                    'status_error_message': _redact_secret(safe_reason),
                })
            return
        self.sudo().write({
            'user_access_token': '',
            'connection_status': 'disconnected',
            'error_message': safe_reason,
            'last_tested': fields.Datetime.now(),
        })
        linked_accounts = self.env['akahu.account'].sudo().search([
            ('credential_id', '=', self.id),
            ('user_token', '=', False),
        ])
        if linked_accounts:
            linked_accounts.write({
                'user_token': '',
                # The API authentication failure does not prove that the bank
                # account itself is inactive. Keep the last API-confirmed
                # status and mark it unverified until a successful /accounts.
                'api_connection_status': 'disconnected',
                'api_last_checked': fields.Datetime.now(),
                'status_error_code': False,
                'status_error_message': _redact_secret(safe_reason),
            })
        self.env['ir.config_parameter'].sudo().set_param(
            'akahu.credential.%s.user_id' % self.id,
            '',
        )

    def _api_call_scope_accounts(self):
        self.ensure_one()
        scope = self.env.context.get('akahu_token_scope') or 'credential'
        if scope == 'pending':
            return self.env['akahu.account'].sudo().browse()
        account_id = self.env.context.get('akahu_account_id')
        if scope == 'account' and account_id:
            account = self.env['akahu.account'].sudo().browse(account_id).exists()
            return account if account and account.credential_id == self else self.env['akahu.account']
        if scope == 'account':
            return self.env['akahu.account']
        return self.env['akahu.account'].sudo().search([
            ('credential_id', '=', self.id), ('user_token', '=', False),
        ])

    def _mark_api_connection_failure(self, status, status_code=False, message=False):
        """Record API diagnostics without changing the last confirmed bank status."""
        self.ensure_one()
        safe_message = _redact_secret(str(message or _('Akahu status could not be verified.'))[:256])
        now = fields.Datetime.now()
        scope = self.env.context.get('akahu_token_scope') or 'credential'
        if scope == 'pending':
            return
        if scope != 'account':
            self.sudo().write({
                'connection_status': status,
                'last_tested': now,
                'error_message': safe_message,
            })
        accounts = self._api_call_scope_accounts()
        if accounts:
            accounts.write({
                'api_connection_status': status,
                'api_last_checked': now,
                'status_error_code': int(status_code) if status_code else False,
                'status_error_message': safe_message,
            })

    def _mark_api_connection_success(self):
        """Record transport success; only authoritative /accounts updates Akahu status."""
        self.ensure_one()
        now = fields.Datetime.now()
        scope = self.env.context.get('akahu_token_scope') or 'credential'
        if scope == 'pending':
            return
        if scope != 'account':
            self.sudo().write({
                'connection_status': 'ok',
                'last_tested': now,
                'error_message': False,
            })
            # A successful request with the shared token resolves a previous
            # shared authentication failure, without claiming to have
            # re-verified each account's bank status.
            recovered = self._api_call_scope_accounts().filtered(
                lambda account: account.api_connection_status in ('auth_failed', 'disconnected')
            )
            recovered.write({
                'api_connection_status': 'connected',
                'api_last_checked': now,
                'status_error_code': False,
                'status_error_message': False,
            })
        account_id = self.env.context.get('akahu_account_id')
        accounts = self.env['akahu.account'].sudo().browse(account_id).exists() if account_id else self.env['akahu.account'].sudo().browse()
        accounts = accounts.filtered(lambda account: account.credential_id.id == self.id)
        if accounts:
            accounts.write({
                'api_connection_status': 'connected',
                'api_last_checked': now,
                'status_error_code': False,
                'status_error_message': False,
            })

    def _handle_api_http_error(self, response, path=None, method=None):
        """Classify documented Akahu HTTP responses without changing bank status."""
        self.ensure_one()
        code = response.status_code
        if code == 401:
            self._mark_api_connection_failure(
                'auth_failed', code,
                _('Akahu could not authenticate the request (HTTP 401). Check the User Access Token and App ID.'),
            )
            return AkahuAPIError(_(
                'Akahu authentication failed (HTTP 401). The User Access Token may be expired or revoked. '
                'Reconnect Akahu. Bank account status was preserved.'
            ))
        if code == 403:
            self._mark_api_connection_failure(
                'auth_failed', code,
                _('Akahu denied the request (HTTP 403). Check App ID header, permissions and required scopes.'),
            )
            return AkahuAPIError(_(
                'Akahu authorization failed (HTTP 403). Check App ID, permissions and required scopes. '
                'Bank account status was preserved.'
            ))
        if code == 404:
            self._mark_api_connection_failure(
                'unknown', code, _('Akahu resource returned HTTP 404; bank account status was not verified.'),
            )
            return AkahuAPIError(_('Akahu resource not found (HTTP 404). Bank account status was preserved.'))
        if code == 429:
            self._mark_api_connection_failure('unknown', code, _('Akahu rate limit reached (HTTP 429); status not verified.'))
            return False
        if code >= 500:
            self._mark_api_connection_failure(
                'unknown', code, _('Akahu service error (HTTP %s); account status was not verified.') % code,
            )
            return AkahuAPIError(_('Akahu service error (HTTP %s). Account status was preserved; retry later.') % code)
        if code >= 400:
            self._mark_api_connection_failure('error', code, _('Akahu API error HTTP %s; status not verified.') % code)
            return AkahuAPIError(_('Akahu API error (HTTP %s). Bank account status was preserved.') % code)
        return False

    def _record_api_transport_failure(self, message):
        self._mark_api_connection_failure('unknown', False, message)

    def _set_known_akahu_user_id(self, user_id):
        self.ensure_one()
        if not user_id:
            self.env['ir.config_parameter'].sudo().set_param(
                'akahu.credential.%s.user_id' % self.id,
                '',
            )
            return
        self.env['ir.config_parameter'].sudo().set_param(
            'akahu.credential.%s.user_id' % self.id,
            str(user_id),
        )

    def _get_known_akahu_user_id(self):
        self.ensure_one()
        return self.env['ir.config_parameter'].sudo().get_param(
            'akahu.credential.%s.user_id' % self.id,
            False,
        )

    def _fetch_akahu_current_user(self, user_token_plain):
        self.ensure_one()
        for path in ('/me', '/user', '/users/me'):
            try:
                # Identity probing is optional and may use a pending OAuth
                # token. Its errors must not overwrite live connection state.
                data = self.with_context(akahu_token_scope='pending')._api_get(user_token_plain, path)
            except Exception:
                continue
            if isinstance(data, dict):
                if data.get('user'):
                    return data.get('user')
                if data.get('_id') or data.get('id'):
                    return data
                if data.get('items'):
                    item = data.get('items', [None])[0]
                    if isinstance(item, dict):
                        return item
        return {}

    def _revoke_user_token(self, user_token_plain):
        self.ensure_one()
        try:
            resp = requests.delete(
                '%s/token' % AKAHU_BASE_URL,
                headers=self._get_headers(user_token_plain),
                timeout=30,
            )
        except requests.exceptions.RequestException:
            _logger.warning('Akahu revoke failed due to a network error for credential_id=%s', self.id)
            return False

        if resp.status_code in (200, 202, 204, 404):
            return True
        _logger.warning(
            'Akahu revoke returned HTTP %s for credential_id=%s',
            resp.status_code,
            self.id,
        )
        return False

    def _check_akahu_user_identity(self, user_token_plain, user_payload=None):
        self.ensure_one()
        payload = user_payload or self._fetch_akahu_current_user(user_token_plain)
        if not isinstance(payload, dict):
            return
        current_user_id = payload.get('_id') or payload.get('id') or payload.get('user_id')
        if not current_user_id:
            return
        stored_user_id = self._get_known_akahu_user_id()
        if stored_user_id and str(stored_user_id) != str(current_user_id):
            old_token = False
            try:
                old_token = self._get_user_access_token()
            except Exception:
                old_token = False
            if old_token and old_token != user_token_plain:
                try:
                    self._revoke_user_token(old_token)
                except Exception:
                    _logger.warning(
                        'Akahu token revocation failed during identity change for credential_id=%s',
                        self.id,
                    )
            self._invalidate_user_access(_(
                'Akahu user identity changed. The prior access was revoked automatically. Reconnect to resume sync.'
            ))
            raise UserError(_(
                'Akahu user identity changed. Please reconnect the integration using the same Akahu account.'
            ))
        self._set_known_akahu_user_id(current_user_id)

    def _build_oauth_authorization_url(self, state, redirect_uri=None):
        self.ensure_one()
        app_token = self._get_app_token()
        app_secret = self._get_app_secret()
        redirect_uri = redirect_uri or self._get_oauth_redirect_uri()
        if not app_token:
            raise ValidationError(_('App Token is required before connecting Akahu.'))
        if not app_secret:
            raise ValidationError(_('App Secret is required before connecting Akahu.'))

        params = {
            'response_type': 'code',
            'client_id': app_token,
            'redirect_uri': redirect_uri,
            'scope': 'ENDURING_CONSENT',
            'state': state,
        }
        login_hint = self._get_current_login_hint()
        if login_hint:
            params['login_hint'] = login_hint
        return 'https://oauth.akahu.nz?%s' % urlencode(params)

    def _exchange_oauth_code(self, authorization_code, redirect_uri=None):
        self.ensure_one()
        if not authorization_code:
            raise ValidationError(_('Missing Akahu authorization code.'))

        redirect_uri = redirect_uri or self._get_oauth_redirect_uri()
        app_secret = self._get_app_secret()
        if not app_secret:
            self._mark_api_connection_failure('auth_failed', False, _('Akahu App Secret is missing.'))
            raise ValidationError(_('App Secret is required before exchanging the code.'))

        payload = {
            'grant_type': 'authorization_code',
            'code': authorization_code,
            'redirect_uri': redirect_uri,
            'client_id': self._get_app_token(),
            'client_secret': app_secret,
        }
        try:
            resp = requests.post(
                'https://api.akahu.io/v1/token',
                data=payload,
                timeout=30,
            )
        except requests.exceptions.RequestException:
            self._mark_api_connection_failure('unknown', False, _('Akahu OAuth token exchange network error.'))
            raise UserError(_('Akahu OAuth token exchange failed due to a network error. Retry later.'))

        if resp.status_code >= 400:
            status = 'auth_failed' if resp.status_code in (400, 401, 403) else 'unknown' if resp.status_code >= 500 else 'error'
            self._mark_api_connection_failure(
                status,
                resp.status_code,
                _('Akahu OAuth token exchange failed (HTTP %s).') % resp.status_code,
            )
            raise UserError(_(
                'Akahu OAuth token exchange failed (HTTP %s). Check the App ID, App Secret and OAuth configuration.'
            ) % resp.status_code)

        try:
            data = resp.json()
        except ValueError:
            raise UserError(_('Akahu token exchange returned a non-JSON response.'))

        access_token = data.get('access_token') or data.get('token') or data.get('user_token')
        if not access_token:
            raise UserError(_('Akahu token exchange did not return a user access token.'))

        # Prefer identity from token exchange payload when available. This
        # guarantees user-switch detection even if /me-style endpoints are
        # unavailable or transiently failing.
        payload_user = data.get('user')
        user_payload = None
        if isinstance(payload_user, dict):
            user_payload = payload_user
        elif isinstance(payload_user, str) and payload_user:
            user_payload = {'user_id': payload_user}
        else:
            for key in ('_id', 'id', 'user_id'):
                if data.get(key):
                    user_payload = {key: data.get(key)}
                    break

        self._check_akahu_user_identity(access_token, user_payload=user_payload)
        return access_token

    def _fetch_oauth_accounts(self, user_access_token):
        self.ensure_one()
        # A newly exchanged token must not change existing credential status
        # until the OAuth flow has actually accepted it.
        data = self.with_context(akahu_token_scope='pending')._api_get(user_access_token, '/accounts')
        return data.get('items', [])

    # -------------------------------------------------------------------------
    # API HELPERS
    # -------------------------------------------------------------------------

    def _get_headers(self, user_token_plain):
        """
        Build the required Akahu headers.
        Accepts the already-decrypted user_token string.
        """
        self.ensure_one()
        if not user_token_plain:
            self._mark_api_connection_failure('disconnected', False, _('No User Access Token is configured. Reconnect Akahu.'))
            raise AkahuAPIError(_('Akahu is disconnected. Reconnect Akahu before making further requests.'))
        app_token = self._get_app_token()
        if not app_token or not app_token.startswith('app_token_'):
            self._mark_api_connection_failure('auth_failed', False, _('Akahu App ID is missing or invalid.'))
            raise AkahuAPIError(_('Akahu App ID is missing or invalid. Bank account status was preserved.'))
        return {
            'Authorization': 'Bearer %s' % user_token_plain,
            'X-Akahu-Id': app_token,
            'Content-Type': 'application/json',
        }

    def _api_request(self, user_token_plain, path, method='GET', params=None, json_body=None):
        """
        Generic Akahu API request helper with shared auth/retry/error handling.
        Returns parsed JSON response (or {'success': True} for empty 2xx responses).
        """
        self.ensure_one()
        url = '%s%s' % (AKAHU_BASE_URL, path)
        method = (method or 'GET').upper()

        for attempt in range(_MAX_RETRIES):
            try:
                resp = requests.request(
                    method,
                    url,
                    headers=self._get_headers(user_token_plain),
                    params=params or {},
                    json=json_body,
                    timeout=30,
                )
            except requests.exceptions.RequestException:
                self._record_api_transport_failure(_('Akahu network error or timeout; status was not verified.'))
                raise AkahuAPIError(_('Akahu network error or timeout. Bank account status was preserved; retry later.'))

            api_error = self._handle_api_http_error(resp, path, method=method)

            if resp.status_code == 429:
                try:
                    retry_after = max(0, min(30, int(resp.headers.get('Retry-After', _RETRY_BACKOFF[attempt]))))
                except (TypeError, ValueError):
                    retry_after = _RETRY_BACKOFF[attempt]
                _logger.warning(
                    'Akahu API rate-limited (429) on %s %s. '
                    'Waiting %ds before retry %d/%d.',
                    sanitize_log_value(method),
                    sanitize_log_value(path),
                    sanitize_log_value(retry_after),
                    sanitize_log_value(attempt + 1),
                    sanitize_log_value(_MAX_RETRIES),
                )
                time.sleep(retry_after)
                continue
            if api_error:
                raise api_error

            if not resp.text:
                self._mark_api_connection_success()
                return {'success': True}

            try:
                data = resp.json()
            except ValueError:
                self._mark_api_connection_failure('error', resp.status_code, _('Akahu returned a non-JSON success response.'))
                raise AkahuAPIError(_('Akahu API returned a non-JSON success response.'))

            if not isinstance(data, dict) or not data.get('success'):
                self._mark_api_connection_failure('error', resp.status_code, _('Akahu returned success=false.'))
                raise AkahuAPIError(_('Akahu returned success=false. Check the server logs for details.'))
            self._mark_api_connection_success()
            return data

        self._mark_api_connection_failure('unknown', 429, _('Akahu rate limit persisted after retries; status was not verified.'))
        raise AkahuAPIError(_(
            'Akahu API rate limit exceeded for %s %s after %d retries. '
            'The operation will be retried later.'
        ) % (method, path, _MAX_RETRIES))

    def _api_get(self, user_token_plain, path, params=None):
        """
        Generic GET against the Akahu API.
        Raises UserError on non-2xx responses.

        SEC-04 FIX: Raw API error bodies are sanitised before being surfaced
        to the UI — only a safe prefix is shown, and any token-like strings
        are stripped so credentials cannot leak through error messages.

        RISK-01 FIX: Retries up to _MAX_RETRIES times on HTTP 429 with
        exponential backoff.
        """
        self.ensure_one()
        url = '%s%s' % (AKAHU_BASE_URL, path)

        for attempt in range(_MAX_RETRIES):
            try:
                resp = requests.get(
                    url,
                    headers=self._get_headers(user_token_plain),
                    params=params or {},
                    timeout=30,
                )
            except requests.exceptions.RequestException:
                self._record_api_transport_failure(_('Akahu network error or timeout; status was not verified.'))
                raise AkahuAPIError(_('Akahu network error or timeout. Bank account status was preserved; retry later.'))

            api_error = self._handle_api_http_error(resp, path, method='GET')

            if resp.status_code == 429:
                try:
                    retry_after = max(0, min(30, int(resp.headers.get('Retry-After', _RETRY_BACKOFF[attempt]))))
                except (TypeError, ValueError):
                    retry_after = _RETRY_BACKOFF[attempt]
                _logger.warning(
                    'Akahu API rate-limited (429) on %s. '
                    'Waiting %ds before retry %d/%d.',
                    sanitize_log_value(path),
                    sanitize_log_value(retry_after),
                    sanitize_log_value(attempt + 1),
                    sanitize_log_value(_MAX_RETRIES),
                )
                time.sleep(retry_after)
                continue
            if api_error:
                raise api_error

            try:
                data = resp.json()
            except ValueError:
                self._mark_api_connection_failure('error', resp.status_code, _('Akahu returned a non-JSON success response.'))
                raise AkahuAPIError(_('Akahu API returned a non-JSON success response.'))
            if not isinstance(data, dict) or not data.get('success'):
                self._mark_api_connection_failure('error', resp.status_code, _('Akahu returned success=false.'))
                raise AkahuAPIError(_('Akahu returned success=false. Check the server logs for details.'))
            self._mark_api_connection_success()
            return data

        self._mark_api_connection_failure('unknown', 429, _('Akahu rate limit persisted after retries; status was not verified.'))
        raise AkahuAPIError(_(
            'Akahu API rate limit exceeded for %s after %d retries. '
            'The sync run will be retried on the next cron schedule.'
        ) % (path, _MAX_RETRIES))

    # -------------------------------------------------------------------------
    # TEST CONNECTION
    # -------------------------------------------------------------------------

    def action_test_connection(self):
        """
        Validate credentials against Akahu using app token + user access token.
        This test does not depend on bank account records.
        """
        # METHOD GUARD: Raises AccessError if the RPC caller is not an Accounting Manager.
        # This prevents unprivileged internal users from invoking this method directly
        # via XML-RPC or JSON-RPC, which bypasses the UI but not the ORM method layer.
        if not self.env.user.has_group('account.group_account_manager'):
            from odoo.exceptions import AccessError
            raise AccessError(_('This action is restricted to Accounting Managers.'))

        self.ensure_one()
        try:
            plain_token = self._get_app_token()
            user_token = self._get_user_access_token()
            if not plain_token:
                raise ValidationError(_('App Token is required.'))
            if not user_token:
                message = self.error_message or _('User Access Token is missing. Connect Akahu via OAuth to resume sync.')
                self._mark_api_connection_failure('disconnected', False, message)
                raise AkahuAPIError(message)
            if not plain_token.startswith('app_token_'):
                raise ValidationError(_('App Token must start with "app_token_"'))

            data = self._api_get(user_token, '/accounts')
            self._check_akahu_user_identity(user_token)
            # Identity discovery can encounter a 401 and invalidate access.
            # Never overwrite that state with Connected afterwards.
            if not self._get_user_access_token():
                raise AkahuAPIError(self.error_message or _('Akahu is disconnected. Reconnect to resume sync.'))
            count = len(data.get('items', []))
            message = _('Connected! Found %d account(s) on Akahu.') % count
            notif_type = 'success'
            status = 'ok'

            self.write({
                'connection_status': status,
                'last_tested': fields.Datetime.now(),
                'error_message': False,
            })
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Connection Successful'),
                    'message': message,
                    'type': notif_type,
                }
            }
        except (AkahuAPIError, ValidationError) as e:
            # VNZ-19 FIX: this write bypassed _redact_secret() entirely,
            # unlike the _api_get() error path above — a raw exception
            # string (which can echo back request/response content) was
            # stored as-is. Apply the same redaction helper for consistency.
            safe_message = _redact_secret(str(e)[:256])
            state = self.connection_status
            if state not in ('auth_failed', 'disconnected', 'unknown', 'error'):
                state = 'auth_failed' if isinstance(e, ValidationError) else 'error'
            if isinstance(e, ValidationError):
                self._mark_api_connection_failure(state, False, safe_message)
            self.write({
                'connection_status': state,
                'last_tested': fields.Datetime.now(),
                'error_message': safe_message,
            })
            # A raised RPC exception rolls back the invalidation and these
            # writes. Return normally so Odoo commits the disconnected state.
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Akahu Connection Failed'),
                    'message': self.error_message,
                    'type': 'danger',
                    'sticky': True,
                    'next': {'type': 'ir.actions.client', 'tag': 'reload'},
                },
            }
