// Who may open the editor. automation/access.yml decides, as everywhere: a privileged account changes flows, an operator looks
// at them, everybody else is refused. Who somebody is, Okta says once it is on (sh setup.sh okta on); until then their name
// and password in Gitea. The local `admin` is for the first day and works only without Okta.
const { readFileSync } = require("node:fs");
const { timingSafeEqual, createHash } = require("node:crypto");
const yaml = require("js-yaml");

const ACCESS = "/srv/automation/access.yml";
const digest = (text) => createHash("sha256").update(String(text)).digest();

function rights(name) {
  const people = Object.values(yaml.load(readFileSync(ACCESS, "utf8")).people || {});
  const has = (role) => people.some((person) => String(person[role] || "").toLowerCase() === name.toLowerCase());
  return has("privileged") ? "*" : has("operator") ? "read" : null;
}

const known = (name) => (rights(name) ? { username: name, permissions: rights(name) } : null);

async function gitea(name, password) {
  const reply = await fetch("http://gitea:3000/api/v1/user", {
    headers: { Authorization: `Basic ${Buffer.from(`${name}:${password}`).toString("base64")}` },
    signal: AbortSignal.timeout(10000),
  });
  return reply.ok;
}

const okta = process.env.FLOWS_OKTA_CLIENT_ID;
const local = {
  type: "credentials",
  users: async (name) => (name === "admin" ? { username: name, permissions: "*" } : known(name)),
  authenticate: async (name, password) => {
    if (name === "admin")
      return timingSafeEqual(digest(password), digest(process.env.FLOWS_ADMIN_PW)) ? { username: name, permissions: "*" } : null;
    return known(name) && (await gitea(name, password)) ? known(name) : null;
  },
};

function oidc() {
  const endpoints = JSON.parse(process.env.FLOWS_OKTA_ENDPOINTS);
  return {
    type: "strategy",
    strategy: {
      name: "openidconnect",
      label: "Sign in with Okta",
      strategy: require("passport-openidconnect").Strategy,
      options: {
        ...endpoints, // issuer, authorizationURL, tokenURL, userInfoURL
        clientID: okta,
        clientSecret: process.env.FLOWS_OKTA_CLIENT_SECRET,
        callbackURL: process.env.FLOWS_OKTA_CALLBACK,
        scope: ["profile", "email"],
        verify: (issuer, profile, done) => done(null, profile.username),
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
