// The flows are a file in Gitea (repository network/flows). Pressing Deploy makes a commit in the name of whoever pressed it;
// what somebody merges in Gitea goes live here within a minute. If both happen at once, the deployed version wins in the
// lines that differ, and the other one stays in the history.
const { execFile, execFileSync } = require("node:child_process");
const { existsSync, readFileSync } = require("node:fs");
const { promisify } = require("node:util");
const local = require("@node-red/runtime/lib/storage/localfilesystem");

const FOLDER = "/data/flows";
const FILE = `${FOLDER}/flows.json`;
const REMOTE = process.env.FLOWS_REMOTE;
const env = {
  ...process.env,
  GIT_TERMINAL_PROMPT: "0",
  GIT_CONFIG_COUNT: "1",
  GIT_CONFIG_KEY_0: "http.extraHeader",
  GIT_CONFIG_VALUE_0: `Authorization: token ${process.env.FLOWS_GIT_TOKEN}`,
  GIT_COMMITTER_NAME: "NetOps flows",
  GIT_COMMITTER_EMAIL: "flows@netops.internal",
};
const git = async (...args) =>
  (await promisify(execFile)("git", ["-C", FOLDER, ...args], { env, timeout: 30000 })).stdout.trim();

if (!existsSync(`${FOLDER}/.git`)) {
  // Without the flows there is nothing to run: stop, and Docker tries again.
  execFileSync("git", ["clone", "-q", "--branch", "main", REMOTE, FOLDER], { env, stdio: "inherit" });
  // Logins typed into nodes are encrypted next to the flows and stay on this server.
  execFileSync("sh", ["-c", `printf '%s\\n' '*' '!flows.json' >> ${FOLDER}/.git/info/exclude`]);
}

let waiting = Promise.resolve();
// One after the other: a deploy during a fetch waits.
const inTurn = (work) => {
  waiting = waiting.then(work, work);
  return waiting;
};
const warn = (what) => (error) => console.warn(`[git] ${what}: ${String(error.stderr || error.message).trim()}`);

let live = null; // the version Node-RED runs

async function commit(name) {
  await git("add", "flows.json");
  if (!(await git("diff", "--cached", "--name-only"))) return;
  const author = name.replace(/[<>\n]/g, "") || "unknown";
  await git("commit", "-q", "-m", `Deploy by ${author}`, `--author=${author} <${author}@flows>`);
  live = await git("rev-parse", "HEAD:flows.json");
}

async function exchange() {
  await git("fetch", "-q", "origin", "main");
  await git("rebase", "-q", "-X", "theirs", "origin/main").catch(async (error) => {
    await git("rebase", "--abort");
    throw error;
  });
  if (await git("rev-list", "-n1", "origin/main..HEAD")) await git("push", "-q", "origin", "HEAD:main");
  const now = await git("rev-parse", "HEAD:flows.json");
  if (now === live) return;
  JSON.parse(readFileSync(FILE, "utf8")); // a broken file never replaces what runs
  if (live !== null) {
    await require("node-red").runtime.flows.setFlows({ flows: {}, deploymentType: "reload" });
    console.log(`[git] running ${now.slice(0, 10)} from Gitea`);
  }
  live = now;
}

const storage = {
  ...local,
  async saveFlows(flows, user) {
    await local.saveFlows(flows, user);
    // A Gitea that is down must not stop anybody from deploying: the next round pushes.
    inTurn(() => commit(user?.username || "unknown").then(exchange)).catch(warn("not in Gitea yet"));
  },
};

inTurn(async () => (live = await git("rev-parse", "HEAD:flows.json"))).catch(warn("cannot read the flows"));
setInterval(() => inTurn(exchange).catch(warn("Gitea")), Number(process.env.FLOWS_EVERY || 60) * 1000).unref();

module.exports = { FILE, storage };
