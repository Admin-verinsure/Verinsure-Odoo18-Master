# Akahu transaction import identity — 18.0.1.8.5

## Confirmed code findings

The flow is `akahu.credential._api_get()` -> `akahu.sync.engine.sync_account()`
-> `_create_statement_line_with_identity()` -> `_create_statement_lines()`
-> `_map_transaction_to_statement_line()` -> Odoo statement-line creation.

The API's `items` transaction dictionaries are passed through without a separate
ID normalizer. The mapper used `_id` to build `unique_import_id = akahu-{_id}`
but omitted `akahu_transaction_id`, account/connection metadata, and fingerprint.
The registry separately stored the ID, so new statement lines could have NULL
IDs despite a populated registry. This is a mapping omission, not evidence of
an Akahu response schema change.

Legacy exact matching searched the registry or an `akahu-` prefixed import ID.
It did not directly check populated `account.bank.statement.line.akahu_transaction_id`
when the registry entry was absent and the legacy import ID differed or was NULL.
The fingerprint fallback excluded legacy lines with populated Akahu IDs.

The importer does not hash IDs or include OAuth tokens in the import key. A
different generated import key means a different incoming `_id` (or an older
importer's different key convention). The production API payloads and database
are unavailable locally, so the precise identity relationship of the reported
145 date/amount/reference matches has not been independently verified.

## Fix and scope

- New lines store the actual nonempty string `_id`, Akahu account/connection IDs,
  explicit migration lineage, and fingerprint during creation.
- Exact matching checks registry, explicit ID and legacy import keys, and
  stops on conflicts rather than choosing an arbitrary statement line.
- Legacy import keys remain supported; new keys include the source-account ID.
- Akahu documents settled transaction `_id` as a unique identifier for a
  transaction in the Akahu system; payloads also require `_account` and include
  `_connection`. The primary key is the globally unique Akahu `_id`. The stable
  Odoo `akahu.account` relation remains source provenance and is checked for
  mismatches, not part of the global ID key. Tokens and remote account/connection
  IDs are metadata/aliases that can change after reauthorization.
- Card routing changes the destination journal only. New statement lines retain
  `akahu_source_account_id`; source ownership is checked separately from global
  transaction uniqueness. Different transactions from
  different source accounts can route to one card journal. A repeated global ID
  under another source account is surfaced as a conflict, not imported/skipped.
- Akahu `_migrated` lineage can associate a new ID with an existing line, including
  older lines not yet in the identity registry. Old statement lines are not rewritten.
- Fingerprints remain available for forensic review, but never independently
  suppress a transaction with a distinct or unproven ID. Legitimate transactions
  with identical payment details and different IDs remain importable.
- A missing, blank, whitespace-only, or non-string `_id` rejects the page before
  creation and before that page's checkpoint advances. No invented ID is used.
- PostgreSQL advisory locking is per stable source account, with a separate
  lock for writes to a shared destination journal. Both are transaction-scoped
  and remain held until database commit or rollback. Statement-line and
  registry SQL uniqueness use the globally unique `akahu_transaction_id`;
  namespaced `unique_import_id` values also include the stable source row ID.
  Late uniqueness collisions are treated as skips or failures, never success.
- Registry registration is isolated with an ORM savepoint; non-uniqueness
  failures are not silently swallowed. Atomic creation rolls back if registry
  association fails. Orphan registry rows are reattached to the recreated line
  instead of causing silent transaction loss.
- Logs record received page counts, missing IDs, exact/lineage skips, creations,
  account/connection context, and atomic failures. No token or full payload is logged.

## Safe deployment

1. Use a disposable Odoo 18 database or a controlled staging copy first. Do not
   run the tests against live bank credentials or production accounting data.
2. Deploy this addon and upgrade `nz_bank_reconciliation` to `18.0.1.8.5` with the
   server's usual Odoo configuration and complete addon paths.
3. The pre-migration hook performs read-only conflict checks first and stops on
  conflicting explicit/import IDs, duplicate global IDs, or multiple possible
  account aliases. Historical records with no provable source remain unresolved
  instead of blocking the upgrade. Only after checks pass
  does it remove obsolete .8.3 journal-scoped constraints. Post-migration links
  registry rows only when a stored remote account ID or linked statement line
  uniquely identifies the stable source. Accounting rows are not updated. If a
  later sync encounters an unresolved transaction ID or legacy import key, it
  stops that sync for manual review without advancing the failing checkpoint;
  it does not guess the source or silently import or suppress the transaction.
4. Confirm the new uniqueness constraint was installed before enabling scheduled
   sync. Restart Odoo workers so they all load the updated importer.
5. Run the tests with Odoo's runner, selecting:
   `/nz_bank_reconciliation:TestAkahuTransactionImportIdentity`
   and the updated `TestPatch4IdentityResolver` and
   `TestPatch4Phase3BSyncIntegration` classes. Use `--test-enable`,
   `--stop-after-init`, and a disposable database with the addon installed/upgraded.
6. In staging, sync one controlled account, re-fetch the same IDs, rotate OAuth
   credentials, reconnect, and re-fetch historical transactions. Verify counts,
   ID fields, skip logs, and unchanged original accounting/reconciliation links.

If Akahu replaces IDs without returning explicit migration lineage, payment
detail similarity cannot establish identity safely. Such records require review
or verified lineage from Akahu; the integration must not guess or auto-merge.

## Validation performed locally

- All addon Python files parse successfully; `git diff --check` passes.
- A standalone preflight-control check with a simulated cursor confirmed a
  cross-line conflict stops before schema DDL. It did not execute SQL against
  PostgreSQL and is not a substitute for an Odoo migration test.
- Added Odoo regression tests for import/replay/token rotation/reconnection,
  historical re-fetch, distinct IDs, same-page repetition, three legacy ID
  representations, legacy lineage, invalid IDs, SQL uniqueness, bank scope,
  two-source same-card-journal routing, global ID reuse conflict, different source locks,
  same-source SQL protection across destination journals, conflicting explicit
  and legacy keys, read-only preflight abort, atomic failure, and orphan registry.
- Updated old fingerprint/legacy-claim tests to require review instead of
  metadata-only suppression. Their transaction-only mocks now isolate the
  separately tested live account-status endpoint.
- Odoo tests could not execute locally: collection fails because `odoo` is not
  installed in this Python environment. PostgreSQL constraint/concurrency and
  full accounting/reconciliation behavior require the Odoo staging test run.

No production database connections, deletion, or accounting-record modifications
were performed during development. Existing amount/reference/date/currency,
journal-routing, posting, OAuth and reconciliation code paths were not changed.
Posted unreconciled statement lines without a statement link are not by themselves
proof of a duplicate or an ID mapping failure.