"""Provision native NetBox 4.7 views. No plugin, telemetry copy or request-time external calls."""

from urllib.parse import urlencode, urlsplit
from uuid import NAMESPACE_URL, uuid5

from netops_inventory.model import identifier, label

from . import camera_sync, change

TITLE = "Network Diagnostics"
DEVICE = "dcim.device"
SITE = "dcim.site"
COLUMNS = [
    "name",
    "site",
    "cf_cam_state",
    "cf_cam_ip",
    "cf_cam_mac",
    "cf_cam_switch",
    "cf_cam_port",
    "cf_cam_seen",
]
CAMERA_VIEW = {
    "include_columns": ",".join(COLUMNS),
    "exclude_columns": "status,tenant,location,rack,role,manufacturer,device_type,primary_ip",
}
SITE_VIEW = {
    "include_columns": "name,cl_Cameras,cl_Seen,cl_Stale,cl_Unmapped,cl_Review,cl_Unclassified",
    "exclude_columns": "status,facility,region,group,tenant,description",
}


def profile(config):
    if config.keys() - {
        "camera",
        "recorder",
        "switches",
        "style_existing",
        "netdisco",
        "awx",
        "http_template",
        "readers",
    }:
        raise ValueError("unknown diagnostics setting")
    if not isinstance(config["switches"], list) or not config["switches"]:
        raise ValueError("list the switch role slugs")
    roles = [identifier(r) for r in (config["camera"], config["recorder"], *config["switches"])]
    if len(set(roles)) != len(roles) or not isinstance(config.get("style_existing", False), bool):
        raise ValueError("overlapping roles or invalid style policy")
    for key in ("netdisco", "awx"):
        if key in config:
            origin = config[key]
            url = urlsplit(origin)
            if (
                url.scheme != "https"
                or not url.hostname
                or url.username is not None
                or origin != f"https://{url.netloc}"
                or not all(c.isascii() and (c.isalnum() or c in ".-:[]") for c in url.netloc)
            ):
                raise ValueError(
                    "diagnostic links require an HTTPS origin without credentials or paths"
                )
            if url.port == 0:
                raise ValueError("invalid port")
    if "awx" in config or "http_template" in config:
        if (
            "awx" not in config
            or type(config.get("http_template")) is not int
            or config["http_template"] < 1
        ):
            raise ValueError("configure AWX origin and HTTP job template together")
    for group, sites in config["readers"].items():
        label(group, 70)
        if (
            not isinstance(sites, list)
            or not sites
            or len({identifier(s) for s in sites}) != len(sites)
        ):
            raise ValueError("reader scope requires distinct site slugs")
    return config


def _filters(cfg):
    cameras = {"role": cfg["camera"]}
    yield "cameras", "Cameras", cameras
    yield "recorders", "Recorders", {"role": cfg["recorder"]}
    for state, title in camera_sync.STATES.items():
        yield state, f"Cameras · {title}", {**cameras, "cf_cam_state": state}
    yield "unclassified", "Cameras · Unclassified", {**cameras, "cf_cam_state__empty": "true"}
    yield "exceptions", "Cameras · Needs attention", {**cameras, "cf_cam_state__n": "seen"}
    yield "wireless", "Cameras · Wireless", {**cameras, "cf_cam_wireless__empty": "false"}
    yield "no-switch", "Cameras · No last switch", {**cameras, "cf_cam_switch__empty": "true"}


def _camera_url(cfg):
    return "/dcim/devices/?" + urlencode({"role": cfg["camera"], **CAMERA_VIEW}, safe=",")


