const $ = (selector) => document.querySelector(selector);
const views = {
  fleet: [
    "Cameras",
    "Find a camera",
    "Locate the last known switch and port. Select a camera to test HTTP.",
  ],
  recorders: [
    "Recorders",
    "Network video recorders",
    "Select a recorder to inspect its assigned cameras.",
  ],
  history: ["MAC history", "MAC history", "Trace recent sightings across approved switches."],
};
let page = "fleet",
  watched = "",
  selected = "",
  query = "",
  sort = "name",
  state = "all";
let devices = [],
  cameras = [],
  sightings = [],
  timer,
  request,
  previous;
let offset = 0,
  total = 0,
  counts = { all: 0, recent: 0, attention: 0 },
  interval = 5;
const pageSize = 50;

function el(tag, value, cls) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (value != null) node.textContent = value;
  return node;
}
function icon(name) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS(node.namespaceURI, "use");
  use.setAttribute("href", "#i-" + name);
  node.setAttribute("aria-hidden", "true");
  node.append(use);
  return node;
}
function button(label, cls, action) {
  const node = el("button", label, cls);
  node.type = "button";
  node.onclick = action;
  return node;
}
function pair(main, sub, cls) {
  const box = el("span", main ?? "—", cls);
  if (sub) box.append(el("small", sub));
  return box;
}
function entity(type, label, sub, click) {
  const node = button(null, "entity", click);
  const badge = el("span", null, "icon");
  badge.append(icon(type));
  node.append(badge, pair(label, sub));
  return node;
}
function action(label, click) {
  const node = button(label, "action", click);
  node.append(icon("arrow"));
  return node;
}
function pill(label, color = "") {
  return el("span", label, "pill " + color);
}
function metric(label, number, symbol, color, selected, click) {
  const node = button(null, "metric", click);
  const badge = el("span", null, "icon " + color);
  badge.append(icon(symbol));
  node.append(el("span", label), badge, el("strong", number));
  node.setAttribute("aria-pressed", String(selected));
  return node;
}
function row(parent, values, labels) {
  const tr = el("tr");
  values.forEach((value, index) => {
    const cell = el(labels ? "td" : "th");
    if (labels) cell.dataset.label = labels[index];
    if (value instanceof Node) cell.append(value);
    else cell.textContent = value ?? "—";
    tr.append(cell);
  });
  parent.append(tr);
}
function date(value) {
  if (!value) return "Never";
  const [day, time] = new Date(value).toISOString().slice(0, 19).split("T");
  return pair(day, time, "date");
}
const recent = (item) =>
  item.last?.active && !item.last.stale && !item.issues.includes("no recent MAC observation");
const status = (item) => {
  if (!item.mac) return pill("Unmapped", "amber");
  if (recent(item)) return pill("Recent", "green");
  if (!item.last) return pill("Not seen");
  return pill(item.last.stale ? "Stale" : "Historical", "amber");
};
function show(next, mac = "") {
  if (page === "fleet") query = $("#filter").value;
  page = next;
  offset = 0;
  watched = mac;
  const [title, heading, intro] = views[page];
  document
    .querySelectorAll("nav button")
    .forEach((node) => node.setAttribute("aria-pressed", String(node.id === page)));
  $("#crumb").textContent = title;
  $("h1").textContent = heading;
  $("#intro").textContent = mac ? `Switch observations for ${mac}` : intro;
  $("form").hidden = page !== "history";
  $("#back").hidden = !mac;
  $(".search").hidden = page === "history";
  $("#mac").value = mac;
  $("#filter").value = page === "fleet" ? query : "";
  $("#filter").placeholder =
    page === "fleet" ? "Search name, IP, MAC, switch, port or VLAN" : "Search name, address or serial";
  $("#state").hidden = $("#sort").hidden = page !== "fleet";
  $("#state").value = state;
  $("#sort").value = sort;
  if (page === "history") {
    sightings = [];
    if (!mac) $("#mac").focus();
  }
  previous = undefined;
  refresh();
}
function filterFleet(prefix = "", status = "all") {
  query = prefix;
  state = status;
  $("#filter").value = prefix;
  show("fleet");
}
function powerLabel(item) {
  if (item.issues.includes("multiple active locations")) return "Ambiguous";
  const value = item.poe?.status;
  if (!value) return "Unknown";
  return value === "deliveringPower" ? "Delivering" : value;
}

