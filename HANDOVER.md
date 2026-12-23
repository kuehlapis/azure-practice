# Handover: TradeBook screenshot pipeline on Azure

State as of 2026-12-23. Read this before touching anything: some of what's in this repo (Terraform, README setup steps) describes a path that was **not** taken.

## Goal

Move TradeBook's slow screenshot reading (Gemini, 10–30 s) off the Render request path into an event-driven Azure pipeline. TradeBook (FastAPI + React on Render, Postgres on Neon, Redis) lives at https://github.com/kuehlapis/TradeBook. This repo (https://github.com/kuehlapis/azure-practice, **public**) holds only the Azure side.

Roadmap from the user: (1) screenshot pipeline (in progress), (2) timer Functions such as an end-of-day portfolio snapshot, (3) news/sentiment. Only (1) has been started.

## Flow

```
Browser ─POST /api/screenshots/uploads─► TradeBook (login + daily limit) ─POST /api/uploads/{user_id}─► Function (function key)
        ◄──────────── {id, url}: user delegation SAS, create-only, one blob, 10 min ◄──────────────────────┘
Browser ─PUT jpeg─► Blob tradebook-uploads/{user_id}/{read_id}.jpg
          Event Grid (BlobCreated, subject filter) ─► Queue tradebook-screenshots ─► Function read()
             read(): skip if row done/failed → download → check JPEG + 3.5 MB → screenshots.read_screenshot (Gemini)
                     → upsert Table tradebookscreenshot row {status, result} → delete blob
             5 failures ─► tradebook-screenshots-poison ─► give_up(): row = failed, delete blob
Browser ─GET /api/screenshots/{id} (poll)─► TradeBook ─GET /api/screenshots/{user_id}/{read_id}─► Function ─► Table
```

The Function installs TradeBook's backend from git (pinned commit in `function/requirements.txt`) and calls `portfolio_tracker.screenshots.read_screenshot` unchanged. Bump the pin when TradeBook's reader changes.

## Decisions (with reasons) — don't reopen without the user

| Decision | Why |
|---|---|
| Azure resources were built **by hand in the portal**, not Terraform | User wanted to learn the portal. `infra/main.tf` is a parallel description and is **not applied**; it would create a second storage account. Before using it: delete `tradebook-rg` or `terraform import` everything, and reconcile names/identity differences (below) |
| **No users' own Gemini key**; all reads use the project key | User decision. TradeBook must drop `X-Gemini-Key`, the own-key branch, `GeminiKey.tsx`, the key prompt and the settings tab. **Not done yet** |
| Render holds **no Azure login**, only a function key | NTU tenant blocks app registrations, so no service principal. The Function makes SAS links and reads results with its own identity |
| GitHub deploys with a **user-assigned managed identity + OIDC** | Same NTU restriction; no stored password |
| Storage **shared keys disabled**, blob soft delete off | Pictures show finances; delete really deletes |
| Queue in front of the Function, not Event Grid → Function directly | Buffer, retries, poison queue, survives redeploys |
| Zone redundancy off, LRS | Cost on a student subscription; a short outage only delays reads |

## Constraints

- Subscription: **Azure for Students** in NTU's tenant. User is Owner of the subscription.
- Allowed regions (policy): southeastasia, eastasia, japaneast, koreacentral, malaysiawest. Everything is in **southeastasia**.
- Tenant policy `allowedToCreateApps = false`: **no app registrations / service principals**. Use managed identities.
- TradeBook's `CLAUDE.md`: never read, print or edit `.env` files; never ask the user to paste secrets in chat.
- The user prefers to do portal steps themselves and asks "explain" often: explain plainly, and ask before changing their Azure resources or pushing.

## Live Azure resources (resource group `tradebook-rg`)

Find IDs with `az` rather than copying them from here (the repo is public).

| Resource | Name | Notes |
|---|---|---|
| Storage account | `tradebook` | Shared key access off. Holds container `tradebook-uploads`, queues `tradebook-screenshots` + `tradebook-screenshots-poison`, table `tradebookscreenshot`, and the portal-made `app-package-tradebook-fn-ys-…` deploy container |
| Event Grid system topic | `tradebook-storage-events` | System-assigned identity with Storage Queue Data Message Sender. Subscription: BlobCreated, begins with `/blobServices/default/containers/tradebook-uploads/blobs/`, ends `.jpg` → queue `tradebook-screenshots`, delivered with the managed identity. **Tested: message arrives** |
| Key Vault | `tradebook-kv-ys` | RBAC mode. Secret `gemini-api-key` exists. User has Key Vault Secrets Officer |
| Function App | `tradebook-fn-ys` | Flex Consumption, Python 3.12, 2048 MB, zone redundancy off. App Insights `tradebook-ai`. **No code deployed yet** |
| Managed identity | `tradebook-fn-ys-uami` | The Function's identity (made by the portal). Roles: Storage Blob Data Owner, Storage Queue Data Contributor, Storage Table Data Contributor (on `tradebook`), Key Vault Secrets User (on the vault), plus portal-added blob role on the package container and Monitoring Metrics Publisher |
| Managed identity | `tradebook-github` | GitHub deploy identity. Federated credential `tradehub-gh`, subject `repo:kuehlapis@163387374/azure-practice@1505847175:environment:production`. Role: Website Contributor on `tradebook-fn-ys` only |

