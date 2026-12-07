import test from "node:test";
import assert from "node:assert/strict";
import { rewrite } from "./switch.mjs";

test("rewrites plain macos lines, keeps the original as the fallback", () => {
  const r = rewrite("jobs:\n  t:\n    runs-on: macos-15\n  u:\n    runs-on: ubuntu-latest\n  v:\n    runs-on: macos-15-xlarge # big\n");
  assert.equal(r.changed, 2);
  assert.match(r.text, /runs-on: \$\{\{ fromJSON\(vars\.CI_RUNNER \|\| '"macos-15"'\) \}\}/);
  assert.match(r.text, /'"macos-15-xlarge"'/);
  assert.match(r.text, /runs-on: ubuntu-latest/);
});
test("idempotent", () => {
  const once = rewrite("    runs-on: macos-14\n").text;
  assert.equal(rewrite(once).changed, 0);
});
