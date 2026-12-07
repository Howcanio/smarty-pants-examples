import test from "node:test";
import assert from "node:assert/strict";
import { parseJUnit, parseLog, renderComment, MARKER } from "./report.mjs";

test("JUnit failures and errors", () => {
  const xml = `<testsuite><testcase classname="A" name="ok"/><testcase classname="A" name="bad"><failure message="expected 1 &amp; got 2">trace</failure></testcase><testcase classname="B" name="boom"><error>NPE
 at x</error></testcase></testsuite>`;
  const r = parseJUnit(xml);
  assert.equal(r.total, 3);
  assert.deepEqual(r.failures.map((f) => f.name), ["bad", "boom"]);
  assert.equal(r.failures[0].message, "expected 1 & got 2");
  assert.equal(r.failures[1].message, "NPE");
});

test("xcodebuild log", () => {
  const log = `Test Case '-[AppTests.LoginTests testOk]' passed (0.1 seconds).
/Users/x/App/Tests/LoginTests.swift:42: error: -[AppTests.LoginTests testBad] : XCTAssertEqual failed: ("1") is not equal to ("2")
Test Case '-[AppTests.LoginTests testBad]' failed (0.2 seconds).`;
  const r = parseLog(log);
  assert.equal(r.total, 2);
  assert.equal(r.failures.length, 1);
  assert.match(r.failures[0].message, /XCTAssertEqual.*Tests\/LoginTests.swift:42/);
});

test("build error fallback", () => {
  const r = parseLog("/a/b/Foo.swift:9: error: cannot find 'x' in scope");
  assert.equal(r.failures[0].name, "build error");
});

test("comment is sticky-marked, capped, and says where it ran", () => {
  const failures = Array.from({ length: 30 }, (_, i) => ({ name: `t${i}`, suite: "S", message: "m" }));
  const c = renderComment({ total: 100, failures }, { runUrl: "https://x/run", sha: "abcdef123", runner: "sp-mac" });
  assert.ok(c.startsWith(MARKER));
  assert.match(c, /30 of 100/);
  assert.match(c, /and 5 more/);
  assert.match(c, /ran on sp-mac/);
});
