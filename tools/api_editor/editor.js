"use strict";

// Local template editor. All state lives in this page: nothing is persisted or
// sent anywhere except the local editor server. Untrusted text only ever reaches
// the DOM as text nodes, form values or attributes.

// The printed address carries the session in its fragment. Take it and drop it from the address bar and
// history before anything else runs; it is only ever held in this variable and sent as a request header.
function takeSession() {
  const match = /^#session=([\w-]+)$/.exec(location.hash);
  if (location.hash) history.replaceState(null, "", location.pathname);
  return match?.[1] ?? "";
}
let session = takeSession();

const NAME = /^[a-z][a-z0-9_]{0,47}$/;
const VERSION = /^\d+\.\d+\.\d+$/;
const TYPES = ["string", "integer", "number", "boolean", "array"];
const SECRET_NAME = /authorization|cookie|token|secret|passw|credential|api[-_]?key/i;
const MAX_BODY = 2 * 1024 * 1024;
const PROPOSE = "+propose";
const DROP = "+drop";

let config;
let doc = null; // template being edited
let baseline = null; // template as loaded, for per-field reset
let operations = [];
let drift = null;
let preview = null;
let previewProblems = [];
let exported = null;
let sample = { rows: [], error: "" };
let record = 0;
let dirty = false;
let revision = 0; // bumps on every template change; drops stale responses
let previewRun = 0;
let previewTimer;
let dialogPath = "";
const revealed = new Set(); // unmapped source paths whose sample value the user asked to see
const blobs = new Set(); // download URLs not yet revoked

const $ = (id) => document.getElementById(id);
const isObject = (value) => value !== null && typeof value === "object" && !Array.isArray(value);
const isScalar = (value) => value === null || typeof value !== "object";
const within = (value, low, high) => Number.isInteger(value) && value >= low && value <= high;

function h(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false || key === "value") continue;
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key === "dataset") Object.assign(node.dataset, value);
    else node.setAttribute(key === "className" ? "class" : key, value === true ? "" : String(value));
  }
  node.append(...children.flat().filter((child) => child !== null && child !== undefined && child !== false));
  if (props.value !== undefined && props.value !== null) node.value = props.value;
  return node;
}

function options(select, entries, selected) {
  select.replaceChildren(...entries.map(([value, label]) => h("option", { value }, label)));
  select.value = selected;
}

// A locked page never resumes the caller of a request.
const halt = () => new Promise(() => {});

// Drops the session, all page state and everything on screen but the locked card. Only a new address unlocks.
function lock(reason) {
  if (session) {
    session = "";
    clearTimeout(previewTimer);
    for (const url of blobs) URL.revokeObjectURL(url);
    blobs.clear();
    config = doc = baseline = drift = preview = exported = null;
    operations = [];
    previewProblems = [];
    sample = { rows: [], error: "" };
    revealed.clear();
    dirty = false;
    for (const node of [...document.body.children]) if (node.id !== "locked") node.remove();
    $("lock-reason").textContent = reason;
    $("locked").hidden = false;
  }
  return halt();
}

async function api(path, body) {
  if (!session) return halt();
  const init = { cache: "no-store", headers: { "X-Editor-Session": session } };
  if (body !== undefined) {
    init.method = "POST";
    Object.assign(init.headers, { "Content-Type": "application/json", "X-NetOps": "editor" });
    init.body = JSON.stringify(body);
    if (new TextEncoder().encode(init.body).length > MAX_BODY) throw new Error("Input is too large (2 MiB limit).");
  }
  let response;
  try {
    response = await fetch(path, init);
  } catch {
    return lock("The local editor server is not reachable.");
  }
  if (response.status === 401 || response.status === 403) return lock("Access was refused or the session ended.");
  const data = await response.json().catch(() => null);
  if (!session) return halt();
  if (!data) throw new Error("The editor server returned an unreadable response.");
  if (!response.ok) throw new Error(typeof data.error === "string" ? data.error : "The request failed.");
  return data;
}

function notice(message) {
  $("notice").textContent = message;
  $("notice").hidden = !message;
}

/* ---------- template model ---------- */

const step = (source) => ({ name: source.name, args: structuredClone(source.args ?? {}), raw: {}, bad: {}, types: {} });

function fromDefinition(input) {
  const strings = (object, keys) => keys.every((key) => typeof object[key] === "string");
  const transform = (item) => isObject(item) && typeof item.name === "string" && (item.args === undefined || isObject(item.args));
  const valid = isObject(input) && input.format === 1
    && strings(input, ["id", "version", "profile", "identity"])
    && isObject(input.operation) && strings(input.operation, ["method", "path", "records"])
    && Array.isArray(input.operation.fields)
    && input.operation.fields.every((field) => isObject(field) && typeof field.path === "string" && TYPES.includes(field.type))
    && isObject(input.overrides) && Object.values(input.overrides).every(isObject)
    && Array.isArray(input.mappings)
    && input.mappings.every((map) => isObject(map) && strings(map, ["source", "destination"])
      && (map.transforms === undefined || (Array.isArray(map.transforms) && map.transforms.every(transform))))
    && isObject(input.request) && isObject(input.request.query) && isObject(input.request.headers)
    && isObject(input.request.pagination)
    && ["parameter", "next"].every((key) => ["undefined", "string"].includes(typeof input.request.pagination[key]))
    && Object.values(input.overrides).every((override) => override.enum === undefined || Array.isArray(override.enum));
  if (!valid) throw new Error("This is not a saved API template (format 1).");
  const { request } = input;
  return {
    id: input.id,
    version: input.version,
    profile: input.profile,
    identity: input.identity,
    operation: structuredClone(input.operation),
    overrides: new Map(Object.entries(structuredClone(input.overrides))),
    maps: input.mappings.map((map) => ({ source: map.source, destination: map.destination, transforms: (map.transforms ?? []).map(step) })),
    query: Object.entries(request.query),
    headers: Object.entries(request.headers),
    timeout: request.timeout,
    rate: request.rate,
    pagination: { parameter: "", next: "", ...request.pagination },
  };
}

function newTemplate(operation) {
  const profile = config.profiles.find((item) => item.path === operation.path);
  const slug = operation.path.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^[_0-9]+|_+$/g, "").slice(0, 38);
  const template = {
    id: slug ? `${slug}_inventory` : "new_template",
    version: "1.0.0",
    profile: profile?.id ?? "",
    identity: operation.fields.some((field) => field.path === "id") ? "id" : "",
    operation: structuredClone(operation),
    overrides: new Map(),
    maps: [],
    query: [],
    headers: [],
    timeout: 10,
    rate: 1,
    pagination: { mode: "none", max_pages: 1, parameter: "", next: "" },
  };
  if (profile) fillFromProfile(template, profile);
  return template;
}

// Only a sample-inferred operation has a placeholder path; a spec snapshot is immutable.
const fromSample = (operation) => operation.api_version === "sample";

