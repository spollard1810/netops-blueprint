"""Native NetBox 4.7 objects. No platform-wide assignments or replacement of foreign data."""

import os
from datetime import datetime
from ipaddress import ip_interface
from urllib.parse import urlsplit

from . import change

FIELDS = {
    "ni_state": "Configuration assessment",
    "ni_observed": "Collected (UTC)",
    "ni_revision": "Resolved intent SHA256",
    "ni_archive": "Running archive revision",
    "ni_findings": "Resource findings",
    "ni_valid_until": "Reassess by (UTC)",
}
STATES = (
    "baseline_review",
    "conflict",
    "drift",
    "pending",
    "verify",
    "exception",
    "expired",
    "compliant",
    "unknown",
    "stale",
    "unsupported",
    "unmanaged",
    "review",
)
GROUP = "Configuration compliance"


def definitions(api):
    actions = []
    for key, label in FIELDS.items():
        kind = (
            "longtext"
            if key == "ni_findings"
            else "datetime"
            if key in ("ni_observed", "ni_valid_until")
            else "text"
        )
        obj = api.one("extras/custom-fields", name=key)
        if obj:
            if (
                obj["type"]["value"] != kind
                or obj["object_types"] != ["dcim.device"]
                or obj["group_name"] != GROUP
                or obj["status"]["value"] != "active"
                or (key == "ni_state" and obj["filter_logic"]["value"] != "exact")
            ):
                raise ValueError("conflicting NetBox compliance field")
            continue
        body = {
            "name": key,
            "label": label,
            "type": kind,
            "group_name": GROUP,
            "object_types": ["dcim.device"],
            "ui_visible": "if-set",
            "is_cloneable": False,
        }
        if key == "ni_state":
            body["filter_logic"] = "exact"
        actions.append({"method": "POST", "path": "extras/custom-fields", "body": body})
    for state in STATES:
        name = "Configuration · " + state.replace("_", " ").title()
        slug = "netops-intent-" + state.replace("_", "-")
        obj = api.one("extras/saved-filters", slug=slug)
        body = {
            "slug": slug,
            "name": name,
            "parameters": {"cf_ni_state": state},
            "object_types": ["dcim.device"],
            "shared": True,
            "enabled": True,
        }
        if not obj:
            actions.append({"method": "POST", "path": "extras/saved-filters", "body": body})
        elif any(obj[k] != v for k, v in body.items()):
            raise ValueError("conflicting compliance filter")
    links = [
        (
            "Site compliance",
            "dcim.site",
            "{% if perms.dcim.view_device %}Configuration compliance{% endif %}",
            "/dcim/devices/?site_id={{ object.pk }}&cf_ni_state__empty=false&include_columns=name,site,cf_ni_state,cf_ni_observed,cf_ni_findings,cf_ni_valid_until",
        ),
        (
            "Intended sections",
            "dcim.device",
            "{% if object.local_context_data and object.local_context_data.get('netops_managed') and perms.dcim.render_config_device %}Preview intent{% endif %}",
            "/dcim/devices/{{ object.pk }}/render-config/",
        ),
    ]
    for env, title, suffix in [
        ("GIT_REVIEW_URL", "Review policy", ""),
        ("CONTROLLER_HOST", "AWX history", "/#/jobs"),
    ]:
        url = os.getenv(env)
        if url:
            parsed = urlsplit(url)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username is not None
                or parsed.query
                or parsed.fragment
                or any(
                    c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-.:/_"
                    for c in url
                )
            ):
                raise ValueError("review URLs must be HTTPS without embedded credentials")
            links.append(
                (
                    title,
                    "dcim.device",
                    "{% if object.cf.ni_state %}" + title + "{% endif %}",
                    url.rstrip("/") + suffix,
                )
            )
    for name, model, text, url in links:
        body = {
            "name": name,
            "object_types": [model],
            "link_text": text,
            "link_url": url,
            "enabled": True,
            "group_name": GROUP,
            "button_class": "default",
        }
        obj = api.one("extras/custom-links", name=name)
        if not obj:
            actions.append({"method": "POST", "path": "extras/custom-links", "body": body})
        elif any(obj[k] != v for k, v in body.items() if k != "button_class"):
            raise ValueError("conflicting compliance link")
    return {"url": api.url, "actions": actions}


def identity(api, spec):
    target = spec["target"]
    current = api.one("dcim/devices", name=target["name"], site=target["site"])
    if (
        not current
        or current["name"] != target["name"]
        or current["site"]["slug"] != target["site"]
        or current["serial"] != spec["pin"]["serial"]
        or current["role"]["slug"] != target["role"]
        or current["device_type"]["model"] != target["model"]
        or (current.get("platform") or {}).get("slug") != target["platform"]
        or current.get("tenant")
        or target["address"]
        not in {
            str(ip_interface(current[k]["address"]).ip)
            for k in ("primary_ip4", "primary_ip6")
            if current.get(k)
        }
    ):
        raise ValueError("NetBox identity does not match approved scope")
    return current


