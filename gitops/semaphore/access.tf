# Project membership from automation/access.yml (validated by `python -m tools.access check`, which
# automation/semaphore-objects.sh runs before every plan). Accounts are looked up, never created: an account must
# exist (first Okta sign-in, or created by the Semaphore admin) before it is listed, or the plan fails.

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