// Live reads require the profile's query and headers exactly, so copy them whole.
function fillFromProfile(template, profile) {
  template.query = Object.entries(profile.query ?? {});
  template.headers = Object.entries(profile.headers ?? {});
  template.timeout = profile.timeout;
  template.rate = profile.rate;
  template.pagination.max_pages = template.pagination.mode === "none" ? 1 : profile.max_pages;
  if (fromSample(template.operation)) template.operation.path = profile.path;
}

const sourceField = (path) => doc.operation.fields.find((field) => field.path === path);

function effective(path) {
  const field = sourceField(path);
  return field && { ...field, ...doc.overrides.get(path) };
}

function buildDefinition() {
  const { pagination } = doc;
  const paging = { mode: pagination.mode, max_pages: pagination.max_pages };
  if ((pagination.mode === "page" || pagination.mode === "cursor") && pagination.parameter) paging.parameter = pagination.parameter;
  if (pagination.mode === "cursor" && pagination.next) paging.next = pagination.next;
  return {
    format: 1,
    id: doc.id,
    version: doc.version,
    profile: doc.profile,
    operation: doc.operation,
    overrides: Object.fromEntries(doc.overrides),
    identity: doc.identity,
    mappings: doc.maps
      .filter((map) => map.destination && !effective(map.source)?.exclude)
      .map((map) => ({
        source: map.source,
        destination: map.destination,
        transforms: map.transforms.map(({ name, args }) => (Object.keys(args).length ? { name, args } : { name })),
      })),
    request: {
      query: Object.fromEntries(doc.query),
      headers: Object.fromEntries(doc.headers),
      timeout: doc.timeout,
      rate: doc.rate,
      pagination: paging,
    },
  };
}

