// Tests of scripts/check.mjs (U-mail-triage-23). They only read the planned steps; nothing is started.
// Run with `node --test scripts/check.test.mjs`; agents/mail-triage/tests/infra/test_check_script.py runs it too.
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import { planFull, planUnit } from "./check.mjs";

const TOOLS = ["pyright", "bandit", "pytest"];

/** A checkout with one Python component that uses every tool. */
function checkout() {
  const root = mkdtempSync(join(tmpdir(), "check-"));
  mkdirSync(join(root, "agents", "one", "app"), { recursive: true });
  writeFileSync(join(root, "agents", "one", "pyproject.toml"), "# ruff pyright bandit pytest pytest-cov\n");
  writeFileSync(join(root, "agents", "one", "app", "main.py"), "");
  return root;
}

const plans = {
  full: () => planFull(checkout()),
  unit: () => planUnit(checkout(), ["agents/one/app/main.py"]),
};

for (const [mode, plan] of Object.entries(plans)) {
  test(`given a Python component when check ${mode} is planned then its tools start as Python modules`, () => {
    const steps = plan().filter((step) => step.tool === "uv");

    for (const tool of TOOLS) {
      const mine = steps.filter((step) => step.name.startsWith(tool));
      assert.equal(mine.length, 1, tool);
      assert.deepEqual(mine[0].args.slice(0, 4), ["run", "python", "-m", tool]);
    }
  });
}
