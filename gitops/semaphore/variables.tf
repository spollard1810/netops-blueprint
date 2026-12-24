# Site settings only (no secrets). setup.sh keeps its values in state/gitops/setup.tfvars.json on the host; your own go
# in state/gitops/semaphore.tfvars and win. automation/semaphore-objects.sh passes both when they exist.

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
  description = "AppRole role_id per project (not secret): `sh automation/openbao.sh approle read|auto|write`."
  type        = object({ read = string, auto = string, write = string })
  default     = { read = "set-after-openbao-init", auto = "set-after-openbao-init", write = "set-after-openbao-init" }
}

variable "schedules" {
  description = "Catalog jobs whose schedule runs. None by default; the onboarding turns on those with a stored login."
  type        = set(string)
  default     = []
}
