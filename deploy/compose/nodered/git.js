// The flows are a file in Gitea (repository network/flows). Pressing Deploy makes a commit in the name of whoever pressed it;
// what somebody merges in Gitea goes live here within a minute. When both happen at once, both stay. Only where they changed
// the same lines one gives way: the merged version runs, because somebody reviewed it, and the deploy waits in a branch.
const { execFile, execFileSync } = require("node:child_process");
const { appendFileSync, existsSync, readFileSync, renameSync, rmSync } = require("node:fs");
const { promisify } = require("node:util");
const local = require("@node-red/runtime/lib/storage/localfilesystem");
const own = require("./own");

const DATA = "/data";
const FOLDER = `${DATA}/flows`;
const FILE = `${FOLDER}/flows.json`;
const config = Object.entries({
  "http.extraHeader": `Authorization: token ${own("FLOWS_GIT_TOKEN")}`,
  // A deploy counts when it is on the disk. Otherwise a power cut soon after leaves empty files, and git refuses every later one.
  "core.fsync": "all",
  // When Gitea stops answering, git gives up before the time limit below, which would leave a part of it running.
  "http.lowSpeedLimit": "1",
  "http.lowSpeedTime": "20",
});
const env = {
  ...process.env,
  GIT_TERMINAL_PROMPT: "0",
  GIT_CONFIG_COUNT: String(config.length),
  ...Object.fromEntries(config.map(([key], at) => [`GIT_CONFIG_KEY_${at}`, key])),
  ...Object.fromEntries(config.map(([, value], at) => [`GIT_CONFIG_VALUE_${at}`, value])),
  GIT_AUTHOR_NAME: "NetOps flows",
  GIT_AUTHOR_EMAIL: "flows@netops.internal",
  GIT_COMMITTER_NAME: "NetOps flows",
  GIT_COMMITTER_EMAIL: "flows@netops.internal",
};
const git = async (...args) =>
  (await promisify(execFile)("git", ["-C", FOLDER, ...args], { env, timeout: 30000, maxBuffer: 2 ** 26 })).stdout.trim();

if (!existsSync(`${FOLDER}/.git`)) {
  // Without the flows there is nothing to run: stop, and Docker tries again. The clone moves to its place when it is complete:
  // half of one, after a stop while Gitea is slow, would pass for a repository without flows from then on.
  const first = `${DATA}/first`;
  rmSync(first, { recursive: true, force: true });
  const clone = ["clone", "-q", "--no-checkout", "--branch", "main", own("FLOWS_REMOTE"), first];
  execFileSync("git", clone, { env, stdio: "inherit" });
  // Logins typed into nodes are encrypted next to the flows and stay on this server.
  appendFileSync(`${first}/.git/info/exclude`, "*\n!flows.json\n");
  renameSync(`${first}/.git`, `${FOLDER}/.git`);
}
// A git that a restart cut short leaves its lock behind, and no deploy would get a commit again.
execFileSync("find", [`${FOLDER}/.git`, "-name", "*.lock", "-delete"]);

const warn = (what) => (error) =>
  console.warn(`[git] ${what}: ${String(error.stderr || error.message || error.code).trim()}`);

function usable(text) {
  try {
    return Array.isArray(JSON.parse(text));
  } catch {
    return false;
  }
}

async function commit(name) {
  await git("add", "flows.json");
  if (!(await git("diff", "--cached", "--name-only"))) return;
  const author = name.replace(/[<>\n]/g, "") || "unknown";
  await git("commit", "-q", "-m", `Deploy by ${author}`, `--author=${author} <${author}@flows>`);
}

// One version out of what is in Gitea and the deploys that are not there yet; none when both changed the same lines.
async function together(theirs, mine) {
  if (!(await git("rev-list", "-n1", `${theirs}..${mine}`))) return theirs;
  const tree = await git("merge-tree", "--write-tree", theirs, mine).catch((error) => {
    if (error.code !== 1) throw error; // 1: the same lines
  });
  // Lines that do not clash can still be nonsense together.
  if (!tree || !usable(await git("show", `${tree}:flows.json`))) return null;
  return git("commit-tree", tree, "-p", theirs, "-p", mine, "-m", "Deployed and merged at the same time");
}

async function take() {
  const { flows: runtime } = require("node-red").runtime;
  const { rev } = await runtime.getFlows({});
  const mine = await git("rev-parse", "HEAD");
  const theirs = await git("rev-parse", "origin/main");
  if (!usable(await git("show", `${theirs}:flows.json`)))
    throw new Error("flows.json is no list of blocks. What runs stays until somebody repairs it there");
  const both = await together(theirs, mine);
  const user = { username: "Gitea", commit: both || theirs, aside: both ? null : `deploy-${mine.slice(0, 10)}` };
  const flows = JSON.parse(await git("show", `${user.commit}:flows.json`));
  // Node-RED refuses this if somebody deployed since `rev`. The next round has that deploy, too.
  await runtime.setFlows({ flows: { flows, rev }, deploymentType: "nodes", user });
  console.log(`[git] running ${user.commit.slice(0, 10)} from Gitea`);
  if (user.aside) console.warn(`[git] a deploy changed the same lines as that version: it waits in the branch ${user.aside}`);
}

async function exchange() {
  await git("fetch", "-q", "origin", "main");
  if (await git("rev-list", "-n1", "HEAD..origin/main")) await take();
  if (await git("rev-list", "-n1", "origin/main..HEAD")) await git("push", "-q", "origin", "HEAD:main");
  const aside = await git("for-each-ref", "--format=%(refname:short)", "refs/heads/deploy-*");
  for (const branch of aside.split("\n").filter(Boolean)) {
    await git("push", "-q", "origin", branch);
    await git("branch", "-q", "-D", branch);
  }
}

let last = Promise.resolve();
const inTurn = (work) => {
  last = last.then(work, work);
  return last;
};

// Who is signed in stays in memory: a file with it would open the editor to whoever reads the file.
const { getSessions, saveSessions, ...files } = local;
rmSync(`${DATA}/.sessions.json`, { force: true });

// Node-RED calls these one at a time, so nobody deploys while a version from Gitea takes its place.
const storage = {
  ...files,
  async getFlows() {
    // A restart in the middle of a deploy: a whole file only lacks its commit, half a one gives way to the last commit.
    const whole = existsSync(FILE) && usable(readFileSync(FILE, "utf8"));
    await (whole ? commit("unknown") : git("reset", "-q", "--hard")).catch(warn("no commit"));
    return local.getFlows();
  },
  async saveFlows(flows, user) {
    if (user?.commit) {
      if (user.aside) await git("branch", "-f", user.aside);
      return git("reset", "-q", "--hard", user.commit);
    }
    await local.saveFlows(flows, user);
    await commit(user?.username || "unknown").catch((error) => {
      // The editor says that it failed, so it must not run after the next restart either.
      renameSync(`${FOLDER}/.flows.json.backup`, FILE);
      throw error;
    });
    // A Gitea that is down must not stop anybody from deploying: the next round pushes.
    inTurn(exchange).catch(warn("not in Gitea yet"));
  },
};

setInterval(() => inTurn(exchange).catch(warn("Gitea")), Number(own("FLOWS_EVERY", 60)) * 1000).unref();

module.exports = { FILE, storage };
