// Node-RED (docs/flows.md). Its logins come from services/nodered.yaml through own.js, never from this file.
const { timingSafeEqual, createHash } = require("node:crypto");
const git = require("./git");
const netops = require("./netops");
const own = require("./own");
const people = require("./people");

const digest = (text) => createHash("sha256").update(String(text)).digest();
const allowed = digest(`Bearer ${own("FLOWS_TOKEN")}`);

// Whether a call from outside has the token. The token stays here: a flow gets the request without it.
function trusted(request) {
  const right = timingSafeEqual(digest(request.headers.authorization), allowed);
  delete request.headers.authorization;
  request.rawHeaders = request.rawHeaders.map((text, at, all) =>
    at % 2 && all[at - 1].toLowerCase() === "authorization" ? "" : text,
  );
  return right;
}

module.exports = {
  uiPort: 1880,
  flowFile: git.FILE,
  flowFilePretty: true, // one line per value, so that Git shows what changed
  storageModule: git.storage,
  credentialSecret: own("FLOWS_SECRET"),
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

  // Webhooks: an "http in" node with the address /syslog answers at /hook/syslog, and only with the token. So does a
  // "websocket in" node.
  httpNodeRoot: "/hook",
  httpNodeMiddleware: (request, response, next) => (trusted(request) ? next() : response.sendStatus(401)),
  webSocketNodeVerifyClient: ({ req }) => trusted(req),
  apiMaxLength: "2mb",

  // What a flow may use: the nodes in this image, NetBox (reading) and the port actions. No shell, no files.
  nodesDir: __dirname, // with node_modules from package.json
  functionGlobalContext: { netops },
  functionExternalModules: false,
  externalModules: {
    autoInstall: false,
    palette: { allowInstall: false, allowUpdate: false, allowUpload: false },
    modules: { allowInstall: false },
  },
  nodesExcludes: ["90-exec.js", "10-file.js", "23-watch.js"],
  // The company's web proxy, for the nodes that call out.
  proxyOptions: {
    env: { http_proxy: own("http_proxy", ""), https_proxy: own("https_proxy", ""), no_proxy: process.env.no_proxy },
  },
  logging: { console: { level: "info", metrics: false, audit: false } },
};
