"""How far a switch is on its way from the import to being read, backed up and pushed to. NetBox's worker works it out from
what answered (netops_netbox/states.py) and shows it as the custom field `netops_state`; nobody sets it, and nothing takes
it for a permission. This module holds the rules, without NetBox.
"""

from datetime import timedelta

FIELD = "netops_state"
PRE_CONFIG, PARTIAL, READY, MANAGED, SILENT = STATES = (
    "pre_config",
    "partial",
    "netops_ready",
    "netops_managed",
    "no_answer",
)
# Both are renewed at least once a day: Netdisco's daily discover, and the copy of an unchanged configuration.
PATIENCE = timedelta(hours=50)
LEAD = timedelta(minutes=5)  # another server's clock may be a little ahead
# In this time each tries every switch: Netdisco one that failed again after an hour (retry_after in its deployment.yml), and
# a backup is dated anew once a day.
ROUND = {"Netdisco": timedelta(hours=2), "Oxidized": timedelta(hours=26)}


def fresh(when, now):
    """Whether something was read lately. A time ahead of the clock says nothing."""
    return when is not None and -LEAD <= now - when <= PATIENCE


def working(source, times, now):
    """Whether Netdisco or Oxidized itself is at work, by the newest of what it read."""
    newest = max((when for when in times if when <= now + LEAD), default=None)
    return newest is not None and now - newest <= ROUND[source]


def state(snmp, backup, managed, before, now, sure=(True, True)):
    """`snmp`: when the switch last answered over SNMP, `backup`: when its configuration was last read, None for never.
    `managed`: its baseline is merged. `before`: the state it had. `sure`: whether Netdisco and Oxidized have been at work
    for a whole round; if not, a missing answer is theirs and no switch is called silent for it."""
    snmp, backup = (when if when and when <= now + LEAD else None for when in (snmp, backup))
    answers = fresh(snmp, now), fresh(backup, now)
    ready = MANAGED if managed else READY
    if all(answers):
        return ready
    if not all(answer or known for answer, known in zip(answers, sure, strict=True)):
        if before in (READY, MANAGED):
            return ready
        if before in (PARTIAL, SILENT):
            return before
        if not any(answers) and (snmp or backup):
            return before
    elif any(answers):
        # What it never gave under this name and address is missing; what it gave before has stopped.
        return SILENT if snmp and backup else PARTIAL
    elif managed or snmp or backup or before not in (None, PRE_CONFIG):
        return SILENT
    return PARTIAL if any(answers) else PRE_CONFIG
