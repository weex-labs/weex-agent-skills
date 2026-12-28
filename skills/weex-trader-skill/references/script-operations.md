# Script Operations

Use this reference only when direct local script execution, dependency setup, or repo maintenance is needed instead of the normal natural-language skill flow.

## Python Prerequisites

Profile, vault, private-trading, and API-definition regeneration commands require the hashed dependencies in [requirements.lock](../requirements.lock).

```bash
# Windows
py -3 -m pip install --require-hashes -r requirements.lock

# macOS / Linux
python3 -m pip install --require-hashes -r requirements.lock
```

Before private contract or spot commands, run `scripts/weex_agent_state.py --command skill.preflight ...` and inspect `runtime.host.requirements_ready`, `runtime.host.missing_modules`, `runtime.env_validation`, and MCP readiness. The private MCP-backed CLIs stop immediately when those checks fail instead of waiting until profile or order execution.

One-command runtime setup:

```bash
# Windows
py -3 scripts/weex_runtime_setup.py --pretty

# macOS / Linux
python3 scripts/weex_runtime_setup.py --pretty
```

This helper installs `requirements.lock` with hash verification, attempts `ensurepip` if `pip` is missing, and refreshes `agent-init.json` / `agent-runtime.json`. Full setup succeeds only when it also verifies the pinned MCP package and contract. It installs the verified wheel when the release bundles it beside `requirements.lock`.

Private contract and spot CLIs also auto-attempt this helper when the current interpreter is missing required Python dependencies. With `--dry-run`, they read the saved route metadata without installing anything, accessing Vault, sending a WEEX request, or refreshing agent records. Invalid runtime overrides such as a bad `WEEX_API_TIMEOUT` value still stop immediately.

Command launcher policy:

- Windows: use `py -3`
- macOS / Linux: use `python3`
- GUI profile management also needs `tkinter`
- On macOS and Windows tool-managed shells, use `scripts/weex_gui_launcher.py` for detached GUI launch after the managed GUI runtime is ready; the launcher verifies the managed runtime and uses it for the child process

## Managed GUI Runtime

On Windows and macOS, the GUI entrypoints must use an explicitly prepared managed Python runtime even when the current interpreter can initialize Tk and has GUI-side dependencies. They do not download or install that runtime implicitly. If an AI assistant sees `explicit_setup_required`, it should explain the pinned uv/Python setup plus checksum/hash verification, ask whether it should install the runtime, and run the `ensure --accept-managed-runtime --pretty` command only after clear confirmation.

Manual repair commands:

```bash
# Windows users: replace python3 with py -3
python3 scripts/weex_gui_bootstrap.py probe --pretty
python3 scripts/weex_gui_bootstrap.py ensure --accept-managed-runtime --pretty
python3 scripts/weex_doctor.py gui
```

Notes:

- the bootstrap stores a user-local runtime under the WEEX config directory such as `~/.weex-trader-skill/gui-runtime`
- explicit `ensure --accept-managed-runtime` downloads a pinned uv installer, verifies its SHA256, provisions a managed CPython 3.12.13 virtual environment, and installs `requirements.lock` with hash verification
- user-facing AI flows should offer to perform this command after confirmation instead of requiring non-technical users to copy and run it themselves
- the profile and vault GUI entrypoints will automatically re-launch themselves inside that managed runtime when they are started directly from a non-managed interpreter
- this managed bootstrap is for the Windows/macOS GUI flows; terminal/private MCP-backed commands still run on the interpreter you launched and therefore still need their own preflight/runtime checks
- the profile and vault GUI entrypoints also auto-detach when they are started from a non-interactive/tool-managed shell on macOS or Windows
- explicit detached launch uses a transient `.app` wrapper on macOS and prefers `pythonw.exe` or another hidden background process on Windows
- detached-launch records and logs are stored under `~/.weex-trader-skill/gui-launchers`; the launcher keeps only recent records and trims each `.log` file to 256 KiB
- `scripts/weex_agent_state.py --command skill.preflight ...` only reports when explicit managed-runtime setup is required; it does not download or install runtime files
- use `WEEX_GUI_RUNTIME_DISABLE=1` only when you explicitly want to suppress the bootstrap path
- use `WEEX_GUI_FORCE_FOREGROUND=1` only when you explicitly want the GUI to stay attached to the current shell, which can reintroduce a Terminal/cmd window

Detached GUI launch examples:

```bash
# Windows users: replace python3 with py -3
python3 scripts/weex_gui_launcher.py profile-manager --language zh --pretty
python3 scripts/weex_gui_launcher.py vault-manager --language zh --requested-action setup --pretty
```

Vault `--requested-action` values:

- `setup`: open the vault UI focused on initialization; if the vault is currently uninitialized, the window immediately starts the passphrase flow
- `unlock`: open the vault UI focused on unlocking; if the vault is currently locked, the window immediately starts the passphrase flow
- `status`: open the vault UI focused on reviewing the current state only; it does not unlock or lock by itself
- `lock`: open the vault UI focused on the lock workflow; it does not lock by itself until the user presses the button in the window

Windows/macOS vault command routing:

- `python3 scripts/weex_vault.py` with no subcommand opens the vault UI
- bare `setup` and bare `unlock` also open the vault UI by default
- `status`, `lock`, `mode`, `change-password`, and any command that includes extra CLI flags stay in the terminal unless you explicitly use `scripts/weex_gui_launcher.py vault-manager ...`
- use `--cli` when you explicitly want the terminal flow for `setup` or `unlock` on Windows/macOS

