# Project membership from automation/access.yml (validated by `python -m tools.access check`, which
# automation/semaphore-objects.sh runs before every plan). Accounts are looked up, never created: an account must
# exist (first Okta sign-in, or created by the Semaphore admin) before it is listed, or the plan fails.

locals {
  access = yamldecode(file("${path.module}/../../automation/access.yml"))

  # Service accounts (automation/access.yml `services`): Task Runner in each listed project.
  services = flatten([
    for account, projects in local.access.services : [
      for project in projects : { key = "${project}/${lower(account)}", project = project, username = account }
    ]
  ])

  members = merge(
    { for person, roles in local.access.people : "read/${lower(roles.operator)}" => {
      project = "read", username = roles.operator, role = "task_runner"
    } },
    { for person, roles in local.access.people : "write/${lower(roles.privileged)}" => {
      project = "write", username = roles.privileged, role = "task_runner"
    } if can(roles.privileged) },
    { for account in local.access.viewers : "read/${lower(account)}" => {
      project = "read", username = account, role = "guest"
    } },
    { for s in local.services : s.key => { project = s.project, username = s.username, role = "task_runner" } },
  )
}

data "semaphoreui_user" "member" {
  for_each = toset([for m in values(local.members) : m.username])
  username = each.key
}

resource "semaphoreui_project_user" "member" {
  for_each   = local.members
  project_id = semaphoreui_project.this[each.value.project].id
  user_id    = data.semaphoreui_user.member[each.value.username].id
  role       = each.value.role
}