def template_name(spec):
    return "NetOps reviewed intent " + spec["kind"] + " " + change.digest(spec["template"])[:16]


def plan(api, spec):
    row = identity(api, spec)
    name = template_name(spec)
    current = api.one("extras/config-templates", name=name)
    body = {
        "name": name,
        "template_code": spec["template"],
        "as_attachment": False,
        "description": "NetOps managed sections; not a replacement config",
    }
    actions = []
    if not current:
        actions.append({"path": "extras/config-templates", "method": "POST", "body": body})
    elif (
        any(current[k] != v for k, v in body.items())
        or current["data_file"]
        or current["environment_params"]
    ):
        raise ValueError("template name collision")
    local = row["local_context_data"] or {}
    previous = local.get("netops_intent")
    if previous is not None and local.get("netops_managed") != change.digest(previous):
        raise ValueError("review local context edit before publishing")
    if "netops_intent" in (row.get("config_context") or {}) and previous is None:
        raise ValueError("reserved intent namespace already inherited")
    existing = row["config_template"]
    if not existing:
        # Brief nested serializers omit inherited templates.
        for relation, path in [("platform", "platforms"), ("role", "device-roles")]:
            obj = api.api("GET", f"dcim/{path}/{row[relation]['id']}")
            if obj["config_template"]:
                raise ValueError("existing inherited template; review before shadowing")
    if existing and (not current or existing["id"] != current["id"]):
        if previous is None or existing["name"] != local.get("netops_template"):
            raise ValueError("device already has another template")
    desired = {
        "netops_intent": spec["values"],
        "netops_managed": change.digest(spec["values"]),
        "netops_template": name,
    }
    if not existing or any(local.get(k) != v for k, v in desired.items()):
        actions.append(
            {
                "method": "PATCH",
                "path": f"dcim/devices/{row['id']}",
                "template": current["id"] if current else None,
                "body": desired,
            }
        )
    return {
        "url": api.url,
        "revision": spec["revision"],
        "updated": row["last_updated"],
        "actions": actions,
    }


def verify(api, spec):
    row = identity(api, spec)
    template = row.get("config_template")
    if (
        not template
        or template["name"] != template_name(spec)
        or row["config_context"].get("netops_intent") != spec["values"]
    ):
        raise ValueError("NetBox intent differs from Git")
    approved = api.api("GET", f"extras/config-templates/{template['id']}")
    if (
        approved["template_code"] != spec["template"]
        or approved["data_file"]
        or approved["environment_params"]
    ):
        raise ValueError("review changed template before rendering")
    rendered = api.api("POST", f"dcim/devices/{row['id']}/render-config", json={})
    if (
        rendered["configtemplate"]["id"] != template["id"]
        or rendered["content"].strip() != spec["rendered"]
    ):
        raise ValueError("render mismatch")
    return row


def apply(api, doc, approval, spec=None):
    change.authorize(doc, approval)
    created = None
    for action in doc["actions"]:
        body = action["body"]
        if "template" in action:
            row = identity(api, spec)
            if row["last_updated"] != doc["updated"]:
                raise ValueError("device changed; replan")
            body = {
                "local_context_data": (row["local_context_data"] or {}) | body,
                "config_template": action["template"] or created,
            }
        result = api.api(action["method"], action["path"], json=body)
        if action["path"] == "extras/config-templates":
            created = result["id"]
    if spec:
        verify(api, spec)
    return {"writes": len(doc["actions"])}


def publish(api, spec, report):
    row = identity(api, spec)
    if (
        report["revision"] != spec["revision"]
        or report["device"] != row["name"]
        or report["status"] not in STATES
    ):
        raise ValueError("invalid report binding")
    last = row["custom_fields"].get("ni_observed")
    if (
        last
        and report["captured"]
        and datetime.fromisoformat(last) > datetime.fromisoformat(report["captured"])
    ):
        raise ValueError("older observation")
    summary = "\n".join(
        f"{k} · {item['state']} · {item['owner']} · {item['severity']}"
        + (f" · {item['ticket']}" if "ticket" in item else "")
        for k, item in sorted(report["resources"].items())
    )
    values = {
        "ni_state": report["status"],
        "ni_revision": report["revision"],
        "ni_archive": report["observed"],
        "ni_findings": summary or report["status"],
        "ni_observed": report["captured"] or last,
        "ni_valid_until": report["valid_until"],
    }

    def matches(obj):
        for key, value in values.items():
            actual = obj["custom_fields"][key]
            if key in ("ni_observed", "ni_valid_until") and value and actual:
                if datetime.fromisoformat(value) == datetime.fromisoformat(actual):
                    continue
            if value != actual:
                return False
        return True

    if matches(row):
        return 0
    result = api.api("PATCH", f"dcim/devices/{row['id']}", json={"custom_fields": values})
    if not matches(result):
        raise RuntimeError("compliance readback failed")
    return 1
