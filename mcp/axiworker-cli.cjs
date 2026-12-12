#!/usr/bin/env node
'use strict';
// axiworker: the command line of Axiworker. Same four jobs as the MCP server (status, checklist, classify, summarize), same library
// (lib/lwlib.cjs: private-endpoint guard, allowed roots, secret-file refusal, fenced model text), same configuration
// (~/.config/axiworker/config.json and AXIWORKER_* variables). Plain Node, no dependencies.
//
//   axiworker status
//   axiworker checklist --check "Does this build SQL by string concatenation?" --file 'src/**/*.js'
//   axiworker classify  --label bug --label feature --instruction "Which one is this issue?" --items-file issues.json
//   axiworker summarize --instruction "List the failing tests and why" --file build.log
//
// Output: the answer on stdout (compact JSON, model text between fence tags). Exit status: 0 done, 1 the worker could not do it (the
// message is on stderr: do the task yourself), 2 wrong usage. Answers are unverified hints, exactly as with the MCP server.
const fs = require('fs');
const os = require('os');
const L = require('./lib/lwlib.cjs');

const VERSION = '0.8.0';
const HELP = `axiworker ${VERSION}: hand narrow, high-volume reading work to the Axiworker (a small local model behind a fair queue).

Usage: axiworker <command> [options]

Commands
  status                      is it up, which model, how fast, the limits
  checklist                   yes/no checks you wrote, run over many files or items; only yes and unsure come back
      --check TEXT            one short yes/no question about one file/item (repeat: 1 to 20)
  classify                    sort many files or items into your labels, one label each
      --label LABEL           a label (repeat: 2 to 30; "unsure" is added)
      --instruction TEXT      the rule for choosing a label
  summarize                   digest a long file, log or diff so you never read it raw
      --instruction TEXT      what to extract or answer
      --max-words N           length cap, default 150
      --combine               with several files: one merged summary
      --text -                summarize text from standard input

Input (checklist, classify, summarize)
  --file PATH                 absolute path or glob (* ? [a-z] {a,b} **); relative paths are made absolute (repeat)
  --items-file FILE           JSON array of {"id": "...", "text": "..."}; "-" reads it from standard input

Everywhere
  --client-id ID              queue identity, one fair share per id (default: AXIWORKER_CLIENT_ID, the session id, or cli:<user>)
  --priority 1|2|3            queue class, lower is served first: 1 interactive (default; wait up to 5 min), 2 CI/pipelines (15 min), 3 bulk/nightly (6 h)
  --deadline-s N              give up after N seconds, the rest is reported as not processed
  --json                      print {"ok":bool,"text":"..."} instead of the bare text
  -h, --help, --version

Files are read only inside the current directory and AXIWORKER_ROOTS / "roots" of the config; secret files are refused.
The answers are unverified hints from a small model: open every yes and unsure yourself; "no" is "not flagged", not proof.
`;

class Usage extends Error {}
const MULTI = new Set(['check', 'label', 'file']);
const VALUE = new Set(['check', 'label', 'file', 'instruction', 'max-words', 'text', 'items-file', 'client-id', 'priority', 'deadline-s']);
const FLAGS = new Set(['combine', 'json', 'help', 'version']);

function parseArgs(argv) {
  const out = { _: [] };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '-h') { out.help = true; continue; }
    if (!a.startsWith('--')) { out._.push(a); continue; }
    const eq = a.indexOf('='); const key = (eq < 0 ? a.slice(2) : a.slice(2, eq));
    if (FLAGS.has(key)) { out[key] = true; continue; }
    if (!VALUE.has(key)) throw new Usage(`unknown option --${key}`);
    let v;
    if (eq >= 0) v = a.slice(eq + 1);
    else { if (i + 1 >= argv.length) throw new Usage(`--${key} needs a value`); v = argv[++i]; }
    if (MULTI.has(key)) (out[key] = out[key] || []).push(v); else out[key] = v;
  }
  return out;
}

function readStdin() { try { return fs.readFileSync(0, 'utf8'); } catch { return ''; } }
function requireNoStdinTty(what) { if (process.stdin.isTTY) throw new Usage(`${what} reads standard input, but standard input is a terminal`); }

function loadItems(file) {
  let raw;
  if (file === '-') { requireNoStdinTty('--items-file -'); raw = readStdin(); }
  else { try { raw = fs.readFileSync(file, 'utf8'); } catch (e) { throw new Usage(`--items-file: cannot read ${file}: ${e.code || e.message}`); } }
  let v; try { v = JSON.parse(raw); } catch { throw new Usage('--items-file: not valid JSON'); }
  if (!Array.isArray(v)) throw new Usage('--items-file: expected a JSON array of {"id","text"}');
  return v;
}

