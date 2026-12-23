terraform {
  required_version = ">= 1.9"
  required_providers {
    azurerm = { source = "hashicorp/azurerm", version = "~> 4.30" }
    random  = { source = "hashicorp/random", version = "~> 3.6" }
  }
  backend "azurerm" {} # settings come from -backend-config in CI, see README
}

provider "azurerm" {
  features {}
  storage_use_azuread = true # the account has no shared keys
}

variable "name" {
  description = "Short prefix for resource names, letters and digits only"
  type        = string
  default     = "tradebook"
}
variable "location" {
  type    = string
  default = "southeastasia"
}
variable "site_origin" {
  description = "TradeBook's website, allowed to upload straight to Blob Storage"
  type        = string
  default     = "https://tradebook.onrender.com"
}

data "azurerm_client_config" "me" {}

resource "azurerm_resource_group" "rg" {
  name     = "${var.name}-rg"
  location = var.location
}

resource "random_string" "suffix" {
  length  = 6
  special = false
  upper   = false
}

# ---------- Storage: uploads, queue, status table ----------

resource "azurerm_storage_account" "sa" {
  name                            = "${var.name}${random_string.suffix.result}"
  resource_group_name             = azurerm_resource_group.rg.name
  location                        = azurerm_resource_group.rg.location
  account_tier                    = "Standard"
  account_replication_type        = "LRS"
  min_tls_version                 = "TLS1_2"
  shared_access_key_enabled       = false # only Entra ID and user delegation SAS
  allow_nested_items_to_be_public = false

  blob_properties {
    cors_rule {
      allowed_origins    = [var.site_origin]
      allowed_methods    = ["PUT"]
      allowed_headers    = ["content-type", "x-ms-blob-type", "x-ms-version", "x-ms-date"]
      exposed_headers    = []
      max_age_in_seconds = 3600
    }
  }
}

resource "azurerm_storage_container" "uploads" {
  name               = "tradebook-uploads"
  storage_account_id = azurerm_storage_account.sa.id
}

resource "azurerm_storage_container" "deploy" {
  name               = "deploy"
  storage_account_id = azurerm_storage_account.sa.id
}

resource "azurerm_storage_queue" "screenshots" {
  name               = "tradebook-screenshots"
  storage_account_id = azurerm_storage_account.sa.id
}

resource "azurerm_storage_queue" "poison" {
  name               = "tradebook-screenshots-poison" # the Functions runtime picks "<queue>-poison"
  storage_account_id = azurerm_storage_account.sa.id
}

resource "azurerm_storage_table" "screenshots" {
  name                 = "tradebookscreenshot"
  storage_account_name = azurerm_storage_account.sa.name
}

# Backstop for pictures the Function never got to delete.
resource "azurerm_storage_management_policy" "cleanup" {
  storage_account_id = azurerm_storage_account.sa.id
  rule {
    name    = "delete-old-uploads"
    enabled = true
    filters {
      blob_types   = ["blockBlob"]
      prefix_match = ["tradebook-uploads/"]
    }
    actions {
      base_blob {
        delete_after_days_since_creation_greater_than = 1
      }
    }
  }
}

# ---------- Event Grid: new upload -> queue ----------

resource "azurerm_eventgrid_system_topic" "storage" {
  name                = "${var.name}-storage-events"
  resource_group_name = azurerm_resource_group.rg.name
  location            = azurerm_resource_group.rg.location
  source_resource_id  = azurerm_storage_account.sa.id
  topic_type          = "Microsoft.Storage.StorageAccounts"
  identity { type = "SystemAssigned" }
}

resource "azurerm_role_assignment" "events_to_queue" {
  scope                = azurerm_storage_account.sa.id
  role_definition_name = "Storage Queue Data Message Sender"
  principal_id         = azurerm_eventgrid_system_topic.storage.identity[0].principal_id
}

resource "azurerm_eventgrid_system_topic_event_subscription" "uploads" {
  name                 = "uploads-to-queue"
  system_topic         = azurerm_eventgrid_system_topic.storage.name
  resource_group_name  = azurerm_resource_group.rg.name
  included_event_types = ["Microsoft.Storage.BlobCreated"]
  subject_filter {
    subject_begins_with = "/blobServices/default/containers/tradebook-uploads/blobs/"
    subject_ends_with   = ".jpg"
  }
  delivery_identity { type = "SystemAssigned" }
  storage_queue_endpoint {
    storage_account_id = azurerm_storage_account.sa.id
    queue_name         = azurerm_storage_queue.screenshots.name
  }
  depends_on = [azurerm_role_assignment.events_to_queue]
}

