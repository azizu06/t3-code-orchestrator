#!/usr/bin/env node

import { McpSession, gate, readCredential, tokenFile } from './t3-mcp.mjs';

const cred = readCredential(tokenFile());
const session = new McpSession(cred.origin, cred.access_token);
try {
  await gate(session, cred);
  const replies = [await session.call('orchestrator_capabilities', {})];
  for (const search of process.argv.slice(2)) {
    replies.push(await session.call('orchestrator_capabilities', { search }));
  }
  process.stdout.write(`${JSON.stringify(replies)}\n`);
} catch (error) {
  process.stderr.write(`t3-catalog: ${error.message}\n`);
  process.exitCode = 1;
} finally {
  await session.close();
}
