import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { REQUIRED_TOOLS } from '../js/t3-mcp.mjs';

const script = path.join(path.dirname(fileURLToPath(import.meta.url)), '../js/t3-catalog.mjs');
const dir = mkdtempSync(path.join(os.tmpdir(), 't3-catalog-'));
const searches = [];
const results = {
  initialize: () => ({ serverInfo: { name: 'fake-t3', version: '0.1.17' } }),
  'tools/list': () => ({ tools: REQUIRED_TOOLS.map((name) => ({ name })) }),
  'tools/call': ({ name, arguments: args }) => {
    if (name === 't3_environment_read') return { structuredContent: { environmentId: 'env-1' } };
    searches.push(args.search ?? null);
    return { structuredContent: { providers: [], echo: args.search ?? null } };
  },
};
const server = createServer(async (req, res) => {
  let raw = '';
  for await (const chunk of req) raw += chunk;
  const body = raw ? JSON.parse(raw) : {};
  const result = results[body.method]?.(body.params) ?? {};
  res.writeHead(200, { 'content-type': 'application/json', 'mcp-session-id': 'sid-1' });
  res.end(JSON.stringify({ jsonrpc: '2.0', id: body.id, result }));
});

function run(token, ...args) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [script, ...args], {
      env: { ...process.env, T3_ORCHESTRATOR_MCP_TOKEN: token },
    });
    let stdout = '';
    child.stdout.on('data', (chunk) => {
      stdout += chunk;
    });
    child.on('close', (status) => resolve({ status, stdout }));
  });
}

try {
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const token = path.join(dir, 'token');
  const credential = {
    origin: `http://127.0.0.1:${server.address().port}`,
    access_token: 'test',
    expires_at: Date.now() + 86_400_000,
    environment_id: 'env-1',
  };
  writeFileSync(token, JSON.stringify(credential), { mode: 0o600 });
  const done = await run(token, 'claude', 'kimi');
  assert.equal(done.status, 0);
  assert.deepEqual(JSON.parse(done.stdout).map((reply) => reply.echo), [null, 'claude', 'kimi']);
  assert.deepEqual(searches, [null, 'claude', 'kimi']);
  assert.notEqual((await run(path.join(dir, 'missing'), 'claude')).status, 0);
} finally {
  server.close();
  rmSync(dir, { recursive: true, force: true });
}