def _links(cfg):
    cameras = _camera_url(cfg)
    # Compute only the visible page, under the current user's Device restrictions. Never persist
    # site-wide aggregates: readers may have different access to devices at the same site.
    for key, title, params in _filters(cfg):
        if key not in {*camera_sync.STATES, "cameras", "unclassified"}:
            continue
        heading = title.split(" · ")[-1]
        query = f"object.devices.restrict(user, 'view').filter(role__slug='{cfg['camera']}')"
        if key == "unclassified":
            query += ".filter(custom_field_data__cam_state__empty=True)"
        elif key != "cameras":
            query += f".filter(custom_field_data__cam_state='{key}')"
        url = cameras + "&site_id={{ object.pk }}"
        if key != "cameras":
            url += "&" + urlencode({k: v for k, v in params.items() if k != "role"})
        text = (
            "{% if user is defined and perms.dcim.view_device %}"
            + "{% if request.path != '/dcim/sites/' %}"
            + heading
            + " · {% endif %}{{ "
            + query
            + ".count() }}{% endif %}"
        )
        yield SITE, heading, text, url
    yield (
        SITE,
        "Site recorders",
        "{% if perms.dcim.view_device %}Recorders{% endif %}",
        "/dcim/devices/?role=" + cfg["recorder"] + "&site_id={{ object.pk }}",
    )

    camera = f"object.role.slug == '{cfg['camera']}'"
    switch = f"object.role.slug in {cfg['switches']!r}"
    recorder = f"object.role.slug == '{cfg['recorder']}'"

    def conditional(condition, title):
        return "{% if " + condition + " %}" + title + "{% endif %}"

    yield (
        DEVICE,
        "Recorder cameras",
        conditional(recorder, "View cameras"),
        cameras + "&cf_cam_recorder={{ object.pk }}",
    )
    yield (
        DEVICE,
        "Switch cameras",
        conditional(switch + " and object.name", "Last attached cameras"),
        cameras + "&site_id={{ object.site_id }}&cf_cam_switch={{ object.name | urlencode }}",
    )
    yield (
        DEVICE,
        "Camera switch",
        conditional(camera + " and object.cf.cam_switch", "Last switch"),
        "/dcim/devices/?site_id={{ object.site_id }}&name={{ object.cf.cam_switch | urlencode }}",
    )
    if "netdisco" in cfg:
        yield (
            DEVICE,
            "Camera history",
            conditional(camera + " and object.cf.cam_mac", "MAC history"),
            cfg["netdisco"] + "/search?tab=node&q={{ object.cf.cam_mac | urlencode }}",
        )
        yield (
            DEVICE,
            "Switch ports",
            conditional(switch + " and object.primary_ip", "Netdisco ports"),
            cfg["netdisco"] + "/device?tab=ports&q={{ object.primary_ip.address.ip | urlencode }}",
        )
    if "awx" in cfg:
        yield (
            DEVICE,
            "Camera HTTP",
            conditional(camera + " and object.cf.cam_ip", "HTTP check in AWX"),
            f"{cfg['awx']}/#/templates/job_template/{cfg['http_template']}/details",
        )


def widgets(cfg):
    """DEFAULT_DASHBOARD fragment, also usable for a single opt-in user's dashboard."""
    url = _camera_url(cfg)
    sites = "/dcim/sites/?" + urlencode(SITE_VIEW, safe=",")
    links = [
        f"[Find a camera]({url})",
        f"[Browse sites]({sites})",
        f"[Recorders](/dcim/devices/?role={cfg['recorder']})",
        f"[Needs attention]({url}&cf_cam_state__n=seen)",
    ]
    if "netdisco" in cfg:
        links.append(f"[Netdisco]({cfg['netdisco']}/)")
    note = (
        "**"
        + " · ".join(links)
        + "**\n\nSearch by name in Cameras. Use global search for an IP or MAC. Select a site count to inspect its cameras."
    )

    def widget(kind, title, color, y, h, *, x=0, width=12, **settings):
        return {
            "widget": f"extras.{kind}Widget",
            "title": title,
            "color": color,
            "x": x,
            "y": y,
            "width": width,
            "height": h,
            "config": settings,
        }

    return [
        widget("Note", TITLE, "indigo", 0, 2, width=7, content=note),
        widget(
            "ObjectList",
            "Camera observations by site",
            "teal",
            2,
            4,
            model=SITE,
            page_size=5,
            url_params=dict(SITE_VIEW),
        ),
        widget(
            "Note",
            "Last published observation · not camera health",
            "gray",
            0,
            2,
            x=7,
            width=5,
            content="**Seen** — recent at sync · **Stale** — old or inactive · **Unmapped** — no usable location · **Review** — conflicting or unexpected evidence · **Unclassified** — not assessed.",
        ),
        widget(
            "ObjectList",
            "Needs attention",
            "orange",
            6,
            4,
            model=DEVICE,
            page_size=5,
            url_params={**CAMERA_VIEW, "role": cfg["camera"], "cf_cam_state__n": "seen"},
        ),
    ]


def _home(api, cfg):
    original = api.api("GET", "extras/dashboard")
    if not isinstance(original.get("layout"), list) or not isinstance(original.get("config"), dict):
        raise ValueError("visit NetBox home first")
    desired = widgets(cfg)
    ids = [str(uuid5(NAMESPACE_URL, f"netops/diagnostics/{i}")) for i in range(len(desired))]
    existing = original["config"]
    if ids[0] not in existing and any(w.get("title") == TITLE for w in existing.values()):
        raise ValueError("review existing Network Diagnostics dashboard")
    config = {**existing}
    layout = []
    for key, entry in zip(ids, desired, strict=True):
        config[key] = {"class": entry["widget"], **{k: entry[k] for k in ("color", "title", "config")}}
        layout.append(
            {"id": key, "x": entry["x"], "y": entry["y"], "w": entry["width"], "h": entry["height"]}
        )
    if any(key in existing for key in ids):
        if config != existing or not set(ids) <= {entry["id"] for entry in original["layout"]}:
            raise ValueError("review customized diagnostics widgets before reinstalling")
        return []
    offset = max(item["y"] + item["h"] for item in layout)
    layout.extend(
        {**item, "y": item["y"] + offset} if item.get("y") is not None else item
        for item in original["layout"]
    )
    return [
        {"path": "extras/dashboard", "method": "PATCH", "body": {"layout": layout, "config": config}}
    ]


