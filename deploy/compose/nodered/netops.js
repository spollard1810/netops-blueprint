// What flows can use, in a function node:  const netops = global.get("netops");
//   await netops.netbox("dcim/devices/?name=access-01")                          read NetBox; its answer
//   await netops.action("port_show", { switch: "access-01", port: "Gi..." })     start a port action and wait for the end
// The "Port action" block in the palette does the second one without code. The rules for actions are in the job
// (docs/actions.md); here is only a brake, so that a loop in a flow does not fill the queue, and so that a change whose
// outcome nobody knows is not sent again.
const { createHmac } = require("node:crypto");
const { closeSync, fsyncSync, openSync, readFileSync, renameSync, writeFileSync } = require("node:fs");
const own = require("./own");

const SEMAPHORE = own("FLOWS_SEMAPHORE_TOKEN");
const NETBOX = own("FLOWS_NETBOX_TOKEN");
const KEY = own("FLOWS_SECRET");
const POLL = Number(own("FLOWS_POLL", 3000));
const ACTIONS = ["port_show", "port_bounce"]; // a description comes from NetBox, power and cable tests need a person
const HOURLY = 60;
const HOUR = 3600 * 1000;
const PAUSE = 10 * 60 * 1000; // the same action on the same port
const DONE = ["success", "error", "stopped"];
const DATA = "/data"; // Node-RED's own volume
const RECORD = `${DATA}/brake.json`; // keyed hashes and times: no switch or port

// Nothing an answer says goes into an error or the log: a server or proxy may send back what it got, the login included.
async function ask(url, token, body) {
  const { pathname } = new URL(url);
  let reply, text;
  try {
    reply = await fetch(url, {
      method: body ? "POST" : "GET",
      headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
      body: body && JSON.stringify(body),
      redirect: "error",
      signal: AbortSignal.timeout(30000),
    });
    text = await reply.text();
  } catch {
    throw new Error(`${pathname}: no usable answer (unreachable, too slow or redirected)`);
  }
  if (!reply.ok) throw Object.assign(new Error(`${pathname}: ${reply.status}`), { status: reply.status });
  if (token && text.includes(token)) throw new Error(`${pathname}: the answer repeats the login; not used`);
  try {
    return JSON.parse(text);
  } catch {
    throw new Error(`${pathname}: not a JSON answer`);
  }
}

const semaphore = (path, body) => ask(`http://semaphore:3000/api${path}`, SEMAPHORE, body);
const netbox = (path) => ask(`http://netbox:8080/api/${path.replace(/^\//, "")}`, NETBOX);

function load() {
  try {
    const list = JSON.parse(readFileSync(RECORD, "utf8"));
    if (Array.isArray(list) && list.every((one) => typeof one?.key === "string" && Number.isFinite(one.at))) return list;
  } catch (problem) {
    if (problem.code === "ENOENT") return [];
  }
  throw new Error(`${RECORD} cannot be read: nothing is started until a person has looked (docs/flows.md)`);
}

// Written next to it, synced and renamed: a restart or a power cut leaves the old record or the new one.
function save(list) {
  writeFileSync(`${RECORD}.new`, JSON.stringify(list), { mode: 0o600, flush: true });
  renameSync(`${RECORD}.new`, RECORD);
  const folder = openSync(DATA, "r");
  try {
    fsyncSync(folder);
  } finally {
    closeSync(folder);
  }
}

// `writes`: the job may change the port. Such a start stays `open` until its end is known, and while it is open the same
// action on that port is not sent again: after a lost answer or a restart nobody here knows what the switch did.
function brake(action, writes) {
  const now = Date.now();
  const kept = load().filter((one) => one.open || now - one.at < HOUR);
  const entry = { key: createHmac("sha256", KEY).update(action).digest("hex"), at: now };
  const same = kept.filter((one) => one.key === entry.key);
  if (same.some((one) => one.open)) {
    throw new Error("the same action on this port has no known outcome: it is not sent again (docs/flows.md)");
  }
  if (same.some((one) => now - one.at < PAUSE)) throw new Error("the same action ran on this port just now");
  if (kept.filter((one) => now - one.at < HOUR).length >= HOURLY) {
    throw new Error(`${HOURLY} actions in an hour: stopped, look for a loop in the flows`);
  }
  if (writes) entry.open = true;
  save([...kept, entry]); // before anything is sent
  return entry;
}