## Command Context

Run the shell commands below from the skill root.

If you stay outside the skill root, prefix repo-relative paths with the full skill path. For example:

```text
py -3 E:\path\to\weex-trader-skill\scripts\weex_spot_api.py --help
python3 /path/to/weex-trader-skill/scripts/weex_spot_api.py --help
```

The examples below are written as single-line commands so they can be pasted into PowerShell, bash, or zsh without changing the line continuation style.

## Quick Start

Public market data works without any API credentials:

```bash
# Windows users: replace python3 with py -3
python3 scripts/weex_contract_api.py ticker --symbol BTCUSDT --pretty
python3 scripts/weex_spot_api.py ticker --symbol BTCUSDT --pretty
```

List bundled endpoints:

```bash
# Windows users: replace python3 with py -3
python3 scripts/weex_contract_api.py list-endpoints --pretty
python3 scripts/weex_spot_api.py list-endpoints --pretty
```

List only the official simulated futures endpoints:

```bash
# Windows users: replace python3 with py -3
python3 scripts/weex_contract_api.py list-endpoints --group sim --pretty
```

To read Spot account capabilities, select the saved profile for the intended real-trading environment. This signed read requires an API key with Account Details permission:

```bash
# Windows users: replace python3 with py -3
python3 scripts/weex_spot_api.py --profile main call --endpoint spot.account.get_account_balance --pretty
```

Read `data.canTrade`, `data.canDeposit`, and `data.canWithdraw` when present. Treat missing flags as unknown. These flags describe account capabilities; they do not establish API key write permissions. Use `account.get_account_config` for Futures.

## Funding and Wallet

With a saved profile and an API key with Account Details permission, query the Funding account. Omit `--coin` to return all assets available from the endpoint. Amounts are decimal strings in each asset's units.

```bash
python3 scripts/weex_spot_api.py --profile main funding-balances --coin USDT --pretty
```

A Wallet transfer uses the same saved profile's signed account and requires the key's Transfer permission. Set `WEEX_WALLET_ENABLED=true` in the process environment for both preview and confirmation. Wallet is independent of order trading and is available for real funds only. Source and destination must differ; use `FUNDING`, `SPOT`, or `UNIMARGIN` (Futures). The preview shows the exact bound transfer terms and business ID.

```bash
python3 scripts/weex_spot_api.py --profile main preview-wallet-transfer --from-account-type FUNDING --to-account-type SPOT --coin USDT --amount 1.25 --pretty
python3 scripts/weex_trade_guard.py confirm-mutation --intent-id '<intent_id>' --risk-signature '<risk_signature>' --trading-mode live --confirm-live --pretty
```

Preview does not send a transfer. Confirm after the user explicitly accepts those terms. Use `reconcile-intent` on uncertainty: Wallet requires manual review, with no automatic resend or inference from a balance change. The same manual intent slot and audit rules apply.

## Trading Commands

For two-stage mutations, configure a different API route on the saved profile
before preparing the mutation. A per-command `--base-url` matching the active
profile route is accepted. An explicit `:443` and an omitted HTTPS port match
for this comparison; Trader keeps the saved route for preparation, confirmation,
and transport. Supported HTTPS origin overrides remain available for reads and
`--dry-run`. A saved API URL with a path prefix is unsupported. If
`scripts/weex_doctor.py mcp` reports `configure_profile_origin`, verify the intended
route before updating the profile to its approved HTTPS origin. Trader does not
rewrite the saved route. If a saved intent no longer matches its route, resolve
any uncertain outcome before preparing another write.

Prepare a representative futures order:

```bash
# Windows users: replace python3 with py -3
python3 scripts/weex_contract_api.py --profile main place-order --symbol ETHUSDT --side SELL --position-side SHORT --type LIMIT --quantity 0.001 --price 10000 --time-in-force GTC --pretty
```

Show the user the environment, `mutation_preview.risk`, and any `dynamic_scope_notice` from the prepare output. For ordinary orders, include the effective time in force and attached TP/SL conditions when present in `mutation_preview.summary.order`. For standalone TP/SL, show the bound trigger source and threshold, execution mode and any limit price, and the quantity or target order from `mutation_preview.summary.tp_sl`. On modification, omitted execution price and trigger source take the upstream defaults (market execution and contract price). After the user explicitly confirms, submit the same saved intent and risk signature:

```bash
python3 scripts/weex_trade_guard.py confirm-mutation --intent-id '<intent_id>' --risk-signature '<risk_signature>' --trading-mode live --confirm-live --pretty
```

Current contract constraints from the official endpoint pages:

- LIMIT orders support `GTC`, `IOC`, `FOK`, and `POST_ONLY` as `timeInForce` values.
- `transaction.place_orders_batch` accepts at most 5 orders in one request.
- `account.update_leverage_trade` requires at least one of `crossLeverage`, `isolatedLongLeverage`, or `isolatedShortLeverage`.
- `market.get_funding_rate_history` accepts a maximum start/end span of 7 days.
- `transaction.get_trade_details` defaults to the latest 7 days when both timestamps are omitted, accepts at most 7 days per request, and supports only trades from the past 365 days.
- For `transaction.place_tp_sl_order`, `quantity` set to `0` or omitted means TP/SL for the full position; omit `executePrice` or set it to `0` for market execution. A limit execution price requires a positive quantity and a regular API key. State the full-position effect in the confirmation and never switch a limit request to market without the user's agreement.