let target;
function setTarget(item) {
  const key = JSON.stringify([item.recorder, item.external_id, item.address, item.http_enabled]);
  if (target?.key === key) return;
  target = { key };
  const button = $("#test-http"),
    result = $("#http-result");
  button.disabled = !item.http_enabled;
  result.textContent = item.http_enabled
    ? "One HTTP HEAD request from the tracker on port 80. No login or redirects."
    : $("#mode").textContent === "Offline sample"
      ? "HTTP checks are disabled in the offline sample."
      : "Requires a current NVR listing and a Git-approved IP.";
  button.onclick = async () => {
    const current = target;
    button.disabled = true;
    result.textContent = "Checking HTTP…";
    const query = new URLSearchParams({ recorder: item.recorder, external_id: item.external_id });
    try {
      const res = await fetch("/api/cameras/http?" + query, {
        method: "POST",
        redirect: "manual",
        headers: { "X-NetOps-Action": "test-http" },
      });
      if (res.status === 429) throw Error("Wait 10 seconds before checking again.");
      if (res.status === 409) throw Error("Inventory changed or unavailable. Refresh before retrying.");
      if (!res.ok) throw Error("Unable to run check. Verify your session and try again.");
      const data = await res.json();
      if (target !== current) return;
      const message = {
        responded: `HTTP ${data.status} · reachable`,
        refused: "Connection refused",
        timeout: "Timed out",
        no_response: "No HTTP response",
      }[data.outcome];
      result.textContent = `${message} · ${data.elapsed_ms} ms · ${data.checked.slice(11, 19)} UTC`;
    } catch (error) {
      if (target === current) result.textContent = error.message;
    } finally {
      if (target === current) button.disabled = false;
    }
  };
}
$("#detail").onclose = () => {
  target = undefined;
};
function inspect(item) {
  selected = [item.recorder, item.external_id];
  $("#trace").hidden = !item.mac;
  $("#trace").onclick = () => {
    $("#detail").close();
    show("history", item.mac);
  };
  $("#detail-title").textContent = item.name;
  setTarget(item);
  const fields = [
    ["Last switch", item.last?.device],
    ["Switch port", item.last?.port],
    ["VLAN", item.last?.vlan],
    ["Port PoE", powerLabel(item)],
    [
      "Switch discovery",
      item.poe?.discovery && new Date(item.poe.discovery).toISOString().slice(0, 19).replace("T", " "),
    ],
    ["Camera IP", item.address],
    ["MAC address", item.mac],
    ["MAC source", item.match],
    [
      "Last seen (UTC)",
      item.last?.seen ? new Date(item.last.seen).toISOString().slice(0, 19).replace("T", " ") : "Never",
    ],
  ];
  const dl = el("dl");
  fields.forEach(([key, value]) => dl.append(el("dt", key), el("dd", value ?? "—")));
  const body = $("#detail-body");
  body.replaceChildren(status(item));
  if (item.issues.length) body.append(el("p", item.issues.join(" · "), "warning"));
  body.append(dl);
  if (!$("#detail").open) $("#detail").showModal();
}
function render() {
  const prefix = $("#filter").value.trim().toLowerCase();
  if (page === "fleet") query = $("#filter").value;
  const data = JSON.stringify([
    page,
    watched,
    prefix,
    state,
    sort,
    offset,
    total,
    counts,
    devices,
    cameras,
    sightings,
  ]);
  if (data === previous) return;
  previous = data;
  $("#camera-count").textContent = counts.all;
  $("#nvr-count").textContent = devices.length;
  const sources = devices.map((device) => {
    const node = button(null, "", () => filterFleet(device.name + "."));
    node.append(
      el("span", null, "dot " + (device.status === "Available" ? "green" : "amber")),
      el("span", device.name),
      el("span", device.cameras),
    );
    node.setAttribute("aria-pressed", String(page === "fleet" && prefix === device.name + "."));
    return node;
  });
  $("#sources").replaceChildren(...sources);
  $("#metrics").replaceChildren(
    metric("Cameras", counts.all, "camera", "", page === "fleet" && state === "all" && !prefix, () =>
      filterFleet(),
    ),
    metric("Recorders", devices.length, "server", "purple", page === "recorders", () =>
      show("recorders"),
    ),
    metric("Recently seen", counts.recent, "plug", "green", page === "fleet" && state === "recent", () =>
      filterFleet("", "recent"),
    ),
    metric(
      "Needs review",
      counts.attention,
      "alert",
      "amber",
      page === "fleet" && state === "attention",
      () => filterFleet("", "attention"),
    ),
  );
  let labels, rows, noun, empty;
  if (page === "recorders") {
    labels = ["Recorder", "Address", "Last inventory pull (UTC)", "Cameras", "Inventory API", ""];
    noun = "recorder";
    rows = devices
      .filter((d) => [d.name, d.address, d.serial].some((v) => v?.toLowerCase().includes(prefix)))
      .map((d) => {
        const open = () => filterFleet(d.name + ".");
        return [
          entity("server", d.name, d.serial, open),
          el("span", d.address, "mono"),
          date(d.last_pull),
          d.cameras,
          pill(d.status, d.status === "Available" ? "green" : "amber"),
          action("Cameras", open),
        ];
      });
    empty = prefix
      ? "No matching recorders."
      : "No recorders registered. Open the setup guide to enroll one.";
  } else if (page === "history") {
    labels = ["Switch", "Port", "VLAN", "Last seen (UTC)", "Observation"];
    noun = "observation";
    rows = sightings.map((r) => [
      pair(r.device, r.switch),
      r.port,
      r.vlan,
      date(r.seen),
      r.stale ? pill("Stale", "amber") : r.active ? pill("Active", "green") : pill("Historical"),
    ]);
    empty = watched
      ? "No sightings on approved switches. Watching for updates."
      : "Enter a MAC address above or select a camera from the inventory.";
  } else {
    labels = [
      "Camera / MAC",
      "Camera IP",
      "Network",
      "Last switch",
      "VLAN",
      "Last seen (UTC)",
      "Port PoE",
      "",
    ];
    noun = "camera";
    rows = cameras.map((c) => {
      const open = () => inspect(c);
      return [
        entity("camera", c.name, c.mac, open),
        c.address,
        status(c),
        pair(c.last?.device, c.last?.port),
        c.last?.vlan,
        date(c.last?.seen),
        powerLabel(c),
        action("Details", open),
      ];
    });
    empty = counts.all
      ? "No cameras match your filters. Select Cameras to reset."
      : "No observations yet. Check recorder setup or wait for the next refresh.";
  }
  const head = el("thead"),
    body = el("tbody");
  row(head, labels);
  rows.forEach((values) => row(body, values, labels));
  $("table").replaceChildren(head, body);
  $("#message").hidden = rows.length !== 0;
  $("#message").textContent = empty;
  $("#pages").hidden = page !== "fleet" || total <= pageSize;
  $("#prev").disabled = offset === 0;
  $("#next").disabled = offset + pageSize >= total;
  $("#status").textContent =
    page === "fleet" && total > pageSize
      ? offset + 1 + "–" + (offset + rows.length) + " of " + total + " cameras"
      : rows.length + " " + noun + (rows.length === 1 ? "" : "s");
  $("#cadence").textContent =
    page === "history" && !watched ? "" : `Auto-refresh · ${page === "history" ? 15 : interval}s`;
  if ($("#detail").open) {
    const current = cameras.find(
      (item) => item.recorder === selected[0] && item.external_id === selected[1],
    );
    if (current) inspect(current);
    else $("#detail").close();
  }
}
async function get(path, signal) {
  const response = await fetch(path, { signal, redirect: "manual" });
  if (response.type === "opaqueredirect" || [401, 403].includes(response.status)) {
    $("#login").hidden = false;
    throw Error("Sign in with an authorized account to view this workspace.");
  }
  if (!response.ok) throw Error("Inventory unavailable. Check the service status or try again.");
  return response.json();
}
async function refresh() {
  clearTimeout(timer);
  request?.abort();
  if (document.hidden) return;
  const controller = (request = new AbortController());
  $("#refresh").disabled = true;
  $("#login").hidden = true;
  try {
    const [recorders, fleet, trace] = await Promise.all([
      get("/api/recorders", controller.signal),
      get(
        "/api/cameras?" + new URLSearchParams({ sort, q: query, state, limit: pageSize, offset }),
        controller.signal,
      ),
      watched ? get("/api/mac/" + encodeURIComponent(watched), controller.signal) : null,
    ]);
    if (request !== controller) return;
    devices = recorders.results;
    if (offset && offset >= fleet.total) {
      offset = 0;
      return refresh();
    }
    cameras = fleet.results;
    counts = fleet.counts;
    total = fleet.total;
    interval = fleet.refresh;
    sightings = trace?.results || [];
    $("#mode").textContent = fleet.demo ? "Offline sample" : "Authenticated";
    $("#logout").hidden = fleet.demo;
    $("#clock").textContent = "Checked " + new Date(fleet.checked).toISOString().slice(11, 19) + " UTC";
    render();
  } catch (error) {
    if (controller.signal.aborted || controller !== request) return;
    devices = [];
    cameras = [];
    counts = { all: 0, recent: 0, attention: 0 };
    total = 0;
    sightings = [];
    previous = undefined;
    render();
    $("dialog[open]")?.close();
    $("#clock").textContent = "Not connected";
    $("#mode").textContent = "Unavailable";
    $("#message").textContent = error.message;
    $("#message").hidden = false;
  } finally {
    if (request === controller) {
      $("#refresh").disabled = false;
      if (!document.hidden && $("#login").hidden)
        timer = setTimeout(refresh, page === "history" ? 15000 : interval * 1000);
    }
  }
}
$("form").onsubmit = (event) => {
  event.preventDefault();
  const value = $("#mac").value.trim();
  if (
    !/^(?:[0-9a-f]{12}|[0-9a-f]{2}([:-])[0-9a-f]{2}(?:\1[0-9a-f]{2}){4}|[0-9a-f]{4}(?:\.[0-9a-f]{4}){2})$/i.test(
      value,
    )
  ) {
    $("#mac").setCustomValidity("Use a complete MAC, such as 02:00:00:00:00:01.");
    $("#mac").reportValidity();
    return;
  }
  show("history", value.replace(/[:.-]/g, "").toLowerCase().match(/../g).join(":"));
};
$("#mac").oninput = () => $("#mac").setCustomValidity("");
$("#fleet").onclick = () => filterFleet();
$("#recorders").onclick = () => show("recorders");
$("#history").onclick = () => show("history", watched);
$("#back").onclick = () => show("fleet");
$("#filter").oninput = () => {
  if (page !== "fleet") return render();
  offset = 0;
  query = $("#filter").value;
  request?.abort();
  clearTimeout(timer);
  timer = setTimeout(refresh, 180);
};
$("#prev").onclick = () => {
  offset = Math.max(0, offset - pageSize);
  refresh();
};
$("#next").onclick = () => {
  offset += pageSize;
  refresh();
};
$("#sort").onchange = () => {
  sort = $("#sort").value;
  offset = 0;
  refresh();
};
$("#state").onchange = () => {
  state = $("#state").value;
  offset = 0;
  refresh();
};
$("#refresh").onclick = refresh;
$("#setup").onclick = async () => {
  $("#guide").showModal();
  $("#readiness").textContent = "Checking workspace…";
  try {
    const info = await get("/api/setup");
    $("#readiness").textContent = info.demo
      ? `Offline sample · ${info.devices} network devices. No credentials required.`
      : `${info.devices} approved devices · ${info.configured} of ${info.recorders} recorder credentials supplied. Check Recorders for connection results.`;
  } catch (error) {
    $("#readiness").textContent = error.message;
  }
};
document
  .querySelectorAll(".close")
  .forEach((button) => (button.onclick = () => button.closest("dialog").close()));
document.addEventListener("visibilitychange", refresh);
refresh();
