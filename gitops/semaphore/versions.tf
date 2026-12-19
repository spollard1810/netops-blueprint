# OpenTofu state lives in Postgres database `tofu` (connection from PG_CONN_STR, set by
# automation/semaphore-objects.sh). Provider settings come from SEMAPHOREUI_* environment variables.
terraform {
  required_version = ">= 1.13.0"
  backend "pg" {}
  required_providers {
    semaphoreui = {
      source  = "CruGlobal/semaphoreui"
      version = "1.5.1"
    }
  }
}

provider "semaphoreui" {}
