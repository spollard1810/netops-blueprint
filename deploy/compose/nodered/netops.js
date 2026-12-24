// What flows can use, in a function node:  const netops = global.get("netops");
//   await netops.netbox("dcim/devices/?name=access-01")                          read NetBox; its answer
//   await netops.action("port_show", { switch: "access-01", port: "Gi..." })     start a port action and wait for the end
// The "Port action" block in the palette does the second one without code. The rules for actions are in the job
// (docs/actions.md); here is only a brake, so that a loop in a flow does not fill the queue.
const HOURLY = 60;
const PAUSE = 10 * 60 * 1000; // the same action on the same port
const DONE = ["success", "error", "stopped"];

let started = [];

async function ask(url, token, body) {
  const reply = await fetch(url, {
    method: body ? "POST" : "GET",
    headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
    body: body && JSON.stringify(body),
    signal: AbortSignal.timeout(30000),
  });
  const text = await reply.text();
  if (!reply.ok) throw new Error(`${new URL(url).pathname}: ${reply.status} ${text.slice(0, 200)}`);
  return JSON.parse(text);
}

const semaphore = (path, body) => ask(`http://semaphore:3000/api${path}`, process.env.FLOWS_SEMAPHORE_TOKEN, body);
const netbox = (path) => ask(`http://netbox:8080/api/${path.replace(/^\//, "")}`, process.env.FLOWS_NETBOX_TOKEN);

function brake(key) {
  const now = Date.now();
  started = started.filter((one) => now - one.at < 3600 * 1000);
  if (started.some((one) => one.key === key && now - one.at < PAUSE)) throw new Error("the same action ran on this port just now");
  if (started.length >= HOURLY) throw new Error(`${HOURLY} actions in an hour: stopped, look for a loop in the flows`);
  started.push({ key, at: now });
}

async function action(name, { switch: asset, port, text }) {
  const project = (await semaphore("/projects")).find((one) => one.name === "NetOps actions");
  if (!project) throw new Error("Semaphore does not show the project NetOps actions to the account flows");
  const template = (await semaphore(`/project/${project.id}/templates`)).find((one) => one.name === name);
  if (!template) throw new Error(`there is no action ${name}`);
  brake(`${name} ${asset} ${port}`);
  const answers = { asset, interface: port, ...(text === undefined ? {} : { text }) };
  const tasks = `/project/${project.id}/tasks`;
  const task = await semaphore(tasks, {
    template_id: template.id,
    environment: JSON.stringify(answers),
    message: `flow: ${name} ${asset} ${port}`,
  });
  let status = task.status;
  for (let tries = 0; !DONE.includes(status); tries++) {
    if (tries > 300) throw new Error(`${name} on ${asset} ${port} is still running (task ${task.id})`);
    await new Promise((resolve) => setTimeout(resolve, Number(process.env.FLOWS_POLL || 3000)));
    status = (await semaphore(`${tasks}/${task.id}`)).status;
  }
  if (status === "success") return { status, task: task.id };
  const output = ((await semaphore(`${tasks}/${task.id}/output`)) || []).map((line) => line.output).join("\n");
  const reason = output.match(/refused: (.*?)(?:"|\\n|$)/m);
  throw new Error(reason ? `refused: ${reason[1]}` : `${name} did not work (task ${task.id})`);
}

module.exports = { action, netbox };
