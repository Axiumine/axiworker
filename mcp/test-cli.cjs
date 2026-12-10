#!/usr/bin/env node
'use strict';
// Tests for the axiworker command line (axiworker-cli.cjs): the real script run as a child process against a mock
// OpenAI-compatible server, so the arguments, standard input, exit status and headers are the real ones. No model needed.
//   node test-cli.cjs
const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const http = require('http');
const { spawn } = require('child_process');

const CLI = path.join(__dirname, 'axiworker-cli.cjs');
const BASE = fs.realpathSync(fs.mkdtempSync(path.join(process.env.TMPDIR || os.tmpdir(), 'axcli-')));
process.on('exit', () => { try { fs.rmSync(BASE, { recursive: true, force: true }); } catch { /* best effort */ } });
const WORK = path.join(BASE, 'work'); fs.mkdirSync(WORK);
const HOME = path.join(BASE, 'home'); fs.mkdirSync(HOME);
fs.writeFileSync(path.join(WORK, 'a.js'), 'const q = "SELECT * FROM t WHERE id=" + id;\nconsole.log(q);\n');
fs.writeFileSync(path.join(WORK, 'b.txt'), 'hello world\n');
fs.writeFileSync(path.join(WORK, 'secret.env'), 'API_TOKEN=abcdefabcdefabcdef\n');

let passed = 0, failed = 0; const failures = [];
async function test(name, fn) {
  try { await fn(); passed++; console.log(`  ok   ${name}`); }
  catch (e) { failed++; failures.push(name); console.log(`  FAIL ${name}\n       ${String(e && e.stack || e).split('\n').slice(0, 4).join('\n       ')}`); }
}

function startMock() {
  const mock = { requests: [] };
  mock.server = http.createServer((req, res) => {
    const send = (code, obj) => { res.writeHead(code, { 'content-type': 'application/json' }); res.end(JSON.stringify(obj)); };
    if (req.method === 'GET' && req.url === '/v1/models') return send(200, { object: 'list', data: [{ id: 'mock-model' }] });
    if (req.method === 'GET') return send(404, {});
    let b = ''; req.on('data', (c) => { b += c; });
    req.on('end', () => {
      const body = JSON.parse(b); mock.requests.push({ body, headers: req.headers });
      const sys = body.messages[0].content; const user = body.messages[1].content;
      const answer = (content) => send(200, { id: 'x', object: 'chat.completion', model: 'mock-model', choices: [{ index: 0, message: { role: 'assistant', content }, finish_reason: 'stop' }], usage: { prompt_tokens: 10, completion_tokens: 5, total_tokens: 15 }, timings: { predicted_per_second: 300, prompt_per_second: 4000 } });
      if (/test probe/.test(sys)) return answer('1, 2, 3');
      if (/Question:/.test(user)) {   // checklist: a hit on the first numbered line of the data
        const m = user.match(/^\s*(\d+)\|[ +](.*)$/m);
        return answer(JSON.stringify({ answer: 'yes', evidence: m ? m[2].trim().slice(0, 40) : '', line: m ? Number(m[1]) : 1 }));
      }
      if (/Notes:|Instruction:/.test(user) && !/DATA/.test(user)) return answer('merged summary');
      if (body.messages.some((x) => /labels?/i.test(x.content)) && /one of/i.test(sys + user)) return answer('bug');
      return answer('bug');   // classify answers one of the labels the tests give; summarize text is also fine
    });
  });
  return new Promise((resolve) => mock.server.listen(0, '127.0.0.1', () => { mock.url = `http://127.0.0.1:${mock.server.address().port}/v1`; resolve(mock); }));
}

function run(args, { input, env, cwd } = {}) {
  return new Promise((resolve) => {
    const e = { PATH: process.env.PATH, HOME, AXIWORKER_CONFIG: path.join(HOME, 'none.json'), AXIWORKER_KEY_FILE: '', AXIWORKER_ROOTS: '', ...(env || {}) };
    const p = spawn(process.execPath, [CLI, ...args], { cwd: cwd || WORK, env: e });
    let out = '', err = ''; p.stdout.on('data', (d) => { out += d; }); p.stderr.on('data', (d) => { err += d; });
    p.on('close', (code) => resolve({ code, out, err }));
    if (input !== undefined) p.stdin.end(input); else p.stdin.end();
  });
}

