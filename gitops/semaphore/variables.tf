# Site settings only (no secrets). setup.sh keeps its values in state/gitops/setup.tfvars.json on the host; your own go
# in state/gitops/semaphore.tfvars and win. automation/semaphore-objects.sh passes both when they exist.

variable "repository_url" {
  description = "Git URL the runner clones: this platform's own Gitea, inside or by its name, and nothing else."
  type        = string
  default     = "http://gitea:3000/network/blueprint.git"
  validation {
    condition     = can(regex("^(http://gitea:3000|https://gitea[.]netops[.]internal(:[0-9]+)?)/network/blueprint[.]git$", var.repository_url))
    error_message = "Jobs run what was reviewed in network/blueprint in this platform's Gitea. Another source needs a change of this rule, by review."
  }
}

variable "repository_branch" {
  description = "Branch the jobs run from. Only main is protected (gitops/gitea/branches.yml)."
  type        = string
  default     = "main"
  validation {
    condition     = var.repository_branch == "main"
    error_message = "Jobs run what was merged to main. No other branch needs a review."
  }
}

variable "repository_user" {
  description = "Gitea account whose read token is typed into the `gitea read token` key."
  type        = string
  default     = "semaphore"
}

variable "bao_addr" {
  description = "OpenBao address as seen from the runner (through Caddy, internal CA)."
  type        = string
  default     = "https://openbao.netops.internal"
}

variable "bao_role_ids" {
  description = "AppRole role_id per project (not secret): `sh automation/openbao.sh approle read|auto|write|act`."
  type        = map(string)
  default = {
    read = "set-after-openbao-init", auto = "set-after-openbao-init", write = "set-after-openbao-init", act = "set-after-openbao-init"
  }
}

variable "accounts" {
  description = "Semaphore's account ID of each name in automation/access.yml that has one, in lower case (tools.access accounts)."
  type        = map(number)
  # No default: without the list a plan must fail, not take everybody's access away.
}

variable "people" {
  description = "Privileged names of automation/access.yml that surely have their account (tools.access accounts). Without them a port action takes nobody for a person."
  type        = list(string)
  default     = []
}

variable "present" {
  description = "Listed members somebody had added in Semaphore: access.tf's key and the import ID (tools.access accounts)."
  type        = map(string)
  default     = {}
}

variable "schedules" {
  description = "Used only without inventory/schedules.yml: the schedules an older version of the setup turned on."
  type        = set(string)
  default     = []
}
