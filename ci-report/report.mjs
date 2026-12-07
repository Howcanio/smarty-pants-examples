// Smarty Pants CI report: turns failing tests into one sticky pull-request comment.
// No dependencies. Reads JUnit XML and/or an xcodebuild / swift test log; never prints the token.
import { readFileSync, readdirSync, statSync, existsSync } from "node:fs";
import { join } from "node:path";

export const MARKER = "<!-- smartypants-ci-report -->";
const decode = (s) => s.replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&quot;/g, '"').replace(/&apos;/g, "'").replace(/&amp;/g, "&");
const attr = (tag, name) => { const m = tag.match(new RegExp(`\\b${name}="([^"]*)"`)); return m ? decode(m[1]) : ""; };

// JUnit: returns { total, failures:[{name, suite, message}] }
export function parseJUnit(xml) {
  const out = { total: 0, failures: [] };
  const cases = xml.match(/<testcase\b[^>]*?(?:\/>|>[\s\S]*?<\/testcase>)/g) || [];
  for (const c of cases) {
    out.total++;
    const open = c.match(/^<testcase\b[^>]*>/)[0];
    const bad = c.match(/<(failure|error)\b([^>]*?)(?:\/>|>([\s\S]*?)<\/\1>)/);
    if (bad) {
      const msg = attr(bad[2], "message") || decode((bad[3] || "").trim().split("\n")[0] || "");
      out.failures.push({ name: attr(open, "name"), suite: attr(open, "classname"), message: msg });
    }
  }
  return out;
}

// xcodebuild / swift test logs
export function parseLog(text) {
  const out = { total: 0, failures: [] };
  const seen = new Set();
  const clean = text.replace(/\x1b\[[0-9;]*m/g, "");
  for (const m of clean.matchAll(/^Test Case '(.+?)' (passed|failed)/gm)) {
    out.total++;
    if (m[2] === "failed" && !seen.has(m[1])) { seen.add(m[1]); out.failures.push({ name: m[1], suite: "", message: "" }); }
  }
  // attach "file:line: error: -[Suite test] : message" lines to their test
  for (const m of clean.matchAll(/^(.+?:\d+): error: (?:-\[(\S+) (\S+)\]|(\S+)) : (.+)$/gm)) {
    const key = m[2] ? `-[${m[2]} ${m[3]}]` : m[4];
    const f = out.failures.find((x) => x.name === key);
    if (f && !f.message) f.message = `${m[5]} (${m[1].split("/").slice(-2).join("/")})`;
  }
  // Swift Testing: ✘ Test "name" recorded an issue ...
  for (const m of clean.matchAll(/^.*✘ Test (?:"([^"]+)"|(\S+)).*?(?:failed|recorded an issue)/gm)) {
    const name = m[1] || m[2];
    if (!seen.has(name)) { seen.add(name); out.failures.push({ name, suite: "", message: "" }); out.total++; }
  }
  if (!out.failures.length) for (const m of clean.matchAll(/^(.+?:\d+): error: (.+)$/gm)) {
    if (out.failures.length >= 20) break;
    out.failures.push({ name: "build error", suite: "", message: `${m[2]} (${m[1].split("/").slice(-2).join("/")})` });
  }
  return out;
}

function walk(p, acc = []) {
  if (!existsSync(p)) return acc;
  if (statSync(p).isFile()) { acc.push(p); return acc; }
  for (const e of readdirSync(p)) walk(join(p, e), acc);
  return acc;
}

export function collect(paths) {
  const res = { total: 0, failures: [], files: 0 };
  for (const p of paths) for (const f of walk(p)) {
    let r;
    if (f.endsWith(".xml")) r = parseJUnit(readFileSync(f, "utf8"));
    else if (/\.(log|txt)$/.test(f)) r = parseLog(readFileSync(f, "utf8"));
    else continue;
    res.files++; res.total += r.total; res.failures.push(...r.failures);
  }
  return res;
}

export function renderComment(r, { runUrl = "", sha = "", runner = "", title = "Tests failed" } = {}) {
  const cap = 25;
  const lines = [MARKER, `### ${r.failures.length ? `${title}: ${r.failures.length} of ${r.total || "?"}` : "CI step failed, but no failing tests were found in the results"}`];
  for (const f of r.failures.slice(0, cap)) {
    const nm = [f.suite, f.name].filter(Boolean).join(" / ");
    lines.push(`- \`${nm.replace(/`/g, "'")}\`${f.message ? `: ${f.message.replace(/\s+/g, " ").slice(0, 300)}` : ""}`);
  }
  if (r.failures.length > cap) lines.push(`- …and ${r.failures.length - cap} more`);
  const foot = [sha && `commit ${sha.slice(0, 7)}`, runner && `ran on ${runner}`, runUrl && `[full run](${runUrl})`].filter(Boolean).join(" · ");
  if (foot) lines.push("", `<sub>${foot}</sub>`);
  return lines.join("\n");
}