// The outcome is known.
function settle(entry) {
  if (!entry.open) return;
  const list = load();
  const one = list.find((other) => other.key === entry.key && other.at === entry.at);
  if (!one) return;
  delete one.open;
  save(list);
}

// Return only the named display task, never an entire playbook log.
function portDetails(output) {
  const lines = output.split(/\r?\n/);
  const start = lines.findIndex((line) => line.startsWith("TASK [Show the port]"));
  if (start === -1) return null;
  const end = lines.findIndex((line, index) => index > start && /^(?:TASK \[|PLAY )/.test(line));
  const body = lines.slice(start + 1, end === -1 ? undefined : end).join("\n");
  const record = body.match(/\{[\s\S]*\}/);
  if (!record) return null;
  let details;
  try {
    details = JSON.parse(record[0]).msg;
  } catch {
    return null; // the parser's error would quote the output
  }
  if (!details || Array.isArray(details) || typeof details !== "object" || !Object.keys(details).length ||
      !Object.values(details).every((rows) => Array.isArray(rows) && rows.every((line) => typeof line === "string"))) {
    return null;
  }
  return details;
}

async function action(name, { switch: asset, port }) {
  if (!ACTIONS.includes(name)) throw new Error("a flow can show a port or restart it, nothing else (docs/flows.md)");
  const project = (await semaphore("/projects")).find((one) => one.name === "NetOps actions");
  if (!project) throw new Error("Semaphore does not show the project NetOps actions to the account flows");
  const template = (await semaphore(`/project/${project.id}/templates`)).find((one) => one.name === name);
  if (!template) throw new Error(`there is no action ${name}`);
  const writes = name !== "port_show";
  const entry = brake(`${name} ${asset} ${port}`, writes);
  const tasks = `/project/${project.id}/tasks`;
  let task;
  try {
    task = await semaphore(tasks, {
      template_id: template.id,
      environment: JSON.stringify({ asset, interface: port }),
      message: `flow: ${name} ${asset} ${port}`,
    });
    if (!Number.isSafeInteger(task?.id)) throw new Error(`${tasks}: no task number in the answer`);
  } catch (problem) {
    // 4xx: Semaphore turned it down, so there is no job. Anything else: there may be one.
    if (problem.status >= 400 && problem.status < 500) settle(entry);
    else if (writes) problem.message += "; the job may have started and is not sent again";
    throw problem;
  }
  let status = task.status;
  for (let tries = 0; !DONE.includes(status); tries++) {
    if (tries > 300) throw new Error(`${name} on ${asset} ${port} is still running (task ${task.id})`);
    await new Promise((resolve) => setTimeout(resolve, POLL));
    // Reading sends nothing to a switch, so a read that fails is tried again.
    status = await semaphore(`${tasks}/${task.id}`).then((now) => now.status, () => status);
  }
  settle(entry);
  const result = { status, task: task.id };
  if (status === "success" && name !== "port_show") return result;
  let output;
  for (let attempt = 0; attempt < 10; attempt++) {
    const rows = await semaphore(`${tasks}/${task.id}/output`);
    output = (rows || []).map((line) => line.output).join("\n").replace(/\x1b\[[0-9;]*m/g, "");
    if (status !== "success" || output.includes("PLAY RECAP")) break;
    await new Promise((resolve) => setTimeout(resolve, POLL));
  }
  if (status === "success") {
    const details = portDetails(output);
    if (!details) throw new Error(`No port details returned (task ${task.id})`);
    return { ...result, details };
  }
  const reason = output.match(/refused: (.*?)(?:"|\\n|$)/m);
  throw new Error(reason ? `refused: ${reason[1].slice(0, 200)}` : `${name} did not work (task ${task.id})`);
}

module.exports = { action, netbox };