# ---------- Gemini key ----------

resource "azurerm_key_vault" "kv" {
  name                       = "${var.name}-kv-${random_string.suffix.result}"
  resource_group_name        = azurerm_resource_group.rg.name
  location                   = azurerm_resource_group.rg.location
  tenant_id                  = data.azurerm_client_config.me.tenant_id
  sku_name                   = "standard"
  rbac_authorization_enabled = true
  purge_protection_enabled   = false
}

# Whoever runs Terraform may set the secret; its value never goes through Terraform state.
resource "azurerm_role_assignment" "me_kv" {
  scope                = azurerm_key_vault.kv.id
  role_definition_name = "Key Vault Secrets Officer"
  principal_id         = data.azurerm_client_config.me.object_id
}

# ---------- Function App ----------

resource "azurerm_log_analytics_workspace" "logs" {
  name                = "${var.name}-logs"
  resource_group_name = azurerm_resource_group.rg.name
  location            = azurerm_resource_group.rg.location
  retention_in_days   = 30
}

resource "azurerm_application_insights" "ai" {
  name                = "${var.name}-ai"
  resource_group_name = azurerm_resource_group.rg.name
  location            = azurerm_resource_group.rg.location
  workspace_id        = azurerm_log_analytics_workspace.logs.id
  application_type    = "other"
}

resource "azurerm_service_plan" "plan" {
  name                = "${var.name}-plan"
  resource_group_name = azurerm_resource_group.rg.name
  location            = azurerm_resource_group.rg.location
  os_type             = "Linux"
  sku_name            = "FC1"
}

resource "azurerm_function_app_flex_consumption" "fn" {
  name                        = "${var.name}-fn-${random_string.suffix.result}"
  resource_group_name         = azurerm_resource_group.rg.name
  location                    = azurerm_resource_group.rg.location
  service_plan_id             = azurerm_service_plan.plan.id
  storage_container_type      = "blobContainer"
  storage_container_endpoint  = "${azurerm_storage_account.sa.primary_blob_endpoint}${azurerm_storage_container.deploy.name}"
  storage_authentication_type = "SystemAssignedIdentity"
  runtime_name                = "python"
  runtime_version             = "3.12"
  maximum_instance_count      = 40
  instance_memory_in_mb       = 2048

  identity { type = "SystemAssigned" }

  site_config {
    application_insights_connection_string = azurerm_application_insights.ai.connection_string
  }

  app_settings = {
    AzureWebJobsStorage__accountName = azurerm_storage_account.sa.name
    STORAGE_BLOB_URL                 = azurerm_storage_account.sa.primary_blob_endpoint
    STORAGE_TABLE_URL                = azurerm_storage_account.sa.primary_table_endpoint
    GEMINI_API_KEY                   = "@Microsoft.KeyVault(VaultName=${azurerm_key_vault.kv.name};SecretName=gemini-api-key)"
  }
}

locals {
  fn_roles = {
    blob  = ["Storage Blob Data Owner", azurerm_storage_account.sa.id] # runtime host + uploads + deploy package
    queue = ["Storage Queue Data Contributor", azurerm_storage_account.sa.id]
    table = ["Storage Table Data Contributor", azurerm_storage_account.sa.id]
    kv    = ["Key Vault Secrets User", azurerm_key_vault.kv.id]
  }
}

resource "azurerm_role_assignment" "fn" {
  for_each             = local.fn_roles
  role_definition_name = each.value[0]
  scope                = each.value[1]
  principal_id         = azurerm_function_app_flex_consumption.fn.identity[0].principal_id
}

# ---------- Outputs ----------

output "function_app_name" { value = azurerm_function_app_flex_consumption.fn.name }
output "key_vault_name" { value = azurerm_key_vault.kv.name }
output "render_env" {
  description = "Settings for TradeBook on Render. Add the function key with: az functionapp keys list"
  value = {
    PT_AZURE_FUNCTION_URL = "https://${azurerm_function_app_flex_consumption.fn.default_hostname}/api"
  }
}
