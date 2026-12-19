# Site settings only (no secrets). Override in state/gitops/semaphore.tfvars on the host;
# automation/semaphore-objects.sh passes that file when it exists.

variable "repository_url" {
  description = "Git URL the runner clones (private Gitea; never public GitHub)."
  type        = string
  default     = "http://gitea:3000/network/blueprint.git"
}

variable "repository_branch" {
  description = "Branch the jobs run from."
  type        = string
  default     = "main"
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
  description = "AppRole role_id per project (not secret): `sh automation/openbao.sh approle read|write`."
  type        = object({ read = string, write = string })
  default     = { read = "set-after-openbao-init", write = "set-after-openbao-init" }
}

variable "schedules_enabled" {
  description = "Catalog schedules ship disabled; enable after the first manual runs are reviewed."
  type        = bool
  default     = false
}