def _views(cfg):
    for weight, (slug, name, params) in enumerate(_filters(cfg), 1):
        yield (
            "extras/saved-filters",
            {
                "name": name,
                "slug": "nd-" + slug,
                "parameters": params,
                "object_types": [DEVICE],
                "shared": True,
                "enabled": True,
                "weight": weight,
            },
        )
    for weight, (model, name, text, url) in enumerate(_links(cfg), 1):
        yield (
            "extras/custom-links",
            {
                "name": name,
                "object_types": [model],
                "link_text": text,
                "link_url": url,
                "group_name": TITLE if model == SITE else "",
                "weight": weight,
                "enabled": True,
                "button_class": "teal" if model == SITE else "default",
                "new_window": url.startswith("https:"),
            },
        )
    for model, name, table, columns in [
        (
            DEVICE,
            "Camera diagnostics",
            "DeviceTable",
            COLUMNS + ["cf_cam_vlan", "cf_cam_power", "cf_cam_recorder", "cf_cam_issues"],
        ),
        (SITE, "Network diagnostics by site", "SiteTable", SITE_VIEW["include_columns"].split(",")),
    ]:
        yield (
            "extras/table-configs",
            {
                "name": name,
                "object_type": model,
                "table": table,
                "shared": True,
                "enabled": True,
                "columns": columns,
                "ordering": ["name"],
            },
        )


def _access(api, cfg):
    if not cfg["readers"]:
        raise ValueError("no reader groups selected")
    ui = list(_views(cfg))
    for name, sites in cfg["readers"].items():
        group = api.one("users/groups", name=name)
        if not group or group["name"] != name:
            raise ValueError("pre-provision the approved group")
        for site in sites:
            if not api.one("dcim/sites", slug=site):
                raise ValueError("unrecognized site")
        roles = [cfg["camera"], cfg["recorder"], *cfg["switches"]]
        grants = {
            SITE: {"slug__in": sites},
            DEVICE: {"site__slug__in": sites, "role__slug__in": roles},
            "dcim.devicerole": {"slug__in": roles},
        }
        for path, model in [
            ("extras/custom-links", "extras.customlink"),
            ("extras/saved-filters", "extras.savedfilter"),
            ("extras/table-configs", "extras.tableconfig"),
        ]:
            grants[model] = {"name__in": [item["name"] for endpoint, item in ui if path == endpoint]}
        for model, constraints in grants.items():
            yield (
                "users/permissions",
                {
                    "name": f"ND {name} {model}",
                    "object_types": [model],
                    "actions": ["view"],
                    "enabled": True,
                    "constraints": constraints,
                    "groups": [group["id"]],
                    "users": [],
                },
            )


def plan(api, cfg, section):
    document = {"url": api.url, "section": section, "actions": []}
    if section == "home":
        document["actions"] = _home(api, cfg)
        return document
    if section not in ("views", "access"):
        raise ValueError("unknown diagnostics section")
    actions = document["actions"]
    if section == "views":
        if camera_sync.missing_fields(api):
            raise ValueError("apply gitops/netbox first (automation/netbox-objects.yml)")
        for key, color in [("camera", "00bcd4"), ("recorder", "3f51b5")]:
            role = api.one("dcim/device-roles", slug=cfg[key])
            if not role:
                actions.append(
                    {
                        "path": "dcim/device-roles",
                        "method": "POST",
                        "body": {
                            "slug": cfg[key],
                            "name": key.title(),
                            "color": color,
                            "vm_role": False,
                        },
                    }
                )
            elif cfg.get("style_existing") and role["color"] != color:
                actions.append(
                    {
                        "path": f"dcim/device-roles/{role['id']}",
                        "method": "PATCH",
                        "body": {"color": color},
                        "previous": role["color"],
                    }
                )
    if section == "access" and plan(api, cfg, "views")["actions"]:
        raise ValueError("provision shared views before granting access")
    for path, body in _views(cfg) if section == "views" else _access(api, cfg):
        # Don't adopt another team's UI definitions or widen existing grants.
        obj = api.one(path, name=body["name"])
        if obj is None:
            if "slug" in body and api.one(path, slug=body["slug"]):
                raise ValueError(f"conflicting filter slug {body['slug']}")
            actions.append({"path": path, "method": "POST", "body": body})
            continue
        for key, expected in body.items():
            value = obj[key]
            if key == "button_class" and isinstance(value, dict):
                value = value["value"]
            if key in ("groups", "users"):
                value = [item["id"] for item in value]
            if value != expected:
                raise ValueError(f"conflicting {path} {body['name']} ({key})")
    return document


def apply(api, document, approval):
    change.authorize(document, approval)
    for action in document["actions"]:
        api.api(action["method"], action["path"], json=action["body"])
