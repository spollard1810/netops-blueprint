// Node-RED (docs/flows.md). Secrets come from the environment (services/nodered.yaml), never from this file.
const { timingSafeEqual, createHash } = require("node:crypto");
const git = require("./git");
const netops = require("./netops");
const people = require("./people");

const digest = (text) => createHash("sha256").update(String(text)).digest();
const allowed = digest(`Bearer ${process.env.FLOWS_TOKEN}`);

module.exports = {
  uiPort: 1880,
  flowFile: git.FILE,
  flowFilePretty: true, // one line per value, so that Git shows what changed
  storageModule: git.storage,
  credentialSecret: process.env.FLOWS_SECRET,
  contextStorage: { default: { module: "localfilesystem" } },

  // People
  adminAuth: people.auth,
  editorTheme: {
    page: { title: "NetOps flows" },
    header: { title: "NetOps flows" },
    login: { message: people.message },
    projects: { enabled: false },
    tours: false,
  },
  telemetry: { enabled: false },

  // Webhooks: an "http in" node with the address /syslog answers at /hook/syslog, and only with the token.
  httpNodeRoot: "/hook",
  httpNodeMiddleware: (request, response, next) =>
    timingSafeEqual(digest(request.headers.authorization), allowed) ? next() : response.sendStatus(401),
  apiMaxLength: "2mb",

  // What a flow may use: the nodes in this image, NetBox (reading) and the port actions. No shell, no files.
  functionGlobalContext: { netops },
  functionExternalModules: false,
  externalModules: {
    autoInstall: false,
    palette: { allowInstall: false, allowUpdate: false, allowUpload: false },
    modules: { allowInstall: false },
  },
  nodesExcludes: ["90-exec.js", "10-file.js", "23-watch.js"],
  logging: { console: { level: "info", metrics: false, audit: false } },
};
