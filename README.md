# TradeBook on Azure: background screenshot reads

```
Browser --(SAS link, create-only)--> Blob  tradebook-uploads/{user_id}/{read_id}.jpg
                                        | Event Grid (BlobCreated)
                                        v
                              Queue "tradebook-screenshots" --> Function read()  -- screenshots.read_screenshot (Gemini)
                                        | 5 failures                    |
                                        v                               v
                         "tradebook-screenshots-poison" --> give_up() --> Table "tradebookscreenshot"  <-- GET /api/screenshots/{id} (Render)
```

- `function/` is the Azure Function (Python 3.12, Flex Consumption). It installs TradeBook's backend from git, pinned to a commit, so the reader code isn't copied.
- `infra/main.tf` holds every Azure resource. No storage account keys are used: the Function signs in with a Managed Identity, Event Grid with its own identity, and Render holds only a function key for two HTTP endpoints on the Function: make an upload link, read a result.
- `tradebook/screenshot-uploads.patch` adds the TradeBook side: `POST /api/screenshots/uploads` and `GET /api/screenshots/{id}`.
- Each picture is deleted once it has been read. A lifecycle rule also deletes anything left after a day.

## One-time setup

1. Terraform state storage (one time, any machine that has `az`):
   ```sh
   az group create -n tfstate-rg -l southeastasia
   az storage account create -n <tfstateaccount> -g tfstate-rg --allow-shared-key-access false
   az storage container create -n tfstate --account-name <tfstateaccount> --auth-mode login
   ```
2. GitHub sign-in without a password, using a **user-assigned managed identity** (NTU's tenant blocks app registrations):
   ```sh
   az identity create -n tradebook-github -g tfstate-rg
   # federated credentials for subjects repo:<you>/azure-practice:environment:production and :pull_request
   az identity federated-credential create --identity-name tradebook-github -g tfstate-rg -n prod \
     --issuer https://token.actions.githubusercontent.com --subject repo:<you>/azure-practice:environment:production
   ```
   Give it **Owner** on the subscription and **Storage Blob Data Contributor** on the state account.
3. Repo variables: `AZURE_CLIENT_ID` (the identity's clientId), `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `TFSTATE_RG`, `TFSTATE_ACCOUNT`.
4. Push to `main`. CI runs the tests, then `terraform apply`, then deploys the Function.
5. Store the Gemini key in Key Vault. Its value never passes through Terraform:
   `az keyvault secret set --vault-name <key_vault_name output> -n gemini-api-key --value <key>`
6. Render: set `PT_AZURE_FUNCTION_URL` (from `terraform output render_env`) and `PT_AZURE_FUNCTION_KEY`
   (`az functionapp keys list -n <function_app_name> -g tradebook-rg --query functionKeys.default -o tsv`).
7. TradeBook: `git apply screenshot-uploads.patch`, then update the frontend (below).

## Frontend flow (not written yet)

With the shared key and `shared: true`:
1. `POST /api/screenshots/uploads` returns `{id, url}`.
2. `PUT url`, with the JPEG body and the header `x-ms-blob-type: BlockBlob`.
3. Poll `GET /api/screenshots/{id}` every 2 seconds until `status` is `done` (the trades are in the reply) or `failed` (`error`).

Users who use their own Gemini key keep the existing direct `POST /api/screenshots` route. Their key is never put on the queue.

## Tests

```sh
uv venv && uv pip install -r function/requirements.txt pytest && uv run pytest -q tests
```
