import assert from 'node:assert/strict';
import http from 'node:http';
import { chmodSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { REQUIRED_TOOLS } from '../js/t3-mcp.mjs';

const script = fileURLToPath(new URL('../js/t3-mcp.mjs', import.meta.url));
const dir = mkdtempSync(join(tmpdir(), 't3-mcp-test-'));

let envId = 'env-test-1234';
let toolsList = [...REQUIRED_TOOLS];
let sendMode = 'ok';
let launchMode = 'ok';
let sseReply = false;
const calls = [];

const server = http.createServer((req, res) => {
  if (req.method === 'DELETE' && req.url === '/mcp') {
    res.writeHead(200);
    res.end();
    return;
  }
  if (req.method !== 'POST' || req.url !== '/mcp') {
    res.writeHead(404);
    res.end();
    return;
  }
  if (req.headers.authorization !== 'Bearer test-token-secret') {
    res.writeHead(401, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ error: 'unauthorized' }));
    return;
  }
  let raw = '';
  req.on('data', (chunk) => {
    raw += chunk;
  });
  req.on('end', () => {
    const body = JSON.parse(raw);
    if (body.method === 'notifications/initialized') {
      res.writeHead(202, { 'mcp-session-id': 'sid-1' });
      res.end();
      return;
    }
    const reply = (result) => {
      const payload = JSON.stringify({ jsonrpc: '2.0', id: body.id, result });
      if (sseReply) {
        res.writeHead(200, { 'content-type': 'text/event-stream', 'mcp-session-id': 'sid-1' });
        res.end(`data: ${payload}\n\n`);
      } else {
        res.writeHead(200, { 'content-type': 'application/json', 'mcp-session-id': 'sid-1' });
        res.end(payload);
      }
    };
    if (body.method === 'initialize') {
      reply({ serverInfo: { name: 'fake-t3', version: '0.1.17' } });
      return;
    }
    if (body.method === 'tools/list') {
      reply({ tools: toolsList.map((name) => ({ name })) });
      return;
    }
    if (body.method === 'tools/call') {
      const { name, arguments: args } = body.params;
      calls.push({ name, args });
      if (name === 't3_environment_read') {
        reply({ structuredContent: { environmentId: envId, serverVersion: '0.1.17' } });
        return;
      }
      if (name === 'orchestrator_capabilities') {
        reply({ structuredContent: { providers: [{ providerInstanceId: 'codex', models: [] }] } });
        return;
      }
      if (name === 't3_project_list') {
        reply({ structuredContent: { projects: [{ id: 'p1', workspaceRoot: '/tmp/demo' }], nextCursor: null } });
        return;
      }
      if (name === 't3_thread_send') {
        if (sendMode === 'unconfirmed') {
          reply({
            isError: true,
            structuredContent: { error: { code: 'orchestration_error', message: 'lost ack' } },
          });
          return;
        }
        if (sendMode === 'drop_body') {
          res.writeHead(200, { 'content-type': 'application/json', 'mcp-session-id': 'sid-1' });
          res.end();
          return;
        }
        if (sendMode === 'empty_result') {
          reply({ structuredContent: {}, content: [] });
          return;
        }
        if (sendMode === 'abort_after_headers') {
          res.writeHead(200, { 'content-type': 'application/json', 'mcp-session-id': 'sid-1' });
          res.write('{"jsonrpc":"2.0"');
          res.socket.destroy();
          return;
        }
        reply({
          structuredContent: {
            threadId: args.threadId,
            messageId: 'm1',
            runId: 'r1',
            delivery: 'started',
          },
        });
        return;
      }
      if (name === 't3_thread_launch') {
        if (launchMode === 'drop_body') {
          res.writeHead(200, { 'content-type': 'application/json', 'mcp-session-id': 'sid-1' });
          res.end();
          return;
        }
        reply({ structuredContent: { threadId: 'mcp:launch:new1', runId: 'r-launch-1' } });
        return;
      }
      if (name === 't3_pending_request') {
        if (args.action === 'list') {
          reply({ structuredContent: { requestIds: ['req-1'] } });
          return;
        }
        if (args.action === 'read') {
          reply({ structuredContent: { question: 'Which port?' } });
          return;
        }
        reply({ structuredContent: { answered: true } });
        return;
      }
      if (name === 't3_thread_read') {
        reply({
          structuredContent: {
            thread: { threadId: args.threadId, status: 'waiting' },
            recentRuns: [],
            items: [{ id: 'appr-1', type: 'approval_request', status: 'waiting' }],
          },
        });
        return;
      }
      reply({ structuredContent: { ok: true, name, args } });
      return;
    }
    res.writeHead(400);
    res.end();
  });
});

