'use strict';
// Read the installed capability registry only; never the public CLI.
const fs = require('node:fs');
const path = require('node:path');
const request = JSON.parse(fs.readFileSync(0, 'utf8'));
const registry = require(path.join(request.installation, 'bin/lib/capability-registry.cjs'));
const steps = [];
for (const [point, entry] of Object.entries(registry.byLoopPoint || {})) {
  for (const step of (entry && entry.steps) || []) {
    const ref = step.ref || {};
    if (!ref.agent && !ref.skill) continue;
    steps.push({
      point: step.point || point,
      cap_id: step.capId,
      agent: ref.agent || null,
      skill: ref.skill || null,
      produces: step.produces || [],
      consumes: step.consumes || [],
      when: step.when || null,
    });
  }
}
const activation = {};
const caps = registry.capabilities || {};
const list = Array.isArray(caps) ? caps : Object.entries(caps).map(([id, c]) => ({id, ...c}));
for (const cap of list) {
  if (cap && cap.id && cap.activationKey) activation[cap.id] = cap.activationKey;
}
const schema_defaults = {};
for (const [key, spec] of Object.entries(registry.configSchema || {})) {
  if (spec && Object.prototype.hasOwnProperty.call(spec, 'default')) schema_defaults[key] = spec.default;
}
fs.writeSync(1, JSON.stringify({steps, activation, schema_defaults}));