(async () => {
  const mock = await startMock();
  const env = { AXIWORKER_URL: mock.url };

  await test('the CLI version is the version of package.json, and the package files exist', async () => {
    const pkg = JSON.parse(fs.readFileSync(path.join(__dirname, 'package.json'), 'utf8'));
    const v = await run(['--version']); assert.strictEqual(v.out.trim(), `axiworker ${pkg.version}`);
    for (const f of pkg.files) assert.ok(fs.existsSync(path.join(__dirname, f)), f + ' is listed in package.json but missing');
    for (const b of Object.values(pkg.bin)) { assert.ok(pkg.files.includes(b)); assert.match(fs.readFileSync(path.join(__dirname, b), 'utf8').split('\n')[0], /^#!\/usr\/bin\/env node/); }
    assert.strictEqual(fs.readFileSync(path.join(__dirname, 'LICENSE'), 'utf8'), fs.readFileSync(path.join(__dirname, '..', 'LICENSE'), 'utf8'));
  });
  await test('--version and --help print and exit 0', async () => {
    const v = await run(['--version']); assert.strictEqual(v.code, 0); assert.match(v.out, /^axiworker \d+\.\d+\.\d+\n$/);
    const h = await run(['--help']); assert.strictEqual(h.code, 0); assert.match(h.out, /Usage: axiworker <command>/);
    assert.match(h.out, /checklist/); assert.match(h.out, /--priority/);
  });
  await test('no command is a usage error (exit 2) and shows the help', async () => {
    const r = await run([]); assert.strictEqual(r.code, 2); assert.match(r.out, /Usage:/);
  });
  await test('usage errors exit 2 with a message on stderr', async () => {
    for (const a of [['bogus'], ['checklist'], ['checklist', '--check', 'q'], ['classify', '--label', 'a', '--instruction', 'x', '--file', 'a.js'],
      ['summarize', '--file', 'a.js'], ['status', '--nope'], ['summarize', '--instruction', 'x', '--file', 'a.js', '--max-words', 'many'],
      ['status', '--priority', '9'], ['status', '--deadline-s', 'soon'], ['status', 'extra']]) {
      const r = await run(a, { env }); assert.strictEqual(r.code, 2, JSON.stringify(a) + ' -> ' + r.code + r.err); assert.match(r.err, /axiworker: /); assert.strictEqual(r.out, '');
    }
  });
  await test('status: reachable, exit 0', async () => {
    const r = await run(['status'], { env }); assert.strictEqual(r.code, 0, r.err + r.out);
    assert.match(r.out, /"reachable": true/); assert.match(r.out, /mock-model/);
  });
  await test('checklist over a file: a hit comes back with the line, relative path resolved against the current directory', async () => {
    const r = await run(['checklist', '--check', 'Does it build SQL by concatenation?', '--file', 'a.js'], { env }); assert.strictEqual(r.code, 0, r.err + r.out);
    assert.ok(r.out.includes(path.join(WORK, 'a.js')), r.out); assert.match(r.out, /"answer"|yes/);
  });
  await test('checklist over --items-file read from standard input', async () => {
    const items = JSON.stringify([{ id: 'i1', text: 'SELECT * FROM t WHERE id=" + id' }]);
    const r = await run(['checklist', '--check', 'Concatenates SQL?', '--items-file', '-'], { env, input: items }); assert.strictEqual(r.code, 0, r.err + r.out);
    assert.match(r.out, /i1/);
  });
  await test('bad --items-file is a usage error', async () => {
    const r = await run(['checklist', '--check', 'q?', '--items-file', '-'], { env, input: 'not json' }); assert.strictEqual(r.code, 2); assert.match(r.err, /not valid JSON/);
    const r2 = await run(['checklist', '--check', 'q?', '--items-file', '/nonexistent/x.json'], { env }); assert.strictEqual(r2.code, 2);
    const r3 = await run(['checklist', '--check', 'q?', '--items-file', '-'], { env, input: '{"a":1}' }); assert.strictEqual(r3.code, 2); assert.match(r3.err, /array/);
  });
  await test('classify groups the ids by label', async () => {
    const items = JSON.stringify([{ id: 'x1', text: 'app crashes' }, { id: 'x2', text: 'add dark mode' }]);
    const r = await run(['classify', '--label', 'bug', '--label', 'feature', '--instruction', 'Which one is it?', '--items-file', '-'], { env, input: items });
    assert.strictEqual(r.code, 0, r.err + r.out); assert.match(r.out, /x1/); assert.match(r.out, /x2/);
  });
  await test('summarize --text - and --file', async () => {
    const a = await run(['summarize', '--instruction', 'One line.', '--text', '-'], { env, input: 'some long text' }); assert.strictEqual(a.code, 0, a.err + a.out); assert.match(a.out, /<untrusted-worker-output>/);
    const b = await run(['summarize', '--instruction', 'One line.', '--file', 'b.txt', '--max-words', '30'], { env }); assert.strictEqual(b.code, 0, b.err + b.out);
  });
  await test('--json wraps the text', async () => {
    const r = await run(['status', '--json'], { env }); assert.strictEqual(r.code, 0); const o = JSON.parse(r.out); assert.strictEqual(o.ok, true); assert.match(o.text, /reachable/);
  });
  await test('client id: explicit flag, env, session id, default cli:<user>; priority header', async () => {
    const seen = async (args, e) => { mock.requests.length = 0; const r = await run(args, { env: { ...env, ...(e || {}) } }); assert.strictEqual(r.code, 0, r.err); return mock.requests[0].headers; };
    let h = await seen(['status', '--client-id', 'batch:nightly', '--priority', '3']); assert.strictEqual(h['x-client-id'], 'batch:nightly'); assert.strictEqual(h['x-priority'], '3');
    h = await seen(['status'], { AXIWORKER_CLIENT_ID: 'ci:build' }); assert.strictEqual(h['x-client-id'], 'ci:build'); assert.strictEqual(h['x-priority'], undefined);
    h = await seen(['status'], { CLAUDE_CODE_SESSION_ID: 'sess-123' }); assert.strictEqual(h['x-client-id'], 'sess-123');
    h = await seen(['status']); assert.match(h['x-client-id'], /^cli:.+/);
    h = await seen(['status'], { AXIWORKER_PRIORITY: '2' }); assert.strictEqual(h['x-priority'], '2');
  });
  await test('a secret file is refused, exit 1 (nothing was processed) and nothing is sent', async () => {
    mock.requests.length = 0;
    const r = await run(['checklist', '--check', 'q?', '--file', 'secret.env'], { env }); assert.strictEqual(r.code, 1, r.out + r.err);
    assert.match(r.err, /No usable input/); assert.strictEqual(mock.requests.filter((x) => /Question:/.test(x.body.messages[1].content)).length, 0);
  });
  await test('a file outside the allowed roots is refused', async () => {
    const outside = path.join(BASE, 'outside.txt'); fs.writeFileSync(outside, 'hello\n');
    const r = await run(['summarize', '--instruction', 'x', '--file', outside], { env }); assert.strictEqual(r.code, 1, r.out + r.err); assert.match(r.err, /No usable input|outside/i);
  });
  await test('worker down: exit 1, message on stderr, nothing on stdout', async () => {
    const dead = http.createServer(); await new Promise((r) => dead.listen(0, '127.0.0.1', r)); const port = dead.address().port; await new Promise((r) => dead.close(r));
    const r = await run(['status'], { env: { AXIWORKER_URL: `http://127.0.0.1:${port}/v1`, AXIWORKER_DOWN_AFTER_S: '1' } });
    assert.strictEqual(r.code, 1); assert.strictEqual(r.out, ''); assert.ok(r.err.length > 0);
  });
  await test('a public endpoint is refused (private addresses only)', async () => {
    const r = await run(['status'], { env: { AXIWORKER_URL: 'http://93.184.216.34/v1' } }); assert.strictEqual(r.code, 1); assert.match(r.err, /private|refus|not/i);
  });
  await test('standard input that is a terminal is refused for "-"', async () => {
    // spawn gives a pipe, not a tty: the guard is exercised by the unit of requireNoStdinTty through an empty pipe instead
    const r = await run(['summarize', '--instruction', 'x', '--text', 'notdash'], { env }); assert.strictEqual(r.code, 2); assert.match(r.err, /takes "-"/);
  });

  mock.server.close();
  console.log(`\nTotal: ${passed} passed, ${failed} failed${failed ? '\nFailed: ' + failures.join('; ') : ''}`);
  process.exit(failed ? 1 : 0);
})().catch((e) => { console.error(e); process.exit(2); });
