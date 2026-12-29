// Node-RED's own settings and logins, out of the pipe that start.sh fills. The modules here take what they need while they
// load; before the first flow runs nothing is left, and it was never in a variable or a file that a flow can read.
const { closeSync, readFileSync } = require("node:fs");

const values = new Map();
for (const line of readFileSync(3, "utf8").split("\n").filter(Boolean)) {
  const at = line.indexOf("=");
  values.set(line.slice(0, at), line.slice(at + 1));
}
closeSync(3);
setImmediate(() => values.clear());

// Without `otherwise` it has to be there: an empty login would let everybody in.
module.exports = function own(name, otherwise) {
  const value = values.get(name) || otherwise;
  if (value === undefined) throw new Error(`${name} is not set: sh setup.sh flows (docs/flows.md)`);
  return value;
};