function issues() {
  const found = [];
  if (!NAME.test(doc.id)) found.push("Template ID: use lower case letters, digits and underscores, starting with a letter (max 48).");
  if (!VERSION.test(doc.version)) found.push("Version must look like 1.0.0.");
  if (!NAME.test(doc.profile)) found.push("Choose an approved profile, or propose a lower snake case profile ID.");
  if (!/^\/(?!\/)[^?#\s]*$/.test(doc.operation.path)) found.push("Operation path must be an absolute URL path such as /devices, without a query.");
  const identity = effective(doc.identity);
  if (!identity) found.push("Choose the identity field.");
  else if (identity.exclude) found.push("The identity field cannot be excluded.");
  else if (!canIdentify(identity)) found.push("The identity field must be a string or whole number without a default.");
  const used = new Set();
  let mapped = 0;
  for (const map of doc.maps) {
    const field = effective(map.source);
    if (!field) {
      found.push(`Mapping source “${map.source}” is not in the operation. Remove that row.`);
      continue;
    }
    if (field.exclude) continue;
    for (const item of map.transforms) {
      if (!config.transforms.some((entry) => entry.name === item.name)) found.push(`${map.source}: unknown transform “${item.name}”.`);
      for (const [key, message] of Object.entries(item.bad)) found.push(`${map.source}: ${item.name} parameter “${key}” ${message}.`);
    }
    if (!map.destination) continue;
    mapped += 1;
    if (!config.destinations.includes(map.destination)) found.push(`${map.source}: destination “${map.destination}” is not a canonical field.`);
    if (used.has(map.destination)) found.push(`Destination “${map.destination}” is mapped more than once.`);
    used.add(map.destination);
  }
  if (!mapped) found.push("Map at least one field to a destination.");
  if (!within(doc.timeout, 1, 60)) found.push("Timeout must be a whole number from 1 to 60.");
  if (!within(doc.rate, 1, 20)) found.push("Rate must be a whole number from 1 to 20.");
  if (!within(doc.pagination.max_pages, 1, 100)) found.push("Max pages must be a whole number from 1 to 100.");
  const { mode, parameter, next } = doc.pagination;
  if (mode === "cursor" && !next) found.push("Cursor paging needs the path of the next cursor in the response.");
  if (mode === "page" || mode === "cursor") {
    // The key defaults to the mode name and must never rewrite a filter.
    const paging = (parameter || mode).toLowerCase();
    if (doc.query.some(([name]) => name.toLowerCase() === paging)) {
      found.push("The page / cursor query key must differ from every query parameter name.");
    }
  }
  return found;
}

const canIdentify = (field) => (field.type === "string" || field.type === "integer") && field.default === undefined;

/* ---------- change pipeline ---------- */

function changed() {
  dirty = true;
  revision += 1;
  exported = null;
  if (drift) {
    drift = null;
    renderDrift();
    notice("The template changed, so the reimport review was closed. Compare again when ready.");
  }
  $("test-result").replaceChildren();
  renderExport();
  renderOperationSummary();
  renderProfileInfo();
  renderMappingCount();
  schedulePreview();
}

function schedulePreview() {
  clearTimeout(previewTimer);
  previewRun += 1;
  setStatus("Checking…", "");
  previewTimer = setTimeout(runPreview, 350);
}

async function runPreview() {
  const run = previewRun;
  const text = $("sample").value;
  readSample();
  previewProblems = issues();
  preview = null;
  if (!previewProblems.length && text.trim() && !sample.error) {
    try {
      const result = await api("/api/preview", { definition: buildDefinition(), sample: text });
      if (run !== previewRun) return;
      preview = result;
    } catch (error) {
      if (run !== previewRun) return;
      previewProblems = [error.message];
    }
  }
  renderPreview();
}

function setStatus(text, tone) {
  $("status").textContent = text;
  $("status").className = `pill ${tone}`;
}

/* ---------- sample ---------- */

const valueAt = (object, path) => path.split(".").reduce(
  (node, key) => (isObject(node) && Object.hasOwn(node, key) ? node[key] : undefined), object);

function sampleRows(document_, records) {
  if (records === "") return (Array.isArray(document_) ? document_ : [document_]).filter(isObject);
  let nodes = Array.isArray(document_) ? document_ : [document_];
  for (const segment of records.split(".")) {
    const name = segment.endsWith("[]") ? segment.slice(0, -2) : segment;
    nodes = nodes.flatMap((node) => (isObject(node) && Object.hasOwn(node, name) ? node[name] : []));
  }
  return nodes.flat().filter(isObject);
}

function readSample() {
  const text = $("sample").value;
  sample = { rows: [], error: "" };
  if (text.trim()) {
    try {
      sample.rows = sampleRows(JSON.parse(text), doc.operation.records);
      if (!sample.rows.length) sample.error = "No records found in the sample at this operation’s records path.";
    } catch {
      sample.error = "The sample is not valid JSON.";
    }
  }
  $("sample-info").textContent = sample.error || (sample.rows.length ? `${sample.rows.length} sample record(s).` : "Paste a redacted sample to preview results.");
}

function show(value) {
  if (value === undefined) return "—";
  const text = JSON.stringify(value);
  return text.length > 80 ? `${text.slice(0, 77)}…` : text;
}

const sampleValue = (path) => {
  const row = sample.rows[Math.min(record, sample.rows.length - 1)];
  return row === undefined ? undefined : valueAt(row, path);
};

const isSelected = (path) => !effective(path)?.exclude && doc.maps.some((map) => map.source === path && map.destination);
const sampleShown = (path) => isSelected(path) || revealed.has(path);

/* ---------- import and reimport ---------- */

const operationLabel = (op) =>
  `${op.method} ${op.path} · ${op.records || "(root)"} · ${op.fields.length} fields · ${op.status} ${op.media}`;

function renderOperations() {
  options($("operation"), operations.map((op, index) => [String(index), operationLabel(op)]), "0");
  for (const id of ["operation", "use-operation", "compare-operation"]) $(id).disabled = !operations.length;
  $("compare-operation").disabled = !operations.length || !doc;
  $("import-summary").textContent = operations.length
    ? `${operations.length} operation(s) found · open to import your own spec or sample`
    : "Upload or paste an OpenAPI spec or redacted sample";
}

async function discover() {
  const text = $("spec-text").value;
  const isSample = $("spec-sample").checked;
  notice("");
  if (!text.trim()) return notice("Upload or paste a spec or redacted sample first.");
  $("discover").disabled = true;
  try {
    const result = await api("/api/discover", { text, sample: isSample });
    operations = result.operations;
    drift = null;
    if (isSample) {
      $("sample").value = text;
      if (doc) schedulePreview();
    }
    if (!operations.length) notice("No readable operations were found.");
  } catch (error) {
    operations = [];
    notice(error.message);
  } finally {
    $("discover").disabled = false;
    renderOperations();
    renderDrift();
  }
}

function startTemplate() {
  const operation = operations[Number($("operation").value)];
  if (!operation) return;
  if (dirty && !confirm("Replace the current template? Undownloaded changes are lost.")) return;
  doc = newTemplate(operation);
  baseline = structuredClone(doc);
  drift = null;
  $("demo-banner").hidden = true;
  // The demo sample does not belong to someone else's spec.
  if ($("sample").value === config.example.sample && $("spec-text").value !== config.example.spec) $("sample").value = "";
  record = 0;
  $("settings-section").open = true;
  renderAll();
  changed();
}

async function compareOperation() {
  let operation = operations[Number($("operation").value)];
  if (!operation || !doc) return;
  // A newer sample has the placeholder path again; keep the path already chosen.
  if (fromSample(operation) && fromSample(doc.operation)) operation = { ...operation, path: doc.operation.path };
  notice("");
  const current = revision;
  try {
    const result = await api("/api/drift", { old: doc.operation, new: operation });
    if (current !== revision) return notice("The template changed during comparison. Compare again.");
    const paths = new Set(operation.fields.map((field) => field.path));
    const refs = [...new Set([...doc.maps.map((map) => map.source), ...doc.overrides.keys(), doc.identity].filter(Boolean))];
    drift = { operation, changes: result.changes, choices: new Map(refs.map((ref) => [ref, paths.has(ref) ? ref : ""])) };
    renderDrift();
  } catch (error) {
    notice(error.message);
  }
}

function driftProblem() {
  const targets = [...drift.choices.values()];
  if (targets.includes("")) return "Choose a new field, or drop, for every missing field.";
  const kept = targets.filter((target) => target !== DROP);
  if (new Set(kept).size !== kept.length) return "Two current fields cannot be remapped to the same new field.";
  return "";
}

function renderDrift() {
  $("drift").hidden = !drift;
  if (!drift) return;
  $("drift-changes").replaceChildren(...(drift.changes.length ? drift.changes : ["No differences from the current operation."])
    .map((change) => h("li", {}, change)));
  const fields = new Map(drift.operation.fields.map((field) => [field.path, field]));
  $("drift-body").replaceChildren(...[...drift.choices].map(([ref, target]) => {
    const next = fields.get(ref);
    const previous = sourceField(ref);
    let state = "Present";
    if (!next) state = "Missing";
    else if (previous && previous.type !== next.type) state = `Type changed: ${previous.type} → ${next.type}`;
    const select = h("select", {
      "aria-label": `Use instead of ${ref}`,
      dataset: { ref },
      onchange: (event) => {
        drift.choices.set(ref, event.target.value);
        updateDriftActions();
      },
    });
    options(select, [["", "— choose —"], [DROP, "Drop (remove its mappings and settings)"], ...[...fields.keys()].map((path) => [path, path])], target);
    return h("tr", {}, h("td", {}, h("code", {}, ref)), h("td", { className: state === "Present" ? "" : "warn" }, state), h("td", {}, select));
  }));
  updateDriftActions();
}

function updateDriftActions() {
  const problem = driftProblem();
  $("drift-problem").textContent = problem;
  $("apply-remap").disabled = Boolean(problem);
}

function applyRemap() {
  if (!drift || driftProblem()) return;
  const target = (ref) => {
    const chosen = drift.choices.get(ref) ?? ref;
    return chosen === DROP ? "" : chosen;
  };
  doc.maps = doc.maps.filter((map) => target(map.source)).map((map) => ({ ...map, source: target(map.source) }));
  doc.overrides = new Map([...doc.overrides].filter(([path]) => target(path)).map(([path, value]) => [target(path), value]));
  doc.identity = doc.identity ? target(doc.identity) : "";
  doc.operation = structuredClone(drift.operation);
  baseline = structuredClone(doc);
  drift = null;
  record = 0;
  renderAll();
  changed();
  notice("Reimport applied. Review the fields and preview, then raise the version before exporting.");
}

/* ---------- settings ---------- */

const approvedProfile = () => config.profiles.find((profile) => profile.id === doc.profile);

function renderOperationSummary() {
  const op = doc.operation;
  $("operation-summary").textContent = `${op.method} ${op.path} · records: ${op.records || "(root)"} · API version ${op.api_version ?? "unknown"}`;
  const profile = doc.profile ? `${doc.profile}${approvedProfile() ? "" : " (not approved)"}` : "not chosen";
  $("settings-summary").textContent = `${doc.id} ${doc.version} · ${op.method} ${op.path} · identity: ${doc.identity || "not chosen"} · profile: ${profile}`;
}

function renderSettings() {
  renderOperationSummary();
  $("operation-path-label").hidden = !fromSample(doc.operation);
  $("operation-path").value = doc.operation.path;
  $("template-id").value = doc.id;
  $("template-version").value = doc.version;
  renderIdentity();
  const known = config.profiles.map((profile) => [profile.id, `${profile.id} (${profile.owner}, ${profile.path})`]);
  if (doc.profile && !approvedProfile()) known.push([doc.profile, `${doc.profile} — not approved (preview/export only)`]);
  options($("profile"), [["", "— choose —"], ...known, [PROPOSE, "Propose another profile ID…"]], doc.profile);
  $("profile-custom-label").hidden = true;
  renderRequest();
}

function renderRequest() {
  $("timeout").value = doc.timeout;
  $("rate").value = doc.rate;
  $("page-mode").value = doc.pagination.mode;
  $("max-pages").value = doc.pagination.max_pages;
  $("page-param").value = doc.pagination.parameter;
  $("page-next").value = doc.pagination.next;
  renderPaging();
  renderProfileInfo();
  renderPairs("query");
  renderPairs("headers");
}

function renderIdentity() {
  const paths = doc.operation.fields
    .map((field) => effective(field.path))
    .filter((field) => field.path === doc.identity || (!field.exclude && canIdentify(field)))
    .map((field) => [field.path, field.label ? `${field.label} (${field.path})` : field.path]);
  options($("identity"), [["", "— choose —"], ...paths], doc.identity);
}

function renderPaging() {
  const { mode } = doc.pagination;
  $("page-param-label").hidden = mode !== "page" && mode !== "cursor";
  $("page-next-label").hidden = mode !== "cursor";
}

const isApproved = (profile, kind, name, value) =>
  Boolean(profile) && Object.hasOwn(profile[kind] ?? {}, name) && profile[kind][name] === value;

const pairsMatch = (profile, kind) => doc[kind].length === Object.keys(profile[kind] ?? {}).length
  && doc[kind].every(([name, value]) => isApproved(profile, kind, name, value));

function profileProblems(profile) {
  const problems = [];
  if (profile.path !== doc.operation.path) problems.push("The profile path differs from the operation path.");
  if (doc.timeout > profile.timeout) problems.push("Timeout exceeds the profile limit.");
  if (doc.rate > profile.rate) problems.push("Rate exceeds the profile limit.");
  if (doc.pagination.max_pages > profile.max_pages) problems.push("Max pages exceeds the profile limit.");
  if (!pairsMatch(profile, "query")) problems.push("Query parameters must match the profile exactly.");
  if (!pairsMatch(profile, "headers")) problems.push("Headers must match the profile exactly.");
  return problems;
}

function renderProfileInfo() {
  const profile = approvedProfile();
  $("profile-info").textContent = profile
    ? `Approved profile owned by ${profile.owner}: path ${profile.path}; limits ${profile.timeout}s timeout, ${profile.rate} request(s)/s, ${profile.max_pages} page(s).`
    : "No approved profile selected: offline preview and export still work; live reads need one.";
  // One poller per scope: its owner is the approved profile's, never typed or stored in a template.
  options($("polling-owner"), [profile ? [profile.owner, profile.owner] : ["", "— needs an approved profile —"]],
    profile?.owner ?? "");
  $("polling-owner").disabled = !profile;
  $("profile-notes").replaceChildren(...(profile ? profileProblems(profile) : []).map((note) => h("li", {}, note)));
}

function setPair(kind, name, value) {
  doc[kind] = doc[kind].filter(([key]) => key !== name);
  if (value !== undefined) doc[kind].push([name, value]);
  renderPairs(kind);
  changed();
}

function renderPairs(kind) {
  const profile = approvedProfile();
  const label = kind === "query" ? "query parameter" : "header";
  const entries = doc[kind].map(([name, value]) => {
    const approved = isApproved(profile, kind, name, value);
    return h("div", { className: "pair" },
      h("code", {}, `${name}: ${value}`),
      h("span", { className: "badge" }, approved ? "from approved profile" : "proposed, not approved"),
      approved ? null : h("button", { type: "button", className: "small", "aria-label": `Remove ${name}`, onclick: () => setPair(kind, name) }, "Remove"));
  });
  if (profile) {
    // An approved profile fixes these values; only offer to restore them.
    const restore = pairsMatch(profile, kind) ? null : h("button", {
      type: "button",
      className: "small",
      onclick: () => {
        doc[kind] = Object.entries(profile[kind] ?? {});
        renderPairs(kind);
        changed();
      },
    }, "Use profile values");
    if (!entries.length && !restore) entries.push(h("p", { className: "muted" }, `The approved profile sends no ${label}s.`));
    $(kind).replaceChildren(...entries, ...(restore ? [restore] : []));
    return;
  }
  const name = h("input", { placeholder: "name", "aria-label": `New ${label} name`, autocomplete: "off", spellcheck: "false" });
  const value = h("input", { placeholder: "value", "aria-label": `New ${label} value`, autocomplete: "off", spellcheck: "false" });
  const add = h("button", {
    type: "button",
    className: "small",
    onclick: () => {
      const key = name.value.trim();
      if (!key) return;
      if (SECRET_NAME.test(key)) return notice("Secrets are never stored in a template. Credentials are provided by the runner.");
      notice("");
      setPair(kind, key, value.value);
    },
  }, `Add ${label}`);
  $(kind).replaceChildren(...entries, h("div", { className: "pair" }, name, value, add));
}

/* ---------- mapping table ---------- */

const destinationGroups = () => {
  const groups = new Map();
  for (const path of config.destinations) {
    const root = path.split(".")[0];
    if (!groups.has(root)) groups.set(root, []);
    groups.get(root).push(path);
  }
  return groups;
};

// A field with no mapping shows a placeholder entry that joins the template on first edit.
function commit(entry) {
  if (!doc.maps.includes(entry)) doc.maps.push(entry);
}

function mappingChanged(entry) {
  commit(entry);
  renderMapping();
  changed();
}

function destinationPicker(entry, key, disabled) {
  const select = h("select", {
    "aria-label": `Destination for ${entry.source}`,
    disabled,
    dataset: { key: `${key}|destination`, role: "destination" },
    onchange: (event) => {
      entry.destination = event.target.value;
      mappingChanged(entry);
    },
  });
  select.append(h("option", { value: "" }, "— not mapped —"));
  for (const [root, paths] of destinationGroups()) {
    select.append(h("optgroup", { label: root }, paths.map((path) => h("option", { value: path }, path))));
  }
  if (entry.destination && !config.destinations.includes(entry.destination)) {
    select.append(h("option", { value: entry.destination }, `${entry.destination} (unknown)`));
  }
  select.value = entry.destination;
  return select;
}

function formatParam(kind, value) {
  if (value === undefined || value === null) return "";
  if (kind === "list") return value.join("\n");
  if (kind === "pairs") return Object.entries(value).map(([name, item]) => `${name} = ${item}`).join("\n");
  if (kind === "json") return JSON.stringify(value);
  return String(value);
}

function paramKind(value) {
  if (Array.isArray(value)) return value.every(isScalar) ? "list" : "json";
  if (isObject(value)) return Object.values(value).every(isScalar) ? "pairs" : "json";
  return typeof value === "number" || typeof value === "boolean" ? typeof value : "string";
}

const scalarType = (value) => {
  if (value === null) return "null";
  return typeof value === "number" || typeof value === "boolean" ? typeof value : "string";
};

function cast(raw, type) {
  if (type === "null") return null;
  if (type === "number") {
    if (!raw.trim() || !Number.isFinite(Number(raw))) throw new Error("needs a number");
    return Number(raw);
  }
  if (type === "boolean") {
    if (raw !== "true" && raw !== "false") throw new Error("needs true or false");
    return raw === "true";
  }
  return raw;
}

// Returns {value} to store or {bad: reason}. A step always keeps every catalog argument.
function parseParam(kind, text, type, optional) {
  const typed = (raw) => cast(raw, type);
  try {
    if (kind === "boolean") return { value: text === "true" };
    if (kind === "number") {
      if (!text.trim() && optional) return { value: null };
      return { value: cast(text, "number") };
    }
    if (kind === "list") return { value: text.split("\n").filter((line) => line !== "").map(typed) };
    if (kind === "pairs") {
      return { value: Object.fromEntries(text.split("\n").filter((line) => line.trim()).map((line) => {
        const at = line.indexOf("=");
        if (at < 0) throw new Error("needs one “key = value” per line");
        return [line.slice(0, at).trim(), typed(line.slice(at + 1).trim())];
      })) };
    }
    if (kind === "json") return { value: JSON.parse(text) };
    return { value: typed(text) };
  } catch (error) {
    return { bad: error instanceof SyntaxError ? "is not valid structured text" : error.message };
  }
}

function paramControl(entry, item, name, example, key) {
  const current = item.args[name];
  const kind = paramKind(example ?? current);
  const collection = kind === "list" || kind === "pairs";
  const first = (value) => Object.values(value ?? {})[0];
  // Logic steps compare or emit any scalar, so their value type is the author's choice.
  const flexible = (collection || kind === "string")
    && config.transforms.find((candidate) => candidate.name === item.name)?.group === "logic";
  let initial;
  if (collection) initial = first(current) ?? first(example) ?? "";
  else initial = current === undefined ? example : current;
  const type = item.types[name] ?? scalarType(flexible || current === undefined ? initial ?? "" : example ?? "");
  const valueType = flexible && current === null ? item.types[name] ?? "null" : type;
  const text = item.raw[name] ?? formatParam(kind, current);
  const update = (raw, asType) => {
    const parsed = parseParam(kind, raw, asType, item.name === "range");
    item.raw[name] = raw;
    delete item.bad[name];
    if (parsed.bad) item.bad[name] = parsed.bad;
    else item.args[name] = parsed.value;
  };
  const props = {
    dataset: { key: `${key}|param|${name}` },
    autocomplete: "off",
    spellcheck: "false",
    value: text,
    disabled: valueType === "null" && kind === "string",
    oninput: (event) => {
      update(event.target.value, valueType);
      commit(entry);
      changed();
    },
  };
  let control;
  if (kind === "boolean") {
    control = h("select", { dataset: props.dataset, onchange: props.oninput });
    options(control, [["true", "true"], ["false", "false"]], text);
  } else if (kind === "list" || kind === "pairs" || kind === "json") {
    control = h("textarea", { ...props, rows: 3 });
  } else {
    control = h("input", { ...props, type: kind === "number" ? "number" : "text", step: kind === "number" ? "any" : undefined });
  }
  const hint = { list: " (one per line)", pairs: " (key = value per line)" }[kind] ?? "";
  const label = name.replaceAll("_", " ");
  let typePicker = null;
  if (flexible) {
    typePicker = h("select", {
      "aria-label": `Value type of ${label}`,
      dataset: { key: `${key}|type|${name}` },
      onchange: (event) => {
        item.types[name] = event.target.value;
        update(item.raw[name] ?? text, event.target.value);
        mappingChanged(entry);
      },
    });
    const choices = [["string", "as text"], ["number", "as number"], ["boolean", "as true / false"]];
    if (kind === "string") choices.push(["null", "empty (no value)"]);
    options(typePicker, choices, valueType);
  }
  return h("div", {}, h("label", {}, `${label}${hint}`, control), typePicker);
}

function transformCell(entry, key, disabled) {
  const steps = entry.transforms.map((item, index) => {
    const known = config.transforms.find((candidate) => candidate.name === item.name);
    const names = [...new Set([...Object.keys(known?.args ?? {}), ...Object.keys(item.args)])];
    const button = (label, text, action, off) => h("button", {
      type: "button",
      className: "small",
      "aria-label": `${label} ${known?.label ?? item.name}`,
      title: label,
      disabled: off || disabled,
      dataset: { key: `${key}|${index}|${label}` },
      onclick: () => {
        action();
        mappingChanged(entry);
      },
    }, text);
    const swap = (other) => () => {
      [entry.transforms[index], entry.transforms[other]] = [entry.transforms[other], entry.transforms[index]];
    };
    return h("li", { className: "step" },
      h("div", { className: "step-head" },
        h("strong", {}, known?.label ?? `${item.name} (unknown)`),
        button("Move up", "↑", swap(index - 1), index === 0),
        button("Move down", "↓", swap(index + 1), index === entry.transforms.length - 1),
        button("Remove transform", "✕", () => entry.transforms.splice(index, 1), false)),
      names.map((name) => paramControl(entry, item, name, known?.args?.[name], `${key}|${index}`)));
  });
  const add = h("select", {
    "aria-label": `Add transform to ${entry.source}`,
    disabled,
    dataset: { key: `${key}|add`, role: "add-transform" },
    onchange: (event) => {
      const chosen = config.transforms.find((item) => item.name === event.target.value);
      if (!chosen) return;
      entry.transforms.push(step(chosen));
      mappingChanged(entry);
    },
  });
  add.append(h("option", { value: "" }, "+ Add transform"));
  const groups = new Map();
  for (const item of config.transforms) {
    if (!groups.has(item.group)) groups.set(item.group, h("optgroup", { label: item.group }));
    groups.get(item.group).append(h("option", { value: item.name }, item.label));
  }
  add.append(...groups.values());
  return [steps.length ? h("ol", { className: "steps" }, steps) : null, add];
}

function resetField(path) {
  const at = doc.maps.findIndex((map) => map.source === path);
  const rest = doc.maps.filter((map) => map.source !== path);
  rest.splice(at < 0 ? rest.length : at, 0, ...structuredClone(baseline.maps.filter((map) => map.source === path)));
  doc.maps = rest;
  if (baseline.overrides.has(path)) doc.overrides.set(path, structuredClone(baseline.overrides.get(path)));
  else doc.overrides.delete(path);
  renderIdentity();
  renderMapping();
  changed();
}

function removeMapping(entry) {
  doc.maps = doc.maps.filter((map) => map !== entry);
  renderMapping();
  changed();
}

function sampleCell(path, index, key, known) {
  if (!known) return h("code", {}, "—");
  const shown = sampleShown(path);
  let value = null;
  if (shown) value = h("code", { dataset: { sample: path } }, show(sampleValue(path)));
  else if (index) value = h("span", { className: "muted" }, "Hidden");
  const toggle = index || isSelected(path) ? null : h("button", {
    type: "button",
    className: "small",
    "aria-label": `${shown ? "Hide" : "Reveal"} sample value: ${path}`,
    dataset: { key: `${key}|reveal`, action: "reveal" },
    onclick: () => {
      if (!revealed.delete(path)) revealed.add(path);
      renderMapping();
    },
  }, shown ? "Hide" : "Reveal sample");
  return h("div", { className: "sample" }, value, toggle);
}

function rowMenu(path, key, items) {
  return h("details", {
    className: "row-menu",
    onkeydown: (event) => {
      if (event.key !== "Escape" || !event.currentTarget.open) return;
      event.currentTarget.open = false;
      event.currentTarget.firstChild.focus();
    },
    // Safari does not focus clicked buttons, so only a focus move elsewhere closes it here.
    onfocusout: (event) => {
      if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) event.currentTarget.open = false;
    },
  },
  h("summary", { "aria-label": `More actions: ${path}`, dataset: { key: `${key}|more` } }, "More"),
  h("div", { role: "group", "aria-label": `More actions: ${path}` }, items));
}

function mappingRow(path, entry, index, known) {
  const field = known ? effective(path) : undefined;
  const excluded = Boolean(field?.exclude);
  const key = `${path}|${index}`;
  const action = (name, label, handler, disabled) => h("button", {
    type: "button",
    className: "small",
    disabled,
    "aria-label": `${label}: ${path}`,
    dataset: { key: `${key}|${name}`, action: name },
    onclick: handler,
  }, label);

  let source;
  if (!known) source = [h("code", {}, path), h("div", { className: "bad" }, "Not in this operation")];
  else if (index) source = [h("span", { className: "muted" }, "↳ also maps "), h("code", {}, path)];
  else {
    source = [
      h("strong", {}, field.label || path),
      field.label ? h("div", {}, h("code", {}, path)) : null,
      h("div", {},
        h("span", { className: "badge" }, field.type),
        field.required ? h("span", { className: "badge" }, "required") : null,
        excluded ? h("span", { className: "badge" }, "excluded") : null,
        doc.identity === path ? h("span", { className: "badge" }, "identity") : null,
        doc.overrides.has(path) ? h("span", { className: "badge" }, "edited") : null),
      field.description ? h("div", { className: "muted" }, field.description) : null,
    ];
  }

  const cell = (label, ...children) => h("td", { dataset: { label } }, ...children);
  const remove = action("remove", "Remove mapping", () => removeMapping(entry), !doc.maps.includes(entry));
  const actions = known && !index ? [
    action("edit", "Edit field", () => openField(path)),
    rowMenu(path, key, [
      action("add-dest", "Add destination", () => {
        // Keep the current placeholder first so the new row is a second destination.
        commit(entry);
        doc.maps.push({ source: path, destination: "", transforms: [] });
        renderMapping();
        changed();
      }, excluded),
      remove,
      action("reset", "Reset field", () => resetField(path)),
    ]),
  ] : remove;
  return h("tr", { className: excluded ? "excluded" : "", dataset: { source: path } },
    cell("Source field", source),
    cell("Sample value", sampleCell(path, index, key, known)),
    cell("Destination", destinationPicker(entry, key, excluded || !known),
      excluded ? h("div", { className: "muted" }, "Excluded fields are not exported.") : null,
      !entry.destination && entry.transforms.length ? h("div", { className: "warn" }, "Choose a destination to keep these transforms.") : null),
    cell("Transforms", transformCell(entry, key, excluded || !known)),
    cell("Canonical result", h("code", { dataset: { result: entry.destination } }, "—")),
    cell("Actions", h("div", { className: "row-actions" }, actions)));
}

function renderMapping() {
  const body = $("mapping-body");
  const focused = document.activeElement?.dataset?.key;
  const bySource = new Map(doc.operation.fields.map((field) => [field.path, []]));
  const orphans = [];
  for (const map of doc.maps) (bySource.get(map.source) ?? orphans).push(map);
  const rows = orphans.map((map) => mappingRow(map.source, map, 0, false));
  for (const [path, entries] of bySource) {
    const list = entries.length ? entries : [{ source: path, destination: "", transforms: [] }];
    rows.push(...list.map((entry, index) => mappingRow(path, entry, index, true)));
  }
  body.replaceChildren(...rows);
  if (focused) {
    const node = [...body.querySelectorAll("[data-key]")].find((item) => item.dataset.key === focused);
    // Rebuilt menus are closed, so focus lands on their toggle.
    (node?.closest(".row-menu")?.firstChild ?? node)?.focus();
  }
  renderMappingCount();
  updateResults();
}

function renderMappingCount() {
  const fields = doc.operation.fields.length;
  const mapped = new Set(doc.maps.filter((map) => map.destination && sourceField(map.source) && !effective(map.source).exclude)
    .map((map) => map.source)).size;
  $("mapping-count").textContent = `${mapped} of ${fields} fields mapped`;
}

function updateResults() {
  const output = preview?.records?.[record];
  const failed = new Set((preview?.errors ?? []).map((error) => error.field));
  for (const node of $("mapping-body").querySelectorAll("[data-result]")) {
    const destination = node.dataset.result;
    node.textContent = show(destination && output ? valueAt(output, destination) : undefined);
    const row = node.closest("tr");
    row.classList.toggle("has-error", failed.has(row.dataset.source) || (Boolean(destination) && failed.has(destination)));
  }
  filterRows();
}

function filterRows() {
  const query = $("field-search").value.trim().toLowerCase();
  const filter = $("field-filter").value;
  let visible = 0;
  for (const row of $("mapping-body").rows) {
    const path = row.dataset.source;
    const field = effective(path);
    const maps = doc.maps.filter((map) => map.source === path);
    const mapped = maps.some((map) => map.destination);
    const text = [path, field?.label, field?.description, ...maps.map((map) => map.destination)].join(" ").toLowerCase();
    const matches = {
      all: true,
      mapped,
      unmapped: !mapped && !field?.exclude,
      required: Boolean(field?.required),
      problem: row.classList.contains("has-error"),
      excluded: Boolean(field?.exclude),
    }[filter];
    row.hidden = !(matches && text.includes(query));
    if (!row.hidden) visible += 1;
  }
  $("mapping-empty").hidden = visible > 0;
}

/* ---------- field overlay ---------- */

function openField(path) {
  dialogPath = path;
  const field = sourceField(path);
  const override = doc.overrides.get(path) ?? {};
  const shown = sampleShown(path) ? show(sampleValue(path)) : "hidden until mapped or revealed";
  $("field-source").textContent = `Source ${path} · ${field.type} · ${field.required ? "required" : "optional"} · sample ${shown}`;
  options($("f-type"), [["", `Same as source (${field.type})`], ...TYPES.map((type) => [type, type])], override.type ?? "");
  $("f-label").value = override.label ?? "";
  $("f-description").value = override.description ?? "";
  $("f-required").value = override.required === undefined ? "" : String(override.required);
  $("f-exclude").checked = Boolean(override.exclude);
  $("f-enum").value = (override.enum ?? []).join("\n");
  $("f-has-default").checked = override.default !== undefined;
  $("f-default").value = override.default ?? "";
  $("f-min").value = override.minimum ?? "";
  $("f-max").value = override.maximum ?? "";
  $("f-pattern").value = override.pattern ?? "";
  $("f-error").textContent = "";
  syncFieldDialog();
  $("field-dialog").showModal();
}

const dialogType = () => $("f-type").value || sourceField(dialogPath).type;

function syncFieldDialog() {
  const type = dialogType();
  const numeric = type === "integer" || type === "number";
  $("f-enum").disabled = type === "array";
  $("f-has-default").disabled = type === "array";
  $("f-default").disabled = type === "array" || !$("f-has-default").checked;
  $("f-min").disabled = !numeric;
  $("f-max").disabled = !numeric;
  $("f-pattern").disabled = type !== "string";
}

function parseScalar(text, type) {
  if (type === "string") return text;
  if (type === "boolean") {
    if (text !== "true" && text !== "false") throw new Error("Boolean values must be true or false.");
    return text === "true";
  }
  const number = text.trim() ? Number(text) : NaN;
  if (type === "integer" ? !Number.isSafeInteger(number) : !Number.isFinite(number)) {
    throw new Error(type === "integer" ? "Values must be whole numbers." : "Values must be numbers.");
  }
  return number;
}

function readFieldDialog() {
  const type = dialogType();
  const override = {};
  if ($("f-label").value.trim()) override.label = $("f-label").value.trim();
  if ($("f-description").value.trim()) override.description = $("f-description").value.trim();
  if ($("f-type").value) override.type = $("f-type").value;
  if ($("f-required").value) override.required = $("f-required").value === "true";
  if ($("f-exclude").checked) override.exclude = true;
  if (!$("f-enum").disabled) {
    const values = $("f-enum").value.split("\n").filter((line) => line.trim()).map((line) => parseScalar(line, type));
    if (values.length) override.enum = values;
  }
  if (!$("f-default").disabled) override.default = parseScalar($("f-default").value, type);
  for (const [id, key] of [["f-min", "minimum"], ["f-max", "maximum"]]) {
    if (!$(id).disabled && $(id).value.trim()) override[key] = parseScalar($(id).value, "number");
  }
  if (override.minimum > override.maximum) throw new Error("Minimum cannot exceed maximum.");
  if (!$("f-pattern").disabled && $("f-pattern").value) override.pattern = $("f-pattern").value;
  return override;
}

function storeOverride(override) {
  if (Object.keys(override).length) doc.overrides.set(dialogPath, override);
  else doc.overrides.delete(dialogPath);
  $("field-dialog").close();
  renderIdentity();
  renderMapping();
  [...$("mapping-body").querySelectorAll('[data-action="edit"]')]
    .find((node) => node.closest("tr").dataset.source === dialogPath)?.focus();
  changed();
}

/* ---------- preview, test, export ---------- */

function errorTable(errors) {
  if (!errors.length) return [];
  return [h("table", {},
    h("thead", {}, h("tr", {}, h("th", {}, "Row"), h("th", {}, "Field"), h("th", {}, "Reason"))),
    h("tbody", {}, errors.slice(0, 200).map((error) =>
      h("tr", {}, h("td", {}, String(error.row ?? "—")), h("td", {}, String(error.field ?? "—")), h("td", {}, String(error.reason ?? error)))))),
  errors.length > 200 ? h("p", { className: "muted" }, `Showing 200 of ${errors.length} errors.`) : null];
}

function renderRecordPicker() {
  const count = Math.min(Math.max(preview?.records?.length ?? 0, sample.rows.length), 200);
  record = Math.max(0, Math.min(record, count - 1));
  options($("record-index"), Array.from({ length: count }, (_, index) => [String(index), `Record ${index + 1}`]), String(record));
}

function renderRecord() {
  const output = preview?.records?.[record];
  let text = "Fix the listed issues to see canonical output.";
  if (output) text = JSON.stringify(output, null, 2);
  else if (preview) text = "No valid canonical record at this position.";
  else if (!previewProblems.length) text = "Paste a valid redacted sample to see canonical output.";
  $("preview-output").textContent = text;
  for (const node of $("mapping-body").querySelectorAll("[data-sample]")) {
    node.textContent = show(sampleValue(node.dataset.sample));
  }
  updateResults();
}

function renderPreview() {
  const errors = preview?.errors ?? [];
  const warnings = [...(preview?.warnings ?? [])];
  if (errors.length) warnings.push("Invalid rows are left out of canonical output, so result numbering can differ from sample numbering.");
  $("issues").replaceChildren(...previewProblems.map((problem) => h("li", {}, problem)));
  $("warnings").replaceChildren(...warnings.map((warning) => h("li", {}, warning)));
  $("row-errors").replaceChildren(...errorTable(errors).filter(Boolean));
  if (previewProblems.length) setStatus(`${previewProblems.length} issue(s) to fix`, "bad");
  else if (sample.error) setStatus("Sample needs attention", "warn");
  else if (!preview) setStatus("Ready — add a sample to preview", "");
  else if (errors.length) setStatus(`${preview.records.length} valid, ${errors.length} row error(s)`, "warn");
  else setStatus(`Preview OK · ${preview.records.length} record(s)`, "good");
  renderRecordPicker();
  renderRecord();
}

function testBlocker() {
  const enabled = config.test_profile;
  if (!enabled) return "Test fetch is off. Restart the editor with --test-profile <profile ID>, a profile granted to your account, to allow a counts-only live read. Credentials are never entered here.";
  if (doc.profile !== enabled) return `Test fetch is enabled only for profile “${enabled}”. Select it, or restart with --test-profile and another ID.`;
  const profile = approvedProfile();
  if (!profile) return "The selected profile is not approved.";
  if (issues().length) return "Fix the listed issues first.";
  return profileProblems(profile)[0] ?? "";
}

function renderExport() {
  const blocker = testBlocker();
  $("test-fetch").disabled = Boolean(blocker);
  $("test-note").textContent = blocker || "Reads the source through the approved profile and returns counts and safe reasons only. Nothing is written.";
  const invalid = issues().length > 0;
  $("export").disabled = invalid;
  $("export-note").textContent = invalid ? "Fix the listed issues before export."
    : exported ? "Review both files. Nothing is installed or scheduled by downloading them."
      : "Validates the template and proposes job snippets for review.";
  $("download-definition").disabled = !exported;
  $("download-job").disabled = !exported;
  $("job-text").hidden = !exported;
  $("job-text").textContent = exported?.job ?? "";
}

async function testFetch() {
  if (testBlocker()) return;
  const current = revision;
  $("test-fetch").disabled = true;
  $("test-result").replaceChildren(h("p", {}, "Reading…"));
  let content;
  try {
    const result = await api("/api/test", { definition: buildDefinition() });
    content = [
      h("p", { className: result.errors.length ? "warn" : "good" }, `Records: ${result.count} · row errors: ${result.errors.length}`),
      h("p", { className: "muted" }, `Transaction ${result.transaction_id}`),
      h("ul", { className: "warn" }, result.warnings.map((warning) => h("li", {}, warning))),
      h("div", { className: "scroll" }, errorTable(result.errors)),
    ];
  } catch (error) {
    content = [h("p", { className: "bad" }, error.message)];
  }
  if (current === revision) $("test-result").replaceChildren(...content);
  renderExport();
}

async function exportTemplate() {
  if (issues().length) return;
  const current = revision;
  $("export").disabled = true;
  notice("");
  try {
    const result = await api("/api/export", { definition: buildDefinition() });
    if (current === revision) exported = result;
  } catch (error) {
    notice(error.message);
  }
  renderExport();
}

function download(name, text, type) {
  const url = URL.createObjectURL(new Blob([text], { type }));
  blobs.add(url);
  const link = h("a", { href: url, download: name });
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => {
    URL.revokeObjectURL(url);
    blobs.delete(url);
  }, 1000);
}

