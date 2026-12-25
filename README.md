# TradeBook on Azure: background screenshot and PDF reads

Moves TradeBook's slow screenshot reading (Gemini, 10–30 s) off Render into an event-driven Azure pipeline. Every read uses the project's Gemini key; users don't bring their own.

```
Browser --(SAS link, create-only)--> Blob  tradebook-uploads/{user_id}/{read_id}.jpg
                                        | Event Grid (BlobCreated)
                                        v
                              Queue "tradebook-screenshots" --> Function read()  -- screenshots.read_screenshot (Gemini)
                                        | 5 failures                    |
                                        v                               v
                         "tradebook-screenshots-poison" --> give_up() --> Table "tradebookscreenshot"  <-- GET result (Render)
```

1. TradeBook checks the user's login and daily limit, then asks the Function (`POST /api/uploads/{user_id}`) for an upload link.
2. The browser uploads the JPEG or PDF straight to Blob Storage with that link: one file, create-only, valid 10 minutes.
3. Event Grid puts a message on the queue. The Function downloads the file, checks it's a complete JPEG or PDF under 3.5 MB (by its contents: the name ends in `.jpg` either way), reads it with Gemini, saves the result in the table and deletes the file.
4. The browser polls TradeBook, which asks the Function (`GET /api/screenshots/{user_id}/{read_id}`): `pending`, `done` with the trades, or `failed` with a message.

A PDF whose trades are in a table with lines is read by plain code (`formats.py`), without Gemini, once its column headings are known. For new headings, Gemini names the columns, and the format is saved in the same table (PartitionKey `formats`) if it passes every check. Only headings and column rules are saved, never trades. Anything in doubt goes to Gemini. To drop a wrong format, delete its row.

Otherwise, a PDF over 6 pages is read in parts of 6 pages (about 100 trades), 4 parts at a time, and joined in page order. Limits for one file: 3.5 MB, 120 pages, 1,000 trades and 1,000 holdings, 160 Gemini calls and 8 minutes of reading per try. They are constants in `screenshots.py`; the 8 minutes must stay under `functionTimeout` in `host.json`. Parts that fail are tried once more at the end. Pages that still couldn't be read are listed in the result's `problems`.

Failed reads retry up to 5 times, then go to the poison queue, where `give_up()` marks them failed. A repeated message is skipped.

## What's in this repo

| Path | What it is |
|---|---|
| `function/` | The Azure Function (Python 3.12, Flex Consumption). Carries its own copy of the Gemini reader (`screenshots.py`, `prompt.yml`) and the saved-format reader (`formats.py`), so it builds and deploys without TradeBook |
| `tests/` | Tests for the Function, with storage and Gemini faked |
| `.github/workflows/deploy.yml` | Runs the tests on every push and pull request; on `main`, builds on Linux and deploys to `tradebook-fn-ys` |
| `infra/main.tf` | A Terraform description of a similar setup. **Not applied**: the live resources were made in the portal (see below) |
| `HANDOVER.md` | Full state, decisions and next steps |

## Azure resources (resource group `tradebook-rg`, Southeast Asia)

Built by hand in the portal on an Azure for Students subscription. No storage account keys and no stored passwords: everything signs in with a managed identity.

| Resource | Name | Signs in with / allowed to |
|---|---|---|
| Storage account | `tradebook` | Shared key access off. Container `tradebook-uploads`, queues `tradebook-screenshots` and `-poison`, table `tradebookscreenshot` |
| Event Grid topic | `tradebook-storage-events` | Own identity; may only send queue messages |
| Key Vault | `tradebook-kv-ys` | Holds `gemini-api-key` |
| Function App | `tradebook-fn-ys` | Identity `tradebook-fn-ys-uami`: blob, queue and table data roles; reads Key Vault secrets |
| GitHub identity | `tradebook-github` | OIDC from this repo's `production` environment; may only deploy to `tradebook-fn-ys` |

Function App settings: `AZURE_CLIENT_ID` (the Function's identity), `STORAGE_BLOB_URL`, `STORAGE_TABLE_URL`, and `GEMINI_API_KEY` as a Key Vault reference.

## Connecting TradeBook (not done yet)

- Render environment: `PT_AZURE_FUNCTION_URL=https://<function host>/api` and `PT_AZURE_FUNCTION_KEY` (Function App → App keys).
- Storage CORS: allow `PUT` from TradeBook's site.
- TradeBook backend: `POST /api/screenshots/uploads` (counts the daily limit, returns `{id, url}`) and `GET /api/screenshots/{id}`.
- TradeBook frontend:
  1. `POST /api/screenshots/uploads`, which returns `{id, url}`.
  2. `PUT url` with the JPEG or PDF and the header `x-ms-blob-type: BlockBlob`.
  3. Poll `GET /api/screenshots/{id}` every 2 seconds until `status` is `done` or `failed`.

`tradebook/screenshot-uploads.patch` is an earlier draft of the backend part and is out of date: it still has the user's-own-key route. Don't apply it.

## Tests

```sh
uv venv && uv pip install -r function/requirements.txt pytest && uv run pytest -q tests
```