async function gh(path, method, body, token, api) {
  const res = await fetch(`${api}${path}`, { method, headers: { authorization: `Bearer ${token}`, accept: "application/vnd.github+json", "content-type": "application/json", "user-agent": "smartypants-ci-report" }, body: body ? JSON.stringify(body) : undefined });
  if (!res.ok) throw new Error(`GitHub ${method} ${path} -> ${res.status}`);
  return res.status === 204 ? null : res.json();
}

// One sticky comment: update ours if present, else create. Passing runs remove nothing; they edit it to "now passing".
export async function postComment({ repo, pr, body, token, api = "https://api.github.com" }) {
  const list = await gh(`/repos/${repo}/issues/${pr}/comments?per_page=100`, "GET", null, token, api);
  const mine = list.find((c) => c.body && c.body.startsWith(MARKER));
  if (mine) return gh(`/repos/${repo}/issues/comments/${mine.id}`, "PATCH", { body }, token, api);
  return gh(`/repos/${repo}/issues/${pr}/comments`, "POST", { body }, token, api);
}

if (import.meta.url === `file://${process.argv[1]}`) {
  const e = process.env;
  const paths = (e.IN_RESULTS || "").split(/[\s,]+/).filter(Boolean);
  const r = collect(paths);
  const runUrl = `${e.GITHUB_SERVER_URL || "https://github.com"}/${e.GITHUB_REPOSITORY}/actions/runs/${e.GITHUB_RUN_ID}`;
  const status = e.IN_STATUS || "failure";
  const body = status === "success"
    ? `${MARKER}\n### Tests passing${r.total ? ` (${r.total})` : ""}\n\n<sub>${e.GITHUB_SHA ? `commit ${e.GITHUB_SHA.slice(0, 7)} · ` : ""}[full run](${runUrl})</sub>`
    : renderComment(r, { runUrl, sha: e.GITHUB_SHA, runner: e.RUNNER_NAME, title: e.IN_TITLE || "Tests failed" });
  console.log(body);
  let pr = e.IN_PR;
  if (!pr && e.GITHUB_EVENT_PATH && existsSync(e.GITHUB_EVENT_PATH)) pr = JSON.parse(readFileSync(e.GITHUB_EVENT_PATH, "utf8")).pull_request?.number;
  if (!pr) { console.log("Not a pull request run; printed only."); process.exit(0); }
  if (status === "success" && !(await hasOurs(e, pr))) process.exit(0);
  try { await postComment({ repo: e.GITHUB_REPOSITORY, pr, body, token: e.IN_TOKEN, api: e.GITHUB_API_URL || "https://api.github.com" }); }
  catch (err) { console.log(`Could not post the comment (${err.message}). Fork PRs get a read-only token; the report above is in the job log.`); }
}
async function hasOurs(e, pr) {
  try { const l = await gh(`/repos/${e.GITHUB_REPOSITORY}/issues/${pr}/comments?per_page=100`, "GET", null, e.IN_TOKEN, e.GITHUB_API_URL || "https://api.github.com"); return l.some((c) => c.body?.startsWith(MARKER)); } catch { return false; }
}
