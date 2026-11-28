# Run OpenWorker's tools in a Smarty Pants workspace

[OpenWorker](https://github.com/andrewyng/openworker) (MIT) runs an agent's shell, file, search and git tools
through a small tool runner that lives inside a sandbox. By default that sandbox is OpenShell, Seatbelt or
Windows. This folder adds one more choice: a **Smarty Pants workspace**, a sealed Linux VM on your own Macs or your
Group's Macs, so risky commands never touch your computer.

Status: tested against OpenWorker commit `74e59b3` (2026-11-25) on a live workspace: commands, file read and write
(2 MB and 1 MB answers), background tasks, internet to the reviewed sites, and copying changed files back all work.
It is an example, not an official OpenWorker feature. Workspaces are open to Groups and the Smarty Pants account
first; check `https://smartypants.network/llms.txt` for who can open them today.

## Use it

```bash
export SMARTYPANTS_API_KEY=...                 # from your Smarty Pants account; never put it in code or chat
export OPENWORKER_SANDBOX_PROVIDER=smartypants
export OPENWORKER_SMARTYPANTS_WHERE=mine       # optional: "mine" (default order) or a Group id to use that Group's Macs
```

Then pick one of two ways to teach OpenWorker the name `smartypants`:

1. **Without changing OpenWorker:** put `smartypants_sandbox.py` on `PYTHONPATH` and call
   `import smartypants_sandbox; smartypants_sandbox.install()` once before OpenWorker opens a session (a
   `sitecustomize.py` works).
2. **As a patch:** `git apply openworker-provider.patch` in an OpenWorker checkout. It adds
   `coworker/sandbox/providers/smartypants.py` and three lines of wiring (the same shape as the Seatbelt and
   OpenShell providers).

## What happens

1. A workspace opens (the whole start, including the runner and your folders, took 7 to 10 seconds in tests) with internet limited to Smarty Pants's reviewed sites
   (GitHub, PyPI, npm and similar). OpenWorker's `allowlist` and `open` profiles both map to that list; a fully open
   network is not offered.
2. OpenWorker's own packed tool runner is copied in and started, so every tool behaves as it does anywhere else.
3. The session's folders are **copied in** at the same paths (without `.git`, `node_modules`, virtualenvs and build
   folders; up to 15 MiB packed; set `OPENWORKER_SMARTYPANTS_SEED_GIT=1` to include `.git`).
4. Each tool call takes about 0.6 seconds of overhead.
5. When the session ends, plain files the agent changed in **writable** folders are copied back. Links, devices
   and anything outside those folders are dropped, and nothing is deleted locally. Set
   `OPENWORKER_SMARTYPANTS_SYNC_BACK=0` to keep the workspace's changes out of your folder.
6. The workspace is destroyed. Cost and limits: see https://smartypants.network/pricing/ (free on a Group's own
   Macs for its members).

## Things to know

- **No secrets in the workspace.** It is another computer. The provider copies no logins or keys; do not put any in
  the folders you share.
- Folders you add mid-session are not added to a running workspace (it has no `regrant`).
- Sites you allow mid-session are not added either; the list is fixed when the workspace opens.
- Output of a very large single answer (over 256 KiB) is read back as a file, which takes a second longer.
- The image has `python3`, `git`, `pip3`, `node` and `npm`, but not `curl`.
- Why polling? A workspace answers "run this" and "read or write this file" but has no live byte stream yet, so
  the provider keeps a mailbox in the workspace: each round sends what is queued and waits briefly for the runner's
  answer, in one command. With no request open it sends nothing. `OPENWORKER_SMARTYPANTS_DEBUG=1` prints each round.

## Test it

```bash
pip install aisuite pytest pyyaml
PYTHONPATH=/path/to/openworker pytest openworker/sandbox
```

The tests run with no account: a local folder and `sh` stand in for the workspace while the real OpenWorker tool
runner, client and our bridge run end to end.