Function App settings added by hand: `AZURE_CLIENT_ID` (= `tradebook-fn-ys-uami` client ID, so `DefaultAzureCredential` picks it), `STORAGE_BLOB_URL`, `STORAGE_TABLE_URL`, `GEMINI_API_KEY=@Microsoft.KeyVault(VaultName=tradebook-kv-ys;SecretName=gemini-api-key)`. `keyVaultReferenceIdentity` was set to `tradebook-fn-ys-uami` via CLI; the reference status is **Resolved**. Queue triggers use `connection="AzureWebJobsStorage"` because the portal set up identity-based runtime storage on the same account.

GitHub repo variables (user says added, not verified — `gh` isn't signed in): `AZURE_CLIENT_ID` (= `tradebook-github`), `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`. Environment `production` should exist.

## Repo contents

| Path | State |
|---|---|
| `function/function_app.py` | Queue triggers `read`, `give_up`; HTTP `POST uploads/{user_id}`, `GET screenshots/{user_id}/{read_id}` (function key). Names in constants `CONTAINER`, `QUEUE`, `TABLE` |
| `function/host.json`, `requirements.txt` | batchSize 4, maxDequeueCount 5, timeout 5 min |
| `tests/test_function.py` | 13 tests, all pass: `uv venv && uv pip install -r function/requirements.txt pytest && uv run pytest -q tests` |
| `.github/workflows/deploy.yml` | Tests on push/PR; on `main`, builds packages on Linux into `function/.python_packages` and deploys with `Azure/functions-action` (`sku: flexconsumption`). No Terraform |
| `infra/main.tf` | Validates, never applied. Differs from the portal build: system-assigned identity, random-suffix names, own Key Vault |
| `README.md` | **Out of date**: describes the Terraform path and old names in places |
| `tradebook/screenshot-uploads.patch` | **Stale**: TradeBook side (two routes + `azure_jobs.py` using urllib with `PT_AZURE_FUNCTION_URL` / `PT_AZURE_FUNCTION_KEY`) but still keeps the own-key route. Regenerate after removing own keys |
| `HANDOVER.md` | This file |

Nothing is committed yet beyond the initial commit. Everything above is local and uncommitted.

## Next steps, in order

1. **Commit and push** (ask the user first). Exclude the stale patch. The push runs the first deploy. Watch the Actions tab.
   - If Azure login fails with "No matching federated identity record found", add a second federated credential with the subject printed in the error (GitHub may send `repo:kuehlapis/azure-practice:environment:production`).
   - Flex deploy with prebuilt `.python_packages` (no remote build) is untested.
2. **End-to-end test without the frontend**: user gives themselves Blob Data Contributor + Table Data Reader on `tradebook`, uploads a real screenshot as `tradebook-uploads/1/<32 hex>.jpg`, then reads the row `PartitionKey=1, RowKey=<id>` in `tradebookscreenshot`. Expect `done`, and the blob gone. Logs: Function App → Log stream / App Insights.
3. **Storage CORS**: allow `PUT` from TradeBook's Render origin (headers `content-type, x-ms-blob-type, x-ms-version, x-ms-date`). Not configured yet; browser uploads fail without it. The user's Render URL is unknown.
4. **TradeBook changes** (ask where the local checkout is; edit it there, not a scratch clone):
   - remove own keys everywhere (backend header/branch, error messages, tests; frontend `GeminiKey.tsx`, prompt, settings tab, clear saved `gemini-key` from storage; README, `render.yaml`)
   - log an error when Google refuses the project key (`KeyRefused`) so the owner notices
   - add the two routes + `azure_jobs.py`, and the frontend upload → PUT → poll flow
   - Render env: `PT_AZURE_FUNCTION_URL=https://<function host>/api`, `PT_AZURE_FUNCTION_KEY` from `az functionapp keys list`
5. Update `README.md` to the portal build; decide Terraform's future (import or delete).
6. Production gaps: alert on poison queue length, staging environment, SAS can't cap upload size (lifecycle rule exists only in Terraform — add one in the portal: delete blobs in `tradebook-uploads/` after 1 day), duplicate check is not atomic (rare double Gemini call).

## Known risks

- Daily limit is counted when the upload link is issued; an unused link still costs a read.
- `requirements.txt` pins TradeBook commit `337ea84`; prompt changes in TradeBook don't reach Azure until bumped.
- Owner-level identities: none in CI now (GitHub has Website Contributor only). Keep it that way.
