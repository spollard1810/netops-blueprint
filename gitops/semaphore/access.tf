# Project membership from automation/access.yml (validated by `python -m tools.access check`, which
# automation/semaphore-objects.sh runs before every plan). Accounts are never created here: var.accounts says which one a
# listed name is. A name without an account (before the first Okta sign-in, or until the Semaphore admin made it) gets
# nothing yet and holds up nobody else; the plan names it.

locals {
  # A copy that was never installed has no list of people yet; the example names nobody (tools/access.py does the same).
  access_own = "${path.module}/../../automation/access.yml"
  access     = yamldecode(file(fileexists(local.access_own) ? local.access_own : "${path.module}/../../examples/access.yml"))

  # Service accounts (automation/access.yml `services`): Task Runner in each listed project.
  services = flatten([
    for account, projects in local.access.services : [
      # Whoever may push may also restart a port.
      for project in distinct(concat(projects, contains(projects, "write") ? ["act"] : [])) :
      { key = "${project}/${lower(account)}", project = project, username = account }
    ]
  ])

  members = merge(
    { for person, roles in local.access.people : "read/${lower(roles.operator)}" => {
      project = "read", username = roles.operator, role = "task_runner"
    } },
    { for person, roles in local.access.people : "write/${lower(roles.privileged)}" => {
      project = "write", username = roles.privileged, role = "task_runner"
    } if can(roles.privileged) },
    { for person, roles in local.access.people : "auto/${lower(roles.privileged)}" => {
      project = "auto", username = roles.privileged, role = "task_runner"
    } if can(roles.privileged) },
    { for person, roles in local.access.people : "act/${lower(roles.privileged)}" => {
      project = "act", username = roles.privileged, role = "task_runner"
    } if can(roles.privileged) },
    { for account in local.access.viewers : "read/${lower(account)}" => {
      project = "read", username = account, role = "guest"
    } },
    { for s in local.services : s.key => { project = s.project, username = s.username, role = "task_runner" } },
  )
}

# A listed person somebody had added in Semaphore before. Nobody can be added twice, so that membership is taken over.
import {
  for_each = var.present
  to       = semaphoreui_project_user.member[each.key]
  id       = each.value
}

resource "semaphoreui_project_user" "member" {
  for_each   = { for key, m in local.members : key => m if contains(keys(var.accounts), lower(m.username)) }
  project_id = semaphoreui_project.this[each.value.project].id
  user_id    = var.accounts[lower(each.value.username)]
  role       = each.value.role
}