Full-position TP/SL preview using the explicit `0` form:

```bash
# Windows users: replace python3 with py -3
python3 scripts/weex_trade_guard.py preview-tp-sl --profile main --trading-mode live --tp-sl-json '{"symbol":"BTCUSDT","clientAlgoId":"tp-full-1","planType":"TAKE_PROFIT","triggerPrice":"70500","executePrice":"0","quantity":"0","positionSide":"LONG","triggerPriceType":"MARK_PRICE"}' --language en --pretty
```

After the user confirms the preview, submit the bound intent with `confirm-mutation` as above. The existing `confirm-tp-sl` and `confirm-order` commands remain available for their matching intents.

Prepare a representative simulated futures order:

```bash
# Windows users: replace python3 with py -3
python3 scripts/weex_contract_api.py --profile demo place-order --symbol ETHUSDT --side SELL --position-side SHORT --type LIMIT --quantity 0.001 --price 10000 --time-in-force GTC --trading-mode demo --pretty
```

The [WEEX migration](https://www.weex.com/api-doc/products/futures/changelog.md) retired the production `/capi/v3/sim/*` paths on 2026-10-15. For `--trading-mode demo`, Trader uses the profile's independent **Demo Base URL**. For signed requests, a profile on the default official production routes can leave it empty. A saved or environment-provided custom Contract or Spot route requires explicitly saving the demo origin with `weex_profiles_en.py save --profile demo --demo-base-url https://stg-api-sim.weex.tech` for STG, or `https://api-sim.weex.com` for the official simulator. Use credentials for the selected environment. A per-command `--base-url` cannot replace this saved choice. Older profiles with a standard simulator stored in the contract field keep using that address for demo commands unless the Demo Base URL is edited. The CLI keys remain aliases:

| CLI key | Method and path on either standard simulation origin |
|---|---|
| `sim.account.get_account_balance` | `GET /capi/v3/account/balance` |
| `sim.account.get_all_positions` | `GET /capi/v3/account/position/allPosition` |
| `sim.transaction.get_order_history` | `GET /capi/v3/order/history` |
| `sim.transaction.place_order` | `POST /capi/v3/order` |

These origins use native symbols such as `BTCUSDT` and `ENSUSDT`. A generic `call` uses the request body for the selected profile's route. Confirm a demo intent with `--trading-mode demo --confirm-demo`.

The three demo reads do not require a confirmation flag:

```bash
# Windows users: replace python3 with py -3
python3 scripts/weex_contract_api.py --profile demo call --endpoint sim.account.get_account_balance --trading-mode demo --pretty
python3 scripts/weex_contract_api.py --profile demo call --endpoint sim.account.get_all_positions --trading-mode demo --pretty
python3 scripts/weex_contract_api.py --profile demo call --endpoint sim.transaction.get_order_history --trading-mode demo --query '{"limit":50}' --pretty
```

For allowlisted contract endpoint-key calls, --profile is a global argument; place it before `call`, then use `--endpoint <key>` for the official endpoint key. The client maps that key to a typed MCP tool, uses the generated `request_transport`, and rejects query fields sent in a documented JSON body or body fields sent in a documented query. `USER_DATA` POST endpoints are read-only queries. `TRADE` endpoints prepare a saved intent; pass the matching live or demo confirmation flag to the separate `confirm-mutation` command.

Standard simulated order history supports native symbols and at most 100 rows per page. For legacy test routes, omit `symbol` unless using an accepted legacy filter.

Use `--dry-run` when you need a redacted, zero-network request description. The
CLI maps the legacy endpoint to a typed tool and calls the MCP Core library
descriptor; it does not load Vault credentials, generate a timestamp or
exchange signature, construct a Local service, or send a request:

```bash
# Windows users: replace python3 with py -3
python3 scripts/weex_contract_api.py --profile demo place-order --symbol BTCUSDT --side BUY --position-side LONG --type MARKET --quantity 0.001 --trading-mode demo --dry-run --pretty
```

Prepare a representative spot order:

```bash
# Windows users: replace python3 with py -3
python3 scripts/weex_spot_api.py --profile main place-order --symbol ETHUSDT --side BUY --order-type LIMIT --quantity 0.001 --price 999 --time-in-force GTC --pretty
```

Current convenience wrappers:

- Spot: `ticker`, `place-order`
- Futures: `ticker`, `poll-ticker`, `place-order`, `cancel-order`

For broader spot or futures cancel/query/history flows, use the allowlisted `call` compatibility command with the bundled endpoint catalogs and typed MCP mappings.

For Spot transfer records (`spot.account.transfer_records`), `after` is the lower bound and `before` is the upper bound. Supply Unix milliseconds aligned to whole seconds (multiples of 1000). Trader rejects other values; dry-run describes seconds as strings using the downstream field names.

## Installing the verified MCP wheel

Trader checks whether the installed MCP package matches the version and hashes pinned by the installed Skill. Preflight reports a missing or mismatched package without installing it. An older matching pair does not check for newer releases.

For the current `weex-mcp 0.1.0` candidate, use the source commit and wheel SHA-256 recorded in the [artifact pin](mcp-capability-mapping.json). The version in the filename alone does not identify a matching wheel.

For an unpublished candidate, obtain the matching Skill and verified wheel together. A release bundle places the wheel beside the Trader Skill's `requirements.lock`. From that directory, use the same Python interpreter for setup and the offline check:

```bash
python3 scripts/weex_runtime_setup.py --pretty
python3 scripts/weex_contract_api.py call --endpoint market.get_server_time --dry-run --pretty
```

For a source-only installation, run `python3 -m pip install --require-hashes -r requirements.lock` from the Trader Skill directory, then install the supplied wheel with `python3 scripts/weex_runtime_setup.py --mcp-wheel /absolute/path/to/weex_mcp-WHEEL.whl --pretty`. Rerun full setup or the offline check above to verify the installed pair. Full setup returns an error if the pinned MCP package or contract is missing or mismatched. On Windows use the same `py -3` or virtual-environment interpreter throughout. The MCP install uses only the local wheel, checks the pinned SHA-256, and replaces any existing MCP package in that interpreter. Locked Python dependencies still need an index or a local wheelhouse; for an offline wheelhouse set `PIP_NO_INDEX=1` and `PIP_FIND_LINKS` to its path. Before importing MCP, Trader verifies the installed files against the hashes derived from the wheel.

Trader uses the pinned MCP SDK's `embedded` mode in its own process; Skills do
not need to set `WEEX_MCP_PROFILE`.
`WEEX_MCP_PROFILE=broker_server` does not enable Broker OAuth in Trader or its
Skills. Run a Broker server in a separate Python environment and keep the
Trader interpreter on its verified wheel.

### Recover a manual preview after an upgrade

Use this procedure only when the pinned `embedded` MCP package and manifest pass preflight but manual preview reports `intent_contract_unsupported` or “Manual mutation records do not match the current MCP contract.” An updated wheel or an occupied preview slot alone does not require recovery. Trader cannot migrate mismatched records with `discard-preview` or `reconcile-intent`.

Diagnose read-only first. Archive local records only with the user's authorization for this recovery.

1. Check that no dispatch is in progress before stopping idle old Trader processes. If any Trader or Monitor caller can still write to the shared state directory, or you cannot establish exclusive access, leave the files in place. Use the same Trader launcher and `WEEX_TRADER_SKILL_HOME` (default `~/.weex-trader-skill`) to locate `order-intent.json` and `manual-mutation-intent-audit.jsonl`. Keep their contents private.
2. Validate the files that exist using the identified previous Skill/MCP contract. If that contract or the evidence cannot be verified, stop.
   - If the audit journal exists, validate every entry, including its digest and the recorded intent binding. A valid, previously authorized archive with an unknown outcome stays unknown. If only the journal exists, verify it without creating an active intent.
   - If an active intent exists, check its effective state under the previous contract, including any matching audit entry that supersedes the active file. Proceed only if a matching valid audit entry establishes a terminal outcome or a previously authorized archive, or if the previous contract and available evidence prove the intent never entered dispatch. That proof of no dispatch is required when only the active file exists.
   - For a potentially sent action that still needs checking, query read-only with the original saved account, market, environment, and exact order identity. An exchange read cannot substitute for the required local audit evidence. An expired preview or a missing order on an incomplete query cannot prove that nothing was sent. If a relevant outcome remains unresolved without a valid prior archive, or any evidence is missing, invalid, or conflicting, leave the files in place.
3. Save byte-for-byte copies of the existing files in a dated, owner-only backup directory outside the active paths. Verify the copies and confirm the originals have not changed before removing any file from its active path. Only archive files that exist. If any move fails, keep or restore the originals and leave originally absent files absent. Do not rewrite records or digests, remove lock files, or change profiles, Vault, or automatic strategy state.
4. Report the backup location and retry only the requested preview with the current pinned pair and intended profile and environment. Do not resend an old action or reuse its confirmation. A new submission still requires confirmation of the fresh preview. Replacement monitor tasks and automated strategy authorizations follow their own confirmation flows.

## Aggregation And Trade Guard

Private normalized payloads accept `--trading-mode live|demo`. Demo mode is futures-only. The `sim.*` read aliases use the routes bound to the selected simulation profile. Missing simulated futures equivalents for fills, bills, open orders, conditional orders, and TP/SL state are reported through `partial=true` and `degraded_reasons`; the aggregator does not call live endpoints to fill those gaps.
The aggregator preserves native symbols from standard simulation origins. It normalizes aliases returned by legacy test routes before downstream analysis and monitor matching.

For the first 30-day real trading futures profile window, Trader reads the full order history in contiguous windows of at most seven days, paginates each, and combines the results. A failed window stops profile collection. Other time ranges and demo collection retain their own policies.

```bash
# Windows users: replace python3 with py -3
python3 scripts/weex_trade_data_aggregator.py collect-account-risk --profile demo --market futures --trading-mode demo --symbol BTCUSDT --pretty
python3 scripts/weex_trade_data_aggregator.py collect-order-risk --profile demo --market futures --trading-mode demo --order-json '{"symbol":"BTCUSDT","side":"BUY","position_side":"LONG","order_type":"MARKET","quantity":"0.001"}' --pretty
```

`weex_trade_guard.py` stores the exact MCP PreparedMutation and uses its `prepared_artifact_digest` as the user-facing `risk_signature` alias. Preview first, then confirm with the matching intent ID, digest, and environment flag from the latest preview output. The Skill issues the grant; MCP dispatch alone claims and finalizes it.
Use `--timeout SECONDS` on `confirm-mutation`, `confirm-order`, or `confirm-tp-sl` to set the confirmation request timeout. Repeat the option on confirmation if you also used it for preview. The timeout is a transport setting and does not change the saved intent or its signature.
Manual previews have a fixed maximum confirmation window of 300 seconds. Use `expires_at` from the preview as the actual deadline, which may be earlier. `preview-order` and `preview-tp-sl` accept a saved Profile name or ID in `--profile`. Both accept `--ttl-seconds 300` for CLI compatibility and reject other values.
Private account, order, cancel, TP/SL, and order-query outputs include `user_environment_prefix` whenever the command has environment context. Natural-language summaries must put that prefix on the first line before describing balances, positions, submitted orders, order status, or order history.

```bash
# Windows users: replace python3 with py -3
python3 scripts/weex_trade_guard.py preview-order --profile demo --market futures --trading-mode demo --order-json '{"symbol":"BTCUSDT","side":"BUY","position_side":"LONG","order_type":"MARKET","quantity":"0.001"}' --language en --pretty
python3 scripts/weex_trade_guard.py confirm-mutation --intent-id '<intent_id>' --risk-signature '<risk_signature>' --trading-mode demo --confirm-demo --pretty
python3 scripts/weex_trade_guard.py reconcile-intent --intent-id '<intent_id>' --language en --pretty
```

For live order confirmation, use `--trading-mode live --confirm-live`. A live intent cannot be confirmed with `--confirm-demo`, and a demo intent cannot be confirmed with `--confirm-live`.

If you decide not to proceed, discard the matching unconfirmed preview locally to free the slot:

```bash
python3 scripts/weex_trade_guard.py discard-preview --intent-id '<intent_id>' --risk-signature '<risk_signature>' --pretty
```

This command only accepts an unclaimed preview with no grant. To handle a claimed or uncertain operation, use `reconcile-intent`.

Terminal and resolved outcomes are appended and fsynced to the owner-only audit journal before the single manual slot becomes replaceable. A regular `reconcile-intent` uses the stored MCP template; never pass or invent an outcome, order ID, or evidence. For a single placement with an unknown outcome, `archive_preview` requires a uniquely matching order candidate. For other mutations with unknown outcomes, it requires validated MCP read evidence or a validated reason for manual review. Review the preview against the saved account and trading mode before explicitly confirming local archival:

```bash
python3 scripts/weex_trade_guard.py reconcile-intent --intent-id '<intent_id>' --confirm-archive --archive-digest '<archive_digest>' --pretty
```

Trader reads the evidence again and requires it to match the preview. The private audit journal preserves the `UNRESOLVED` or `MANUAL_REVIEW_REQUIRED` outcome before the slot is released. An archive confirms no exchange outcome and cannot revive the old grant. Do not resend the original action. Missing or changed evidence, failed reads, and audit failures keep the slot blocked.

Original REST intents did not record whether a request started. If one is found, Trader protects the local `order-intent.json` and keeps it for manual review. Stop older Trader processes first. Use the saved profile, mode, symbol and available order identity to check exchange history. Keep the active slot blocked if the outcome cannot be determined. After verifying the outcome, archive the original file privately outside the active slot before creating a new preview.

## Automated Strategy Authorization

A pending request and its authorization bind to the saved profile's current
credential set. After replacing credentials, or when upgrading an older
authorization that has no credential binding, request and confirm a fresh
authorization. Historical records remain readable; an order missing on the
current account does not release quota for an unbound historical usage.

Stored automatic-trading records remain visible locally. To update a record
through exchange reconciliation, its original credential and route must match
the current 0.1.0 gateway binding. If they do not match, review the original
account manually; Trader cannot settle the record using another binding. Replaying the same request with the same authorization
and idempotency key returns its recorded state before checking Vault or
requiring authorization for a new send.


Strategy commands use a saved profile in real trading mode. They do not accept raw API credentials, demo trading, arbitrary state paths, direct database fields, or caller-supplied trusted risk/amount/exchange facts. Put one request object in a local JSON file or send it on stdin with `--input -`. Input is limited to 1 MiB, and duplicate JSON keys and unknown fields are rejected. `grant-authorization`, `submit-auto`, `resolve-auto-usage`, and `enable-auto-trading-after-restore` require `--confirm-live` for their live state transition.

Register a stable strategy identity. Reuse the returned `strategy_id` after a rename or restart; do not reuse it for a copied strategy:

```json
{"profile":"main","strategy_name":"btc-grid"}
```

```bash
python3 scripts/weex_auto_trade.py register-strategy --input @register-strategy.json --pretty
```

Request the complete V1.1 strategy scope. `trade_types` may contain `SPOT`, `FUTURES`, or both. `max_single_amount` constrains the conservative U estimate per leg, not the requested or actual fill amount. `max_total_amount` caps cumulative conservative investment during the validity period. `valid_hours` is required, has no default, and must be greater than zero and no more than `720`; all amount fields are Decimal strings:

```json
{"profile":"main","strategy_id":"<strategy_id>","trade_types":["SPOT"],"symbols":["BTCUSDT"],"all_symbols":false,"max_single_amount":"200","max_total_amount":"2000","valid_hours":"720"}
```

```bash
python3 scripts/weex_auto_trade.py ensure-authorization --input @ensure-authorization.json --pretty
```

Inspect the exact pending request before grant. The response shows the saved profile, masked strategy ID, modules, symbols, conservative per-leg maximum, cumulative quota, projected expiry, confirmation effect, revoke action, and local trust boundary:

```json
{"profile":"main","strategy_id":"<strategy_id>","request_id":"<request_id>"}
```

```bash
python3 scripts/weex_auto_trade.py show-authorization-request --input @show-authorization-request.json --pretty
```

After the user explicitly accepts that complete confirmation, bind the returned request and scope signature exactly:

```json
{"profile":"main","strategy_id":"<strategy_id>","request_id":"<request_id>","scope_signature":"<scope_signature>"}
```

```bash
python3 scripts/weex_auto_trade.py grant-authorization --input @grant-authorization.json --confirm-live --pretty
```

Granting is a local authorization mutation; it does not itself call WEEX. A strategy integrates by invoking `submit-auto` through this JSON CLI, passing the exact `strategy_id`, `authorization_id`, unique idempotency key, official operation key, and complete order legs. The facade constructs saved-profile/Vault clients and official risk, valuation, submission, and reconciliation boundaries internally. Caller-supplied trusted amounts, leverage, authorization status, risk results, exchange facts, and injected submitters are not accepted.

```json
{"profile":"main","strategy_id":"<strategy_id>","authorization_id":"<authorization_id>","idempotency_key":"strategy-order-0001","operation_key":"spot.order.place_order","orders":[{"symbol":"BTCUSDT","side":"BUY","type":"MARKET","quantity":"0.001"}]}
```

```bash
python3 scripts/weex_auto_trade.py submit-auto --input @submit-auto.json --confirm-live --pretty
```

The guard injects opaque client order IDs after all legs pass preflight and quota reservation. Spot quantity must be an exact Decimal multiple of official `stepSize` and remain within `minTradeAmount`/`maxTradeAmount`. Spot BUY checks the matching quote asset's available U value; Spot SELL checks the matching base asset's available quantity. Spot batches check the combined BUY cost and SELL quantity against the lowest available balances observed for their respective assets, without counting proceeds from other legs. Futures valuation uses `quantity * price * max(1, contractVal)` when the official quantity unit cannot be proven uniquely, then applies leverage and the fee estimate. The strategy must not write SQLite, calculate trusted quota with AI output, split a submitted group, retry a submitted request, or bypass manual fallback. Pre-submit failures that require manual confirmation record an exception event without sending an order to WEEX. An inactive authorization, a scope mismatch, or a quota refusal leaves the manual slot untouched; start a manual preview explicitly if you want to proceed. Other eligible fallbacks can prepare a bound local manual preview only when the manual slot is free. A known slot conflict preserves the original reason and adds `manual_preview_deferred`; inspect the pending confirmation before preparing another preview. A result of `REVIEW_REQUIRED` means a request may have reached WEEX; it never produces a manual retry intent.

For Futures orders, the signed pre-submit `account.get_commission_rate` read must match the order's account and symbol. If both API maker and taker rates are valid, quota uses the larger of those two rates. If the read succeeds but either API rate is missing or invalid, quota keeps the existing conservative maximum of available public symbol and signed account rates, calculated separately for maker and taker. A failed read still follows the manual preview and confirmation flow. This is an estimate at submission time; the fee charged at execution can differ. Spot valuation is unchanged.

The automatic operation catalog is limited to `spot.order.place_order`, `spot.order.bulk_order`, `transaction.place_order`, `transaction.place_orders_batch`, `transaction.place_pending_order`, and `transaction.place_tp_sl_order`. Authorization follows the official `SPOT`/`FUTURES` module. Full-position TP/SL (`quantity` `0` or omitted), unproven reduce-only semantics, incomplete risk or valuation facts, product/asset-rule failures, scope/quota failures, state conflicts, and unknown operations return to the normal preview/confirmation path before any WEEX write. Authorizations containing the removed expanded-scope fields are retained for audit after migration but fail with `AUTHORIZATION_SCOPE_REAUTHORIZATION_REQUIRED`; create and explicitly grant a new V1.1 scope instead of editing the database. A leg that is explicitly rejected and proven not created returns `RELEASED` with sanitized `error_code` (maximum 128 characters) and `error_message` (control whitespace normalized, maximum 512 characters); the same fields are stored in its `USAGE_RELEASED` event without the raw response. Error text is display evidence only and does not decide whether release is safe.

Operational inspection and stop commands:

```json
{"profile":"main","strategy_id":"<strategy_id>"}
```

```bash
python3 scripts/weex_auto_trade.py event-list --input @strategy.json --pretty
```

```json
{"profile":"main","strategy_id":"<strategy_id>","authorization_id":"<authorization_id>"}
```

```bash
python3 scripts/weex_auto_trade.py revoke-authorization --input @revoke-authorization.json --pretty
```

`revoke-authorization` blocks new reservations for that strategy and retains its usage, grant, and audit history. `retire-strategy` also revokes its active authorization and prevents new authorization requests for that strategy identity. Neither command cancels, retries, or amends an exchange order.

Accepted conservative quota and exchange fill facts are separate ledgers. `reconcile-auto-order` accepts only the local order identity; the facade resolves its saved profile, module, symbol, client ID, and WEEX order ID, then calls the bundled official read-only order/trade endpoints. It does not accept caller-supplied exchange status, fill, fee, or source fields.

```json
{"profile":"main","strategy_id":"<strategy_id>","auto_trade_order_id":"<auto_trade_order_id>"}
```

```bash
python3 scripts/weex_auto_trade.py reconcile-auto-order --input @reconcile-auto-order.json --pretty
```

Reconciliation records `COMPLETE`, `PARTIAL`, or `UNAVAILABLE` facts but never releases or increases accepted quota. If an archived Spot order returns `-2200` from current order detail, the read-only runtime searches official history orders and requires both the saved WEEX order ID and client order ID to match before reading `myTrades`; incomplete fill coverage or fee-asset evidence remains `PARTIAL`, and any non-unique match remains `UNAVAILABLE` at the facade. No reconciliation fallback calls a trading endpoint.

Public `submit-auto` legs, `event-list` usage payloads, and reconciliation responses keep the per-order conservative amount in `estimated_amount_u`. Authorization-level totals are grouped under `authorization_quota` as `consumed_amount_u`, `reserved_amount_u`, and `remaining_amount_u`; those public surfaces do not expose cumulative `accepted_amount_u` beside a per-order amount. Historical usage events are projected into the same public shape without rewriting their stored audit payload.

Use `event-list` as the durable per-order display source. Each facade call performs an immediate post-commit notification pass by default. A newly accepted submission also launches a detached, credential-free one-shot worker with only the summary notification key, owner-only state path, and UTC window end; it waits for that owner-scoped 60-second window to close, attempts the exact key once, and exits even when no later facade command runs. Exception events remain immediate. Set `WEEX_AUTO_TRADE_NOTIFICATION_MODE=disabled` only for controlled testing or an operator-approved no-notification environment. Worker launch or notification failure never changes the committed order or quota state; a claimed notification is recorded once and never retried.

## Regenerate Definitions

To rebuild local spot and futures REST definitions from the current WEEX V3 docs, including spot tax pages, current Partner rebate raw pages, and contract demo pages:

```bash
# Windows users: replace python3 with py -3
python3 scripts/generate_weex_api_definitions.py --product all
```

## Automatic Authorization Database Migration

```bash
python3 scripts/weex_auto_trade.py migration-status --pretty
```

This command reads the existing database version without creating state. `NOT_INITIALIZED` means there is no existing database; `CURRENT` means no upgrade is needed. If it reports `MIGRATION_REQUIRED`, stop existing automated submissions and notification workers before explicitly running:

```bash
python3 scripts/weex_auto_trade.py migrate-state --pretty
```

Neither command takes request JSON, a saved profile, or a live confirmation flag. Ordinary commands require the current schema and do not upgrade an existing database at startup. Migration retains an owner-only copy of the previous database, validates the upgraded copy, and then switches the active path. Preserve the old copy for rollback evidence; do not overwrite new v6 activity with it.

## Automatic Authorization Database Snapshot And Restore

Status: implemented V1 local operation through the saved-profile JSON facade. Do not manually copy, merge, or replace the database or edit the managed index as a substitute.

Automated-authorization state is currently supported on POSIX hosts only. On Windows, this feature fails closed because V1 does not yet create and verify an owner-only DACL; POSIX mode bits are not accepted as a Windows access-control proof. Other Trader profile, Vault, and REST workflows keep their documented Windows support.

### Snapshot

- The user must trigger each snapshot explicitly.
- The Trader state facade must use SQLite's transaction-consistent backup mechanism.
- The snapshot must be stored only in the Trader-managed owner-only `<config_dir>/snapshots/` directory. Callers select snapshots by Trader-generated `snapshot_id`; V1 must not accept an arbitrary destination path.
- Do not copy only the main SQLite file while WAL is active.
- Validate the supported schema/`user_version`, `integrity_check`, `foreign_key_check`, and business invariants before reporting success.
- The snapshot must not contain API keys, secrets, passphrases, Vault passwords, or raw private-account responses.
- Do not upload snapshots to cloud storage or synchronize them across machines automatically.
- V1 does not provide extra snapshot password encryption, a snapshot password, key storage, password/key rotation, password recovery, or cross-device key recovery. Count-based rotation of managed regular snapshots is defined separately below. Owner-only permissions are access controls, not encryption; do not describe the snapshot as encrypted or unreadable to an attacker who controls the same OS user or local files.

Create a snapshot with the default retention count of 10:

```json
{"profile":"main"}
```

```bash
python3 scripts/weex_auto_trade.py snapshot-state --input @snapshot-state.json --pretty
```

Choose a count from 1 through 100 by adding `"retention_count":3` to the request. The response contains the new immutable `snapshot_id`, its UTC creation time and managed relative path, `retention_status`, actual `retained_count`, warnings, and the complete current list of registered regular snapshots. Keep a returned `snapshot_id` when it may be used for restore; do not infer IDs from filenames or file mtimes.

### Snapshot Retention

- `snapshot-state` accepts an optional JSON `retention_count`. Omitting it uses `10`; only integers from `1` through `100` are valid. Invalid values are rejected without truncating, creating, or deleting files.
- Create the snapshot in a temporary file, complete the SQLite backup and all permission/schema/integrity/foreign-key/business-invariant checks, then atomically publish it. Never overwrite an older snapshot in place.
- Each Trader-managed index record contains exactly six fields: immutable `snapshot_id`, UTC `created_at`, managed `relative_path`, `database_schema_version`, `size_bytes`, and lowercase SHA-256 `sha256`. Size, digest, and the database's actual `user_version` must match before restore. Serialize snapshot creation and order managed regular snapshots by `created_at`, then `snapshot_id`; do not use file mtime or a caller-supplied filename.
- Delete the oldest managed regular snapshots only after the new snapshot is successfully published, until the number of managed regular snapshots is no greater than the requested retention count. A creation, validation, index, disk, or publish failure must delete zero old snapshots; do not delete an old snapshot first to free space.
- If deletion fails after publication, keep the new snapshot and every undeleted older snapshot, return `retention_status=INCOMPLETE` with the actual retained count and warning, and do not roll back the new snapshot, automatically retry deletion, or skip the failed oldest item to delete newer items.
- The active authorization database, its history, preserved pre-migration and pre-restore database evidence, temporary/failed files, and unknown files do not count toward retention and must never be deleted by snapshot rotation.

### Restore

Restore accepts only an immutable ID returned by the facade, never a caller path:

```json
{"profile":"main","snapshot_id":"<snapshot_id>"}
```

```bash
python3 scripts/weex_auto_trade.py restore-state --input @restore-state.json --pretty
```

1. For every syntactically valid restore attempt, enable the kill switch before reading the index or resolving the snapshot ID. Unknown IDs, malformed indexes, unsupported versions, checksum failures, and later restore failures therefore leave automatic trading disabled.
2. Import the selected snapshot into a new temporary database in the active database directory. Do not overwrite the active database in place.
3. Validate owner-only permissions and the supported schema/`user_version`.
4. Run `integrity_check`, `foreign_key_check`, and all authorization business-invariant checks. Verify that every unresolved usage has a locally verifiable original account binding or existing proof that the write was never sent. An unclaimed `ISSUED` grant in a snapshot is insufficient because the active ledger may have dispatched it later.
5. Prepare the restored database so snapshot ACTIVE authorizations cannot resume automatically. They require fresh user authorization.
6. Keep RESERVED and REVIEW_REQUIRED records for recovery. Do not settle them as part of restore.
7. Preserve the current database as isolated rollback and audit evidence. Never merge the two authorization or quota ledgers.
8. Atomically switch the active path only after every validation and restore-safety step succeeds.
9. Keep automatic trading disabled after the switch. A user must create fresh authorizations after the kill-switch timestamp for every strategy that should resume, resolve records that remain RESERVED/REVIEW_REQUIRED after local recovery, and explicitly enable automatic trading before any automatic order can resume. Logically expired or pre-switch ACTIVE rows never satisfy this gate.
10. Never query, retry, cancel, amend, recreate, or otherwise act on exchange orders automatically as part of restore.

`RESTORE_ACCOUNT_BINDING_UNAVAILABLE` means the snapshot has unresolved usage that cannot be handled by the supported recovery path. The response identifies the snapshot, its original schema version, and the number of blocked usage records. The current ledger and snapshot remain in place, and automatic trading remains paused. Choose a recoverable snapshot or inspect the current ledger and the original exchange account before proceeding. Do not resubmit unresolved orders or infer an original binding from the current profile. A snapshot containing only terminal usage can still be restored after migration.

A successful response uses `status=STATE_RESTORED_DISABLED`, reports how many ACTIVE authorizations were revoked, how many pending requests were rejected, how many RESERVED/REVIEW_REQUIRED records remain at restore time, and the owner-only pre-restore evidence path. The persistent `auto-trade/automatic-trading.disabled` file blocks both single-leg and submission-group reservations. Do not delete or edit it manually. A newly created authorization does not clear this latch by itself. Before explicit enable, grant/ensure/list still show the truthful authorization `status=ACTIVE`, but `next_action` is `RESOLVE_AUTO_USAGE_AND_ENABLE_AUTO_TRADING_AFTER_RESTORE` while unresolved usage remains and `ENABLE_AUTO_TRADING_AFTER_RESTORE` after it is cleared. Only successful explicit enable changes it to `SUBMIT_ALLOWED`. A `SUBMISSION_STATE_UNCERTAIN` latch instead returns `INSPECT_AND_RECONCILE_MANUALLY`.

For each unresolved usage, run `resolve-auto-usage` with only the usage identity below. The facade performs the official read-only WEEX query itself; it rejects caller-supplied outcome, evidence source, and order ID fields. Only a complete, unique result bound to the local usage and order mapping can resolve the record. A timeout, disconnect, ambiguous result, mismatched client/order ID, or unsupported Futures client-ID lookup remains `REVIEW_REQUIRED`.

An order missing from a read-only query is not proof of rejection or non-delivery. Automatic quota release requires either verified local no-send evidence or a verified whole-request denial recorded with the terminal grant in the same ledger transaction. A rejection label by itself is not proof of non-delivery and does not release quota. For partial results, record verified accepted legs and retain reservations for other legs without proof. Recovery does not send or retry orders.

```json
{"profile":"main","strategy_id":"<strategy_id>","usage_id":"<usage_id>"}
```

```bash
python3 scripts/weex_auto_trade.py resolve-auto-usage --input @resolve-auto-usage.json --confirm-live --pretty
```

The official provider can establish `ACCEPTED` only from a matching WEEX order on its original bound account. Outcomes and order IDs are never accepted from JSON. After all unresolved records are handled, at least one post-switch authorization is ACTIVE, and no pre-switch or logically expired authorization remains ACTIVE, explicitly clear the restore latch:

```json
{"profile":"main"}
```

```bash
python3 scripts/weex_auto_trade.py enable-auto-trading-after-restore --input @enable-auto-trading.json --confirm-live --pretty
```

### Restore Failure

- Keep the current active database unchanged or roll back to the preserved current database.
- Return `STATE_CONFLICT` with the failed validation or replacement stage.
- Keep the kill switch enabled, including when the index is malformed or the requested snapshot ID is unknown.
- Do not delete history, the source snapshot, or failure evidence automatically. The only automatic deletion allowed by this V1 design is the post-publication count-based rotation of managed regular snapshots described above.
- Do not fall back to stateless automatic trading.
- Require the user to correct the file or version problem and explicitly retry the restore.