function runCli(args, stdinText) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [script, ...args], {
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    let stdout = '';
    let stderr = '';
    child.stdout.on('data', (d) => {
      stdout += d.toString();
    });
    child.stderr.on('data', (d) => {
      stderr += d.toString();
    });
    child.on('error', reject);
    child.on('close', (status) => resolve({ status, stdout, stderr }));
    if (stdinText !== undefined) child.stdin.write(stdinText);
    child.stdin.end();
  });
}

await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
const { port } = server.address();
const origin = `http://127.0.0.1:${port}`;
const tokenPath = join(dir, 't3-mcp-token');

try {
  // Missing credential refuses with exit 4
  let r = await runCli(['status', '--token-file', tokenPath]);
  assert.equal(r.status, 4);
  assert.equal(JSON.parse(r.stdout).error.code, 'no_credential');

  // Over-permissive token file refuses with exit 4
  writeFileSync(
    tokenPath,
    JSON.stringify({
      origin,
      access_token: 'test-token-secret',
      expires_at: Date.now() + 86_400_000 * 10,
      environment_id: envId,
      access: 'full-access',
    }),
  );
  chmodSync(tokenPath, 0o644);
  r = await runCli(['status', '--token-file', tokenPath]);
  assert.equal(r.status, 4);
  assert.equal(JSON.parse(r.stdout).error.code, 'credential_permissions');

  // Mode 0600 passes status + SSE + requests + send
  chmodSync(tokenPath, 0o600);
  r = await runCli(['status', '--token-file', tokenPath]);
  assert.equal(r.status, 0, r.stderr);
  assert.equal(JSON.parse(r.stdout).environmentId, envId);

  sseReply = true;
  r = await runCli(['requests', '--thread', 'mcp:t1', '--token-file', tokenPath]);
  assert.equal(r.status, 0, r.stderr);
  const reqOut = JSON.parse(r.stdout);
  assert.equal(reqOut.questions.length, 1);
  assert.equal(reqOut.approvalCount, 1);

  // Send succeeds and unconfirmed orchestration_error returns exit 7
  sseReply = false;
  r = await runCli(
    ['send', '--thread', 'mcp:t1', '--client-request-id', 'cid-1', '--token-file', tokenPath],
    'hello worker',
  );
  assert.equal(r.status, 0, r.stderr);
  assert.equal(JSON.parse(r.stdout).runId, 'r1');

  sendMode = 'unconfirmed';
  r = await runCli(
    ['send', '--thread', 'mcp:t1', '--client-request-id', 'cid-2', '--token-file', tokenPath],
    'hello again',
  );
  assert.equal(r.status, 7);
  assert.equal(JSON.parse(r.stdout).error.code, 'delivery_unconfirmed');

  // Dropped response body or empty tool result after send also returns exit 7 (delivery_unconfirmed)
  sendMode = 'drop_body';
  r = await runCli(
    ['send', '--thread', 'mcp:t1', '--client-request-id', 'cid-3', '--token-file', tokenPath],
    'dropped body',
  );
  assert.equal(r.status, 7);
  assert.equal(JSON.parse(r.stdout).error.code, 'delivery_unconfirmed');

  sendMode = 'empty_result';
  r = await runCli(
    ['send', '--thread', 'mcp:t1', '--client-request-id', 'cid-4', '--token-file', tokenPath],
    'empty result',
  );
  assert.equal(r.status, 7);

  sendMode = 'abort_after_headers';
  r = await runCli(
    ['send', '--thread', 'mcp:t1', '--client-request-id', 'cid-5', '--token-file', tokenPath],
    'aborted stream',
  );
  assert.equal(r.status, 7);
  assert.equal(JSON.parse(r.stdout).error.code, 'delivery_unconfirmed');
  sendMode = 'ok';

  // --bootstrap rejects any payload carrying a message (including empty string)
  for (const msg of ['bypass', '']) {
    r = await runCli([
      'launch',
      '--bootstrap',
      '--payload',
      JSON.stringify({ projectId: 'p1', title: 'worker', message: msg }),
      '--token-file',
      tokenPath,
    ]);
    assert.equal(r.status, 4);
    assert.equal(JSON.parse(r.stdout).error.code, 'bootstrap_idle_only');
  }

  // Launch without contract/depth metadata refuses with exit 4
  r = await runCli([
    'launch',
    '--payload',
    JSON.stringify({ projectId: 'p1', title: 'worker', message: 'do work' }),
    '--token-file',
    tokenPath,
  ]);
  assert.equal(r.status, 4);
  assert.equal(JSON.parse(r.stdout).error.code, 'contract_required');

  // Launch with incomplete contract (missing allowed_scope/retry_limit) refuses with exit 4
  const validLaunch = {
    projectId: 'p1',
    title: 'worker',
    message: 'do work',
    clientRequestId: 'fm-t1-a0-launch',
    _meta: {
      task_id: 't1',
      depth: 2,
      contract: {
        goal: 'fix',
        done_when: [{ kind: 'command', value: 'true' }],
        allowed_scope: ['src/'],
        effects: 'local',
        delivery: 'pr',
        retry_limit: 2,
      },
    },
  };
  r = await runCli([
    'launch',
    '--payload',
    JSON.stringify({
      ...validLaunch,
      _meta: { ...validLaunch._meta, contract: { ...validLaunch._meta.contract, allowed_scope: [] } },
    }),
    '--token-file',
    tokenPath,
  ]);
  assert.equal(r.status, 4);
  assert.equal(JSON.parse(r.stdout).error.code, 'contract_invalid');
  r = await runCli([
    'launch',
    '--payload',
    JSON.stringify({ ...validLaunch, _meta: { ...validLaunch._meta, depth: 3 } }),
    '--token-file',
    tokenPath,
  ]);
  assert.equal(r.status, 4);

  // Valid contracted launch succeeds and strips _meta
  r = await runCli(['launch', '--payload', JSON.stringify(validLaunch), '--token-file', tokenPath]);
  assert.equal(r.status, 0, r.stderr);
  assert.equal(JSON.parse(r.stdout).threadId, 'mcp:launch:new1');

  // Ambiguous dropped response on launch exits 7
  launchMode = 'drop_body';
  r = await runCli(['launch', '--payload', JSON.stringify(validLaunch), '--token-file', tokenPath]);
  assert.equal(r.status, 7);
  assert.equal(JSON.parse(r.stdout).error.code, 'launch_unconfirmed');
  launchMode = 'ok';

  // Environment mismatch refuses with exit 4
  envId = 'env-other-9999';
  r = await runCli(['status', '--token-file', tokenPath]);
  assert.equal(r.status, 4);
  assert.equal(JSON.parse(r.stdout).error.code, 'environment_mismatch');

  // Missing required tool trips capability gate with exit 4
  envId = 'env-test-1234';
  toolsList = REQUIRED_TOOLS.filter((t) => t !== 't3_thread_configure');
  r = await runCli(['status', '--token-file', tokenPath]);
  assert.equal(r.status, 4);
  assert.equal(JSON.parse(r.stdout).error.code, 'capability_gate');

  console.log('t3-mcp checks passed');
} finally {
  server.close();
  rmSync(dir, { recursive: true, force: true });
}