/* ---------- loading ---------- */

function renderAll() {
  revealed.clear();
  readSample();
  renderSettings();
  renderMapping();
  renderDrift();
  renderExport();
  $("compare-operation").disabled = !operations.length;
}

function load(template) {
  doc = template;
  baseline = structuredClone(template);
  drift = null;
  exported = null;
  preview = null;
  record = 0;
  dirty = false;
  revision += 1;
  $("test-result").replaceChildren();
  notice("");
  renderAll();
  schedulePreview();
}

async function loadDemo() {
  if (dirty && !confirm("Replace the current template? Undownloaded changes are lost.")) return;
  const { spec, sample: rows, definition } = config.example;
  $("spec-text").value = spec;
  $("spec-sample").checked = false;
  $("spec-file").value = "";
  $("sample").value = rows;
  $("demo-banner").hidden = false;
  $("import-section").open = false;
  $("settings-section").open = false;
  load(fromDefinition(definition));
  await discover();
}

async function openTemplate(event) {
  const [file] = event.target.files;
  event.target.value = "";
  if (!file) return;
  if (dirty && !confirm("Replace the current template? Undownloaded changes are lost.")) return;
  try {
    if (file.size > MAX_BODY) throw new Error("The file is too large.");
    const text = await file.text();
    if (!session) return;
    let parsed;
    try {
      parsed = JSON.parse(text);
    } catch {
      throw new Error("The file is not valid JSON.");
    }
    const template = fromDefinition(parsed);
    if (!$("demo-banner").hidden) {
      $("demo-banner").hidden = true;
      $("sample").value = "";
      $("spec-text").value = "";
      operations = [];
      renderOperations();
    }
    load(template);
  } catch (error) {
    notice(error.message);
  }
}