function sources(o, args) {
  if (o.file) args.files = o.file.map((f) => (f.startsWith('/') || f.startsWith('~') ? f : require('path').resolve(f)));
  if (o['items-file'] !== undefined) args.items = loadItems(o['items-file']);
  return args;
}

function build(cmd, o) {
  switch (cmd) {
    case 'status': return {};
    case 'checklist':
      if (!o.check || !o.check.length) throw new Usage('checklist needs at least one --check');
      if (!o.file && o['items-file'] === undefined) throw new Usage('checklist needs --file or --items-file');
      return sources(o, { checks: o.check });
    case 'classify':
      if (!o.label || o.label.length < 2) throw new Usage('classify needs at least two --label');
      if (!o.instruction) throw new Usage('classify needs --instruction');
      if (!o.file && o['items-file'] === undefined) throw new Usage('classify needs --file or --items-file');
      return sources(o, { labels: o.label, instruction: o.instruction });
    case 'summarize': {
      if (!o.instruction) throw new Usage('summarize needs --instruction');
      const args = { instruction: o.instruction };
      if (o.text !== undefined) {
        if (o.text !== '-') throw new Usage('--text takes "-" (standard input); use --file for files');
        requireNoStdinTty('--text -'); args.text = readStdin();
      } else if (!o.file) throw new Usage('summarize needs --file or --text -');
      if (o['max-words'] !== undefined) { const n = Number(o['max-words']); if (!Number.isInteger(n)) throw new Usage('--max-words needs a whole number'); args.max_words = n; }
      if (o.combine) args.combine = true;
      if (o.file) args.files = o.file.map((f) => (f.startsWith('/') || f.startsWith('~') ? f : require('path').resolve(f)));
      return args;
    }
    default: throw new Usage(`unknown command ${cmd}`);
  }
}

const RUN = { status: L.status, checklist: L.checklist, classify: L.classify, summarize: L.summarize };

async function main(argv, env) {
  const o = parseArgs(argv);
  if (o.version) { process.stdout.write(`axiworker ${VERSION}\n`); return 0; }
  const cmd = o._[0];
  if (o.help || !cmd || cmd === 'help') { process.stdout.write(HELP); return cmd || o.help ? 0 : 2; }
  if (o._.length > 1) throw new Usage(`unexpected argument ${o._[1]}`);
  if (!RUN[cmd]) throw new Usage(`unknown command ${cmd}`);
  const args = build(cmd, o);
  const e = { ...env };
  e.AXIWORKER_CLIENT_ID = o['client-id'] || env.AXIWORKER_CLIENT_ID || env.CLAUDE_CODE_SESSION_ID || env.CLAUDE_SESSION_ID || `cli:${(os.userInfo().username || 'user')}`;
  if (o.priority !== undefined) { if (!['1', '2', '3'].includes(o.priority)) throw new Usage('--priority is 1, 2 or 3'); e.AXIWORKER_PRIORITY = o.priority; }
  if (o['deadline-s'] !== undefined) { if (!/^\d+$/.test(o['deadline-s'])) throw new Usage('--deadline-s needs a whole number of seconds'); e.AXIWORKER_DEADLINE_S = o['deadline-s']; }
  const cfg = L.makeConfig(e);
  const ctx = L.createContext(cfg);
  const call = L.makeCall();
  const onSignal = () => { call.cancel(); };
  process.on('SIGINT', onSignal); process.on('SIGTERM', onSignal);
  let r;
  try { r = await RUN[cmd](args, ctx, call); }
  catch (err) { r = { isError: true, text: `${cmd} internal error: ${String(err && err.message).slice(0, 120)}. Do the task yourself.` }; }
  finally { ctx.close(); }
  const text = L.cutOutput(String(r.text));
  if (o.json) process.stdout.write(JSON.stringify({ ok: !r.isError, text }) + '\n');
  else (r.isError ? process.stderr : process.stdout).write(text.endsWith('\n') ? text : text + '\n');
  return r.isError ? 1 : 0;
}

main(process.argv.slice(2), process.env).then((code) => { process.exitCode = code; setTimeout(() => process.exit(code), 50).unref(); }, (e) => {
  if (e instanceof Usage) { process.stderr.write(`axiworker: ${e.message}\nTry: axiworker --help\n`); process.exit(2); }
  process.stderr.write(`axiworker: ${String(e && e.message || e).slice(0, 200)}\n`); process.exit(1);
});
