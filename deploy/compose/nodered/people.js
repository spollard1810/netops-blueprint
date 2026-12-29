// Who may open the editor. automation/access.yml decides, as everywhere: a privileged account changes flows, an operator looks
// at them, everybody else is refused. Who somebody is, Okta says once it is on (sh setup.sh okta on); until then their name
// and password in Gitea. The local `admin` is for the first day and works only without Okta.
const { readFileSync } = require("node:fs");
const { Agent } = require("node:https");
const { timingSafeEqual, createHash } = require("node:crypto");
const yaml = require("js-yaml");
const own = require("./own");

const ACCESS = "/srv/automation/access.yml";
const digest = (text) => createHash("sha256").update(String(text)).digest();

function rights(name) {
  const people = Object.values(yaml.load(readFileSync(ACCESS, "utf8")).people || {});
  const has = (role) =>
    people.some((person) => person[role] && String(person[role]).toLowerCase() === name.toLowerCase());
  return has("privileged") ? "*" : has("operator") ? "read" : null;
}

const known = (name) => (rights(name) ? { username: name, permissions: rights(name) } : null);

async function gitea(name, password) {
  const reply = await fetch("http://gitea:3000/api/v1/user", {
    headers: { Authorization: `Basic ${Buffer.from(`${name}:${password}`).toString("base64")}` },
    signal: AbortSignal.timeout(10000),
  });
  if (!reply.ok) return false;
  // Gitea takes a token for a password, too. Then it does not look at the name and answers for the owner of the token: for
  // somebody else, or for no person at all when a workflow asks. So the answer decides, not that there is one.
  const { login } = await reply.json();
  return typeof login === "string" && login.toLowerCase() === name.toLowerCase();
}

const okta = own("FLOWS_OKTA_CLIENT_ID", "");
const first = digest(own("FLOWS_ADMIN_PW"));
const local = {
  type: "credentials",
  users: async (name) => (name === "admin" ? { username: name, permissions: "*" } : known(name)),
  authenticate: async (name, password) => {
    if (name === "admin") return timingSafeEqual(digest(password), first) ? { username: name, permissions: "*" } : null;
    return known(name) && (await gitea(name, password)) ? known(name) : null;
  },
};

function oidc() {
  const endpoints = JSON.parse(own("FLOWS_OKTA_ENDPOINTS"));
  const { Strategy } = require("passport-openidconnect");
  // The library ends all of Node-RED when userInfoURL answers with something else than JSON, such as a page of the company's
  // proxy. Here that is an error of this one sign-in.
  class Okta extends Strategy {
    constructor(...all) {
      super(...all);
      const get = this._oauth2.get.bind(this._oauth2);
      this._oauth2.get = (url, token, done) =>
        get(url, token, (problem, body) => {
          try {
            if (!problem) JSON.parse(body).sub;
          } catch {
            problem = new Error("no JSON");
          }
          done(problem, body);
        });
    }
  }
  return {
    type: "strategy",
    strategy: {
      name: "openidconnect",
      label: "Sign in with Okta",
      strategy: Okta,
      options: {
        ...endpoints, // issuer, authorizationURL, tokenURL, userInfoURL
        // The name is always at userInfoURL. In the ID token it is only with Okta's own server, not with every custom one.
        skipUserProfile: false,
        // Through the company's web proxy, as the other applications.
        agent: new Agent({ proxyEnv: { https_proxy: own("https_proxy", ""), no_proxy: process.env.no_proxy } }),
        clientID: okta,
        clientSecret: own("FLOWS_OKTA_CLIENT_SECRET"),
        callbackURL: own("FLOWS_OKTA_CALLBACK"),
        scope: ["profile", "email"],
        verify: (issuer, profile, done) => done(null, profile.username || ""),
      },
    },
    users: async (name) => known(name),
  };
}

module.exports = {
  // Once a working day, as in NetBox.
  auth: { sessionExpiryTime: 43200, ...(okta ? oidc() : local) },
  message: okta ? "Your rights come from automation/access.yml" : "Your name and password in Gitea",
};
