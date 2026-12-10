#!/usr/bin/env node
'use strict';
// UserPromptSubmit hook, part 2 of 2 (the bash wrapper `reminder` calls this). If the Axiworker answers GET /models within 0.5 s it
// prints one line of additionalContext; otherwise nothing. Same config, endpoint guard and key handling as the MCP server (lib/lwlib.cjs):
// env vars override ~/.config/axiworker/config.json; the bearer key is only ever put in a header of the validated private endpoint,
// never in argv or the environment of a child process. After a failed probe it leaves a stamp so the next 30 s cost ~nothing.
// Register with a hook timeout of 2 s.
const fs = require('fs');
const path = require('path');
const L = require('./lib/lwlib.cjs');

const stampPath = path.join(process.env.XDG_RUNTIME_DIR || '/tmp', `axiworker-down-${process.getuid ? process.getuid() : 'x'}`);
function touchStamp() {   // O_NOFOLLOW + owner check: a pre-planted symlink in a shared tmp dir cannot make us write elsewhere
  try {
    const fd = fs.openSync(stampPath, fs.constants.O_WRONLY | fs.constants.O_CREAT | fs.constants.O_NOFOLLOW, 0o600);
    try { const st = fs.fstatSync(fd); if (st.isFile() && (!process.getuid || st.uid === process.getuid())) { const now = new Date(); fs.futimesSync(fd, now, now); } } finally { fs.closeSync(fd); }
  } catch {}
}
function clearStamp() { try { const st = fs.lstatSync(stampPath); if (st.isFile() && (!process.getuid || st.uid === process.getuid())) fs.unlinkSync(stampPath); } catch {} }

const killer = setTimeout(() => { touchStamp(); process.exit(0); }, 900);   // hard wall: never hold up a prompt
(async () => {
  const cfg = L.makeConfig(process.env);
  const ctx = L.createContext(cfg);
  const g = await ctx.endpointOk(); if (!g.ok) return;   // not a private endpoint: say nothing, send nothing
  const m = await ctx.listModels(500);
  if (!m.ok || !(m.status >= 200 && m.status < 300)) { touchStamp(); return; }   // only a 2xx counts as up: 503 while the model loads, 404, 401 are not
  const model = (cfg.model || (m.ids && m.ids[0]) || '').replace(/[^A-Za-z0-9._:/@+-]/g, '').slice(0, 80);
  if (!model) { touchStamp(); return; }
  clearStamp();
  process.stdout.write(JSON.stringify({ hookSpecificOutput: { hookEventName: 'UserPromptSubmit', additionalContext: `Axiworker up (model ${model}): delegate narrow checks/classify/summaries of big files with the axiworker CLI (axiworker checklist|classify|summarize, axiworker --help), or the mcp__axiworker__* tools if the CLI is missing; verify what it flags.` } }) + '\n');
  ctx.close();
})().catch(() => { touchStamp(); }).finally(() => { clearTimeout(killer); process.exit(0); });
