# Semaphore objects as code. Edit automation/catalog.yml to add or change a job; this file turns every
# catalog entry into task templates and schedules, so nothing here lists jobs.
#
#   project "NetOps"        every read job, plus a `<job> plan` template for each writer (no approval question)
#   project "NetOps automatic"  jobs whose approval is a reviewed file: imports, API backups. They run
#                               from main on a schedule, so their OpenBao login can never read a switch login.
#   project "NetOps write"  the apply template of each writer (approval question required). Nothing here is scheduled.
#   project "NetOps actions"    one action on one port. No approval: netops.actions has the rules. Node-RED may start these.
# Who is a member of which project: automation/access.yml, applied by access.tf.
#
# Secrets are never in Git or in OpenTofu state: the Gitea read token and each project's BAO_SECRET_ID are
# created as placeholders and set once by setup.sh or in the Semaphore UI (ignore_changes keeps OpenTofu from
# resetting them).
# Run with `sh automation/semaphore-objects.sh plan`, review, then `... apply <plan sha256>`.

locals {
  catalog = yamldecode(file("${path.module}/../../automation/catalog.yml"))
  jobs    = local.catalog.jobs
  surveys = local.catalog.surveys

  # reviewed digest per run -> write project; reviewed policy file -> automatic project
  writers   = { for name, job in local.jobs : name => job if try(job.approval, "") == "plan-sha256" }
  automatic = { for name, job in local.jobs : name => job if try(job.approval, "") == "reviewed-policy-file" }
  actions   = { for name, job in local.jobs : name => job if try(job.approval, "") == "port-rules" }

  # Every template runs automation/job.yml with the job name; job.yml imports the catalog's playbook.
  # (One literal playbook also keeps the provider's validator happy: it rejects playbooks it cannot see yet.)
  arguments = { for name, job in local.jobs : name => ["--extra-vars", jsonencode({ operation = name })] }

  templates = merge(
    { for name, job in local.jobs : name => {
      project = "read", job = name, survey = job.survey, approval_required = false
    } if !contains(keys(local.writers), name) && !contains(keys(local.automatic), name) && !contains(keys(local.actions), name) },
    { for name, job in local.writers : "${name} plan" => {
      project = "read", job = name, survey = [for s in job.survey : s if s != "approval"], approval_required = false
    } },
    { for name, job in local.writers : name => {
      project = "write", job = name, survey = job.survey, approval_required = true
    } },
    { for name, job in local.automatic : name => {
      project = "auto", job = name, survey = job.survey, approval_required = false
    } },
    { for name, job in local.actions : name => {
      project = "act", job = name, survey = job.survey, approval_required = false
    } },
  )

  # Which of them run is a reviewed setting. var.schedules: what an older version noted before there was this file.
  running_file = "${path.module}/../../inventory/schedules.yml"
  running      = toset(fileexists(local.running_file) ? tolist(yamldecode(file(local.running_file)).schedules) : tolist(var.schedules))

  schedules = { for key, t in local.templates : key => local.jobs[t.job].schedule
  if can(local.jobs[t.job].schedule) && key == t.job }

  projects = {
    read  = { name = "NetOps", description = "Read jobs and writer plans" }
    auto  = { name = "NetOps automatic", description = "Imports, API backups and reconciliation, by schedule" }
    write = { name = "NetOps write", description = "Applies of merged changes (privileged accounts only)" }
    act   = { name = "NetOps actions", description = "One action on one switch port, by fixed rules" }
  }
}

resource "semaphoreui_project" "this" {
  for_each           = local.projects
  name               = each.value.name
  max_parallel_tasks = 1
}

resource "semaphoreui_project_key" "none" {
  for_each   = local.projects
  project_id = semaphoreui_project.this[each.key].id
  name       = "none"
  none       = {}
}

resource "semaphoreui_project_key" "git" {
  for_each   = local.projects
  project_id = semaphoreui_project.this[each.key].id
  name       = "gitea read token"
  login_password = {
    login    = var.repository_user
    password = "set-in-semaphore-ui"
  }
  lifecycle {
    ignore_changes = [login_password]
  }
}

resource "semaphoreui_project_repository" "blueprint" {
  for_each   = local.projects
  project_id = semaphoreui_project.this[each.key].id
  name       = "blueprint"
  url        = var.repository_url
  branch     = var.repository_branch
  ssh_key_id = semaphoreui_project_key.git[each.key].id
}

# Playbooks add their single target host themselves (netops names it), so the inventory is only localhost.
resource "semaphoreui_project_inventory" "local" {
  for_each   = local.projects
  project_id = semaphoreui_project.this[each.key].id
  name       = "localhost"
  ssh_key_id = semaphoreui_project_key.none[each.key].id
  static = {
    inventory = "localhost ansible_connection=local"
  }
}

# How jobs reach OpenBao: one AppRole per project (automation/openbao.sh approle read|auto|write|act).
resource "semaphoreui_project_environment" "openbao" {
  for_each   = local.projects
  project_id = semaphoreui_project.this[each.key].id
  name       = "openbao"
  environment = merge({
    BAO_ADDR           = var.bao_addr
    BAO_CACERT         = "/etc/netops/caddy-root.crt"
    BAO_ROLE_ID        = var.bao_role_ids[each.key]
    REQUESTS_CA_BUNDLE = "/etc/netops/ca-bundle.crt"
    # Who counts as a person for a port action (apps/automation/netops/actions.py).
  }, each.key == "act" ? { NETOPS_PEOPLE = join(",", var.people) } : {})
  secrets = [{ name = "BAO_SECRET_ID", type = "env", value = "set-in-semaphore-ui" }]
  lifecycle {
    ignore_changes = [secrets]
  }
}

resource "semaphoreui_project_template" "job" {
  for_each       = local.templates
  project_id     = semaphoreui_project.this[each.value.project].id
  name           = each.key
  description    = join(" | ", compact([for k in ["scope", "target", "output"] : try(local.jobs[each.value.job][k], "")]))
  playbook       = "automation/job.yml"
  arguments      = local.arguments[each.value.job]
  repository_id  = semaphoreui_project_repository.blueprint[each.value.project].id
  inventory_id   = semaphoreui_project_inventory.local[each.value.project].id
  environment_id = semaphoreui_project_environment.openbao[each.value.project].id

  allow_override_args_in_task = false
  survey_vars = length(each.value.survey) == 0 ? null : [for s in each.value.survey : {
    name        = s
    title       = local.surveys[s].title
    description = local.surveys[s].description
    type        = "string"
    required    = s == "approval" ? each.value.approval_required : local.surveys[s].required
  }]
}

resource "semaphoreui_project_schedule" "job" {
  for_each    = local.schedules
  project_id  = semaphoreui_project.this[local.templates[each.key].project].id
  template_id = semaphoreui_project_template.job[each.key].id
  name        = each.key
  cron_format = each.value
  enabled     = contains(local.running, each.key)
}
