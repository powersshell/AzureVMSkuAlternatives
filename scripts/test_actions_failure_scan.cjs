const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");

const workflow = readFileSync(path.join(__dirname,
  "..", ".github", "workflows", "review-actions-failures.md"), "utf8").replace(/\r\n/g, "\n");
const source = workflow.split("          script: |\n")[1].split("\ntools:")[0]
  .split("\n").map(line => line.replace(/^            /, "")).join("\n");
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;

async function collect(pages) {
  const calls = [];
  let inventory;
  const github = { rest: { actions: {
    async listWorkflowRunsForRepo(args) {
      calls.push(args);
      return { data: { workflow_runs: pages[args.page - 1] } };
    }
  } } };
  await new AsyncFunction("github", "context", "core", source)(
    github, { repo: { owner: "powersshell", repo: "AzureVMSkuAlternatives" } },
    { setOutput(name, value) { assert.equal(name, "inventory"); inventory = JSON.parse(value); } }
  );
  return { calls, inventory };
}

const runs = Array.from({ length: 20 }, (_, id) => ({
  id, workflow_id: 1, conclusion: id === 0 ? "failure" : "success"
}));

test("continues after first full page and preserves successes for recovery checks", async () => {
  const { calls, inventory } = await collect([runs, [{ id: 21, conclusion: "timed_out" }]]);
  assert.equal(calls.length, 2);
  assert.equal(inventory.complete, true);
  assert.equal(inventory.runs.length, 21);
  assert.equal(inventory.runs[1].conclusion, "success");
  assert.equal(inventory.runs[20].conclusion, "timed_out");
  for (const call of calls) {
    assert.equal(call.branch, "main");
    assert.equal(call.status, "completed");
    assert.equal(call.per_page, 20);
    assert.match(call.created, /^>=\d{4}-\d\d-\d\dT/);
  }
});

test("ten full pages are explicitly incomplete, not silently truncated", async () => {
  const { calls, inventory } = await collect(Array(10).fill(runs));
  assert.equal(calls.length, 10);
  assert.equal(inventory.complete, false);
  assert.equal(inventory.runs.length, 200);
});

test("success notifications cannot displace failure or manual reviews", () => {
  const expression = workflow.match(/group: review-actions-failures-\$\{\{ (.+) \}\}/)[1];
  const group = new Function("github", "contains", "fromJSON", `return ${expression}`);
  const suffix = (event, conclusion, id) => group({
    event_name: event, run_id: id, event: { workflow_run: { conclusion } }
  }, (values, value) => values.includes(value), JSON.parse);
  assert.equal(suffix("workflow_run", "failure", 1), "active");
  assert.equal(suffix("workflow_run", "timed_out", 2), "active");
  assert.equal(suffix("workflow_dispatch", undefined, 3), "active");
  assert.equal(suffix("workflow_run", "success", 4), 4);
  assert.equal(suffix("workflow_run", "skipped", 5), 5);
});
