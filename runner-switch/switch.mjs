#!/usr/bin/env node
// Smarty Pants runner switch: make every macOS job pick its runner from ONE repo variable, then flip it from the terminal.
//   node switch.mjs                       show which workflow lines would change (changes nothing)
//   node switch.mjs --write               rewrite `runs-on: macos-*` to the one-line switch
//   gh variable set CI_RUNNER --body '["self-hosted","smartypants-macos"]'   # jobs go to your Macs
//   gh variable delete CI_RUNNER                                             # jobs go back to GitHub, same minute
import { readFileSync, writeFileSync, readdirSync } from "node:fs";
import { join } from "node:path";

const LINE = /^(\s*runs-on:\s*)(macos-[\w.-]+)\s*(#.*)?$/;
export function rewrite(text) {
  let n = 0;
  const out = text.split("\n").map((l) => {
    const m = l.match(LINE);
    if (!m) return l;
    n++;
    return `${m[1]}\${{ fromJSON(vars.CI_RUNNER || '"${m[2]}"') }}`;
  });
  return { text: out.join("\n"), changed: n };
}

if (import.meta.url === `file://${process.argv[1]}`) {
  const write = process.argv.includes("--write");
  const dir = process.argv.find((a) => a.startsWith("--dir="))?.slice(6) || ".github/workflows";
  let total = 0;
  for (const f of readdirSync(dir).filter((f) => /\.ya?ml$/.test(f))) {
    const p = join(dir, f);
    const r = rewrite(readFileSync(p, "utf8"));
    if (!r.changed) continue;
    total += r.changed;
    console.log(`${write ? "rewrote" : "would rewrite"} ${r.changed} line(s) in ${p}`);
    if (write) writeFileSync(p, r.text);
  }
  console.log(total ? (write ? `Done. Now: gh variable set CI_RUNNER --body '["self-hosted","smartypants-macos"]'` : "Add --write to apply.") : "No `runs-on: macos-*` lines found (matrix or expression runners need a manual edit).");
}