async function uploadSpec(event) {
  const [file] = event.target.files;
  if (!file) return;
  if (file.size > MAX_BODY) return notice("The file is too large (2 MiB limit).");
  const text = await file.text();
  if (!session) return;
  $("spec-text").value = text;
  await discover();
}

function bind() {
  const input = (id, apply, type = "input") => $(id).addEventListener(type, (event) => {
    if (!doc) return;
    apply(event.target.value);
    changed();
  });
  const number = (text) => (text.trim() ? Number(text) : NaN);

  input("template-id", (value) => { doc.id = value; });
  input("template-version", (value) => { doc.version = value; });
  input("identity", (value) => {
    doc.identity = value;
    renderMapping();
  }, "change");
  input("profile", (value) => {
    const custom = value === PROPOSE;
    $("profile-custom-label").hidden = !custom;
    doc.profile = custom ? $("profile-custom").value : value;
    const profile = approvedProfile();
    if (profile) fillFromProfile(doc, profile);
    $("operation-path").value = doc.operation.path;
    renderRequest();
  }, "change");
  input("profile-custom", (value) => { doc.profile = value; });
  input("operation-path", (value) => {
    if (fromSample(doc.operation)) doc.operation.path = value.trim();
  });
  input("timeout", (value) => { doc.timeout = number(value); });
  input("rate", (value) => { doc.rate = number(value); });
  input("max-pages", (value) => { doc.pagination.max_pages = number(value); });
  input("page-mode", (value) => {
    doc.pagination.mode = value;
    renderPaging();
  }, "change");
  input("page-param", (value) => { doc.pagination.parameter = value.trim(); });
  input("page-next", (value) => { doc.pagination.next = value.trim(); });

  for (const link of document.querySelectorAll(".sections a")) {
    link.addEventListener("click", () => {
      const target = $(link.hash.slice(1));
      if (target.tagName === "DETAILS") target.open = true;
    });
  }
  document.addEventListener("click", (event) => {
    for (const menu of document.querySelectorAll(".row-menu[open]")) {
      if (!menu.contains(event.target)) menu.open = false;
    }
  });
  $("own-spec").addEventListener("click", () => {
    if ($("spec-text").value === config.example.spec) {
      $("spec-text").value = "";
      $("spec-file").value = "";
      operations = [];
      renderOperations();
    }
    $("import-section").open = true;
    $("spec-text").focus();
  });
  $("lock").addEventListener("click", () => {
    // Sent while the session is still held; the page is cleared whether or not the server answers.
    api("/api/lock", {});
    lock("You locked the editor.");
  });
  $("load-demo").addEventListener("click", loadDemo);
  $("open-template").addEventListener("change", openTemplate);
  $("spec-file").addEventListener("change", uploadSpec);
  $("discover").addEventListener("click", discover);
  $("use-operation").addEventListener("click", startTemplate);
  $("compare-operation").addEventListener("click", compareOperation);
  $("apply-remap").addEventListener("click", applyRemap);
  $("cancel-remap").addEventListener("click", () => {
    drift = null;
    renderDrift();
  });
  $("field-search").addEventListener("input", () => doc && filterRows());
  $("field-filter").addEventListener("change", () => doc && filterRows());
  $("sample").addEventListener("input", () => doc && schedulePreview());
  $("record-index").addEventListener("change", (event) => {
    record = Number(event.target.value);
    renderRecord();
  });

  $("f-type").addEventListener("change", syncFieldDialog);
  $("f-has-default").addEventListener("change", syncFieldDialog);
  $("field-form").addEventListener("submit", (event) => {
    event.preventDefault();
    try {
      storeOverride(readFieldDialog());
    } catch (error) {
      $("f-error").textContent = error.message;
    }
  });
  $("f-clear").addEventListener("click", () => storeOverride({}));
  $("f-cancel").addEventListener("click", () => $("field-dialog").close());

  $("test-fetch").addEventListener("click", testFetch);
  $("export").addEventListener("click", exportTemplate);
  $("download-definition").addEventListener("click", () => {
    if (!exported) return;
    download(`${exported.definition.id}.json`, `${JSON.stringify(exported.definition, null, 2)}\n`, "application/json");
    dirty = false;
  });
  $("download-job").addEventListener("click", () => {
    if (exported) download(`${exported.definition.id}-job-proposal.txt`, exported.job, "text/plain");
  });

  window.addEventListener("beforeunload", (event) => {
    if (dirty) event.preventDefault();
  });
}

async function start() {
  if (!session) return; // the locked card already says what to do
  try {
    config = await api("/api/config");
    const until = Date.now() + config.expires_in * 1000;
    const expire = () => lock("The 30-minute session expired.");
    setTimeout(expire, until - Date.now());
    // A timer can stall while the host sleeps, so check the clock when the page is seen again.
    document.addEventListener("visibilitychange", () => {
      if (Date.now() >= until) expire();
    });
    $("locked").hidden = true;
    document.body.append($("app").content);
    bind();
    await loadDemo();
  } catch (error) {
    lock(`The editor could not start: ${error.message}`);
  }
}

// A printed address pasted into this tab only changes the fragment: drop it, it unlocks nothing here.
window.addEventListener("hashchange", () => {
  if (location.hash.startsWith("#session=")) takeSession();
});
// Leaving the page must not keep it, unlocked, in the back/forward cache.
window.addEventListener("pagehide", () => lock("This page was left."));

start();
