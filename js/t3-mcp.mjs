#!/usr/bin/env node
// Standalone Streamable-HTTP MCP client (protocol 2025-06-18) for T3 Code 0.1.17+.
// Adapted from bin/fm-t3-mcp.mjs in kunchenguid/firstmate (MIT, Copyright (c) 2026 Kun Chen);
// see NOTICES.md for the full license text.
//
// Exit codes:
//   0  success (single JSON object on stdout)
//   1  transport or unexpected failure
//   2  invalid CLI usage
//   3  typed T3 tool or JSON-RPC request refusal
//   4  local/gate refusal (missing/expired/revoked credential, capability gate, env mismatch)
//   7  mutation sent whose outcome is unconfirmed (retry with the same clientRequestId only)

import { createHash, randomBytes } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import {
  chmodSync,
  existsSync,
  mkdirSync,
  readFileSync,
  realpathSync,
  renameSync,
  statSync,
  writeFileSync,
} from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

export const PROTOCOL = '2025-06-18';
export const REQUIRED_TOOLS = [
  't3_environment_read',
  'orchestrator_capabilities',
  't3_project_list',
  't3_project_create',
  't3_thread_launch',
  't3_thread_send',
  't3_thread_read',
  't3_thread_list',
  't3_thread_wait',
  't3_thread_configure',
  't3_thread_organize',
  't3_thread_interrupt',
  't3_pending_request',
];
export const OPTIONAL_TOOLS = ['t3_thread_group'];
const SCOPES = [
  'orchestration:read',
  'orchestration:operate',
  'settings:write',
  'source-control:write',
];
const EXPIRY_WARN_DAYS = 5;
const DAY_MS = 86_400_000;
const REQUEST_TIMEOUT_MS = 30_000;
const WAIT_SLICE_MS = 45_000;
const SESSION_CLOSE_TIMEOUT_MS = 2_000;
const REFUSED_REQUEST_CODES = new Set([-32700, -32600, -32601, -32602]);
const UNPROVEN_TOOL_ERROR = 'orchestration_error';
const TERMINAL_RUN = new Set(['completed', 'failed', 'cancelled', 'interrupted', 'rolled_back']);
const SESSIONS = new Set();

class Refusal extends Error {
  constructor(code, message, exit = 4, extra = {}) {
    super(message);
    this.code = code;
    this.exit = exit;
    this.extra = extra;
  }
}

function usage(message) {
  throw new Refusal('usage', message || 'invalid arguments', 2);
}

function parseFlags(argv) {
  const flags = { _: [] };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (!arg.startsWith('--')) {
      flags._.push(arg);
      continue;
    }
    const key = arg.slice(2);
    const next = argv[i + 1];
    if (next === undefined || next.startsWith('--')) {
      flags[key] = true;
    } else {
      flags[key] = next;
      i += 1;
    }
  }
  return flags;
}

function need(flags, key) {
  const value = flags[key];
  if (typeof value !== 'string' || value.length === 0) usage(`--${key} is required`);
  return value;
}

function parseJsonFlag(flags, key, optional = false) {
  if (flags[key] === undefined) {
    if (optional) return undefined;
    usage(`--${key} is required`);
  }
  try {
    return JSON.parse(String(flags[key]));
  } catch (err) {
    usage(`--${key} must be valid JSON: ${err.message}`);
  }
}

export function tokenFile(flags = {}, env = process.env) {
  if (typeof flags['token-file'] === 'string') return flags['token-file'];
  if (env.T3_ORCHESTRATOR_MCP_TOKEN) return env.T3_ORCHESTRATOR_MCP_TOKEN;
  const cfg = env.T3_ORCHESTRATOR_CONFIG_DIR || path.join(env.HOME || os.homedir(), '.config', 't3-orchestrator');
  return path.join(cfg, 't3-mcp-token');
}

export function resolveOrigin(flags = {}, env = process.env) {
  const raw =
    (typeof flags.url === 'string' && flags.url) ||
    env.T3_ORCHESTRATOR_T3_URL ||
    readRuntimeOrigin(flags['base-dir'] || env.T3CODE_HOME || path.join(env.HOME || os.homedir(), '.t3'));
  if (!raw) usage('no T3 server origin found; pass --url or start T3 Code');
  let url;
  try {
    url = new URL(raw);
  } catch {
    usage(`invalid T3 origin URL: ${raw}`);
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') usage('T3 origin must be http or https');
  return url.origin;
}

function readRuntimeOrigin(baseDir) {
  const runtimePath = path.join(baseDir, 'userdata', 'server-runtime.json');
  try {
    return JSON.parse(readFileSync(runtimePath, 'utf8')).origin || '';
  } catch {
    return '';
  }
}

export function readCredential(file, now = Date.now()) {
  if (!existsSync(file)) {
    throw new Refusal(
      'no_credential',
      `no T3 MCP credential at ${file}; run 't3-mcp.mjs login' or 'first-mate init --apply'`,
      4,
    );
  }
  const mode = statSync(file).mode & 0o777;
  if (mode & 0o077) {
    throw new Refusal(
      'credential_permissions',
      `credential ${file} has mode ${mode.toString(8)}; chmod 600 it or sign in again`,
      4,
    );
  }
  let cred;
  try {
    cred = JSON.parse(readFileSync(file, 'utf8'));
  } catch (err) {
    throw new Refusal('credential_unreadable', `credential ${file} is invalid JSON: ${err.message}`, 4);
  }
  for (const field of ['origin', 'access_token', 'expires_at', 'environment_id']) {
    if (!cred[field]) {
      throw new Refusal('credential_unreadable', `credential ${file} is missing ${field}`, 4);
    }
  }
  if (cred.expires_at <= now) {
    throw new Refusal(
      'credential_expired',
      `credential ${file} expired at ${new Date(cred.expires_at).toISOString()}; sign in again`,
      4,
    );
  }
  const daysLeft = (cred.expires_at - now) / DAY_MS;
  if (daysLeft <= EXPIRY_WARN_DAYS) {
    cred.warning = `credential expires in ${daysLeft.toFixed(1)} days`;
    process.stderr.write(`warning: ${cred.warning}\n`);
  }
  return cred;
}

function writeCredential(file, record) {
  mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
  const tmp = `${file}.${process.pid}.tmp`;
  writeFileSync(tmp, `${JSON.stringify(record)}\n`, { mode: 0o600, flag: 'wx' });
  chmodSync(tmp, 0o600);
  renameSync(tmp, file);
}

async function httpJson(url, init) {
  let res;
  try {
    res = await fetch(url, {
      ...init,
      signal: AbortSignal.timeout(init.timeoutMs ?? REQUEST_TIMEOUT_MS),
    });
  } catch (err) {
    throw new Refusal('transport', `cannot reach ${url}: ${err.cause?.code || err.name}: ${err.message}`, 1);
  }
  const text = await res.text();
  let body = null;
  try {
    body = text ? JSON.parse(text) : null;
  } catch {
    body = null;
  }
  return { res, body, text };
}

async function postJson(url, payload) {
  const { res, body } = await httpJson(url, {
    method: 'POST',
    headers: { 'content-type': 'application/json', accept: 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!res.ok || body === null) {
    const detail = body?.error_description || body?.error || body?.message || `HTTP ${res.status}`;
    throw new Refusal('oauth_failed', `${new URL(url).pathname} failed: ${detail}`, 3);
  }
  return body;
}

export class McpSession {
  constructor(origin, token, timeoutMs = REQUEST_TIMEOUT_MS) {
    this.origin = origin;
    this.token = token;
    this.sid = null;
    this.nextId = 1;
    this.timeoutMs = timeoutMs;
    this.server = null;
    SESSIONS.add(this);
  }

  async rpc(method, params, { notify = false, timeoutMs } = {}) {
    const body = notify
      ? { jsonrpc: '2.0', method, params }
      : { jsonrpc: '2.0', id: this.nextId++, method, params };
    const headers = {
      'content-type': 'application/json',
      accept: 'application/json, text/event-stream',
      authorization: `Bearer ${this.token}`,
      'mcp-protocol-version': PROTOCOL,
    };
    if (this.sid) headers['mcp-session-id'] = this.sid;
    let res;
    let text;
    try {
      res = await fetch(`${this.origin}/mcp`, {
        method: 'POST',
        headers,
        body: JSON.stringify(body),
        signal: AbortSignal.timeout(timeoutMs ?? this.timeoutMs),
      });
      this.sid = res.headers.get('mcp-session-id') ?? this.sid;
      text = await res.text();
    } catch (err) {
      throw new Refusal(
        'transport',
        `T3 at ${this.origin} is unreachable or closed mid-reply: ${err.cause?.code || err.name}: ${err.message}`,
        1,
      );
    }
    if (res.status === 401 || res.status === 403) {
      throw new Refusal('unauthorized', `T3 at ${this.origin} rejected credential (HTTP ${res.status})`, 4);
    }
    if (!res.ok && res.status !== 202) {
      throw new Refusal('transport', `T3 /mcp returned HTTP ${res.status}`, 1);
    }
    if (notify) return null;
    if (res.status === 202 || text.length === 0) {
      throw new Refusal('transport', `T3 /mcp returned empty reply for ${method}`, 1);
    }
    let msg = null;
    if ((res.headers.get('content-type') ?? '').includes('text/event-stream')) {
      for (const line of text.split('\n')) {
        if (!line.startsWith('data:')) continue;
        try {
          const parsed = JSON.parse(line.slice(5));
          if (parsed.id === body.id) msg = parsed;
        } catch {
          continue;
        }
      }
    } else {
      try {
        const parsed = JSON.parse(text);
        if (parsed?.id === body.id) msg = parsed;
      } catch {
        throw new Refusal('transport', 'T3 /mcp returned non-JSON body', 1);
      }
    }
    if (!msg || !('result' in msg || msg.error)) {
      throw new Refusal('transport', `T3 /mcp returned no matching reply for ${method}`, 1);
    }
    if (msg.error) {
      throw new Refusal(
        String(msg.error.code ?? 'rpc_error'),
        `T3 ${method} failed: ${msg.error.message ?? 'unknown error'}`,
        REFUSED_REQUEST_CODES.has(msg.error.code) ? 3 : 1,
      );
    }
    return msg.result;
  }

  async open() {
    this.server = await this.rpc('initialize', {
      protocolVersion: PROTOCOL,
      capabilities: {},
      clientInfo: { name: 't3-code-orchestrator', version: '0.2.0' },
    });
    await this.rpc('notifications/initialized', undefined, { notify: true });
    return this.server;
  }

  async call(name, args, opts) {
    const result = await this.rpc('tools/call', { name, arguments: args ?? {} }, opts);
    const data = result?.structuredContent ?? parseContentJson(result?.content);
    if (result?.isError) {
      const err = extractToolError(data, result?.content);
      throw new Refusal(err.code, `T3 ${name} failed: ${err.message}`, 3, { tool: name });
    }
    if (
      data === null ||
      typeof data !== 'object' ||
      Array.isArray(data) ||
      Object.keys(data).length === 0
    ) {
      throw new Refusal('empty_result', `T3 ${name} returned an empty or non-object result`, 1, {
        tool: name,
      });
    }
    return data;
  }

  async close() {
    if (!this.sid) return;
    try {
      await fetch(`${this.origin}/mcp`, {
        method: 'DELETE',
        headers: {
          authorization: `Bearer ${this.token}`,
          'mcp-protocol-version': PROTOCOL,
          'mcp-session-id': this.sid,
        },
        signal: AbortSignal.timeout(SESSION_CLOSE_TIMEOUT_MS),
      });
    } catch {
      // Server cleans up expired sessions on its own.
    }
  }
}

function parseContentJson(content) {
  if (!Array.isArray(content)) return null;
  for (const item of content) {
    if (item?.type !== 'text') continue;
    try {
      return JSON.parse(item.text);
    } catch {
      return { text: item.text };
    }
  }
  return null;
}

function extractToolError(data, content) {
  const err = data?.error ?? data ?? {};
  const text = Array.isArray(content)
    ? content
        .filter((c) => c?.type === 'text')
        .map((c) => c.text)
        .join(' ')
    : '';
  return {
    code: typeof err.code === 'string' && err.code ? err.code : UNPROVEN_TOOL_ERROR,
    message: String(err.message ?? err.detail ?? (text || 'unknown error')),
  };
}

export async function gate(session, cred) {
  const server = await session.open();
  const listed = await session.rpc('tools/list', {});
  const names = new Set((listed?.tools ?? []).map((t) => t.name));
  const missing = REQUIRED_TOOLS.filter((t) => !names.has(t));
  const version = server?.serverInfo?.version ?? null;
  if (missing.length > 0) {
    throw new Refusal(
      'capability_gate',
      `T3 ${version ?? '(unknown)'} at ${session.origin} lacks required tools: ${missing.join(', ')}`,
      4,
      { serverVersion: version, missing },
    );
  }
  const envRead = await session.call('t3_environment_read', {});
  const environmentId = envRead?.environmentId ?? envRead?.environment?.environmentId ?? null;
  if (!environmentId) {
    throw new Refusal('capability_gate', 't3_environment_read returned no environmentId', 4);
  }
  if (cred && cred.environment_id !== environmentId) {
    throw new Refusal(
      'environment_mismatch',
      `T3 at ${session.origin} is environment ${environmentId}, expected ${cred.environment_id}`,
      4,
      { environmentId, expected: cred.environment_id },
    );
  }
  return {
    serverVersion: envRead?.serverVersion ?? version,
    environmentId,
    tools: [...names].sort(),
    threadGroups: names.has('t3_thread_group'),
  };
}

async function verifiedSession(flags) {
  const cred = readCredential(tokenFile(flags));
  const session = new McpSession(cred.origin, cred.access_token);
  const g = await gate(session, cred);
  return { cred, session, gate: g };
}

function realOrRaw(p) {
  try {
    return realpathSync(p);
  } catch {
    return p;
  }
}

async function liveProjects(session) {
  const projects = [];
  let cursor;
  for (let page = 0; page < 100; page += 1) {
    const listed = await session.call('t3_project_list', {
      limit: 100,
      ...(cursor !== undefined ? { cursor } : {}),
    });
    projects.push(...(listed?.projects ?? []));
    if (listed?.nextCursor === null || listed?.nextCursor === undefined) break;
    cursor = listed.nextCursor;
  }
  return projects.filter((p) => !p.deletedAt);
}

async function verbLogin(flags) {
  const access = typeof flags.access === 'string' ? flags.access : 'full-access';
  if (access !== 'full-access') {
    usage('only --access full-access is supported for orchestrator MCP sessions');
  }
  const origin = resolveOrigin(flags);
  const file = tokenFile(flags);
  const t3 = typeof flags.t3 === 'string' ? flags.t3 : 't3';
  const label = typeof flags.label === 'string' ? flags.label : 't3-orchestrator';
  const redirect = 'http://127.0.0.1:1/t3-orch-callback';
  const reg = await postJson(`${origin}/oauth/mcp/register`, {
    client_name: label,
    redirect_uris: [redirect],
  });
  const verifier = randomBytes(48).toString('base64url');
  const challenge = createHash('sha256').update(verifier).digest('base64url');
  const state = randomBytes(12).toString('base64url');
  const resource = `${origin}/mcp`;
  const pairingArgs = ['auth', 'pairing', 'create'];
  if (typeof flags['base-dir'] === 'string') pairingArgs.push('--base-dir', flags['base-dir']);
  for (const scope of SCOPES) pairingArgs.push('--scope', scope);
  pairingArgs.push('--ttl', '2m', '--label', `${label}-mcp`, '--json');
  let pairing;
  try {
    pairing = JSON.parse(
      execFileSync(t3, pairingArgs, { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] }),
    );
  } catch (err) {
    throw new Refusal('pairing_failed', `failed to run '${t3} auth pairing create': ${err.message}`, 1);
  }
  if (!pairing?.credential) {
    throw new Refusal('pairing_failed', 't3 auth pairing create returned no credential', 1);
  }
  const decision = await postJson(`${origin}/oauth/mcp/decision`, {
    authorization: {
      response_type: 'code',
      client_id: reg.client_id,
      redirect_uri: redirect,
      code_challenge: challenge,
      code_challenge_method: 'S256',
      state,
      resource,
    },
    decision: { _tag: 'pairing-code', access, code: pairing.credential },
  });
  const back = new URL(decision.redirectTo);
  if (back.searchParams.get('state') !== state) {
    throw new Refusal('oauth_failed', 'OAuth state mismatch on decision redirect', 3);
  }
  const code = back.searchParams.get('code');
  if (!code) {
    throw new Refusal('oauth_failed', `decision returned no code: ${back.searchParams.get('error') ?? 'unknown'}`, 3);
  }
  const { res, body: tok } = await httpJson(`${origin}/oauth/mcp/token`, {
    method: 'POST',
    headers: { 'content-type': 'application/x-www-form-urlencoded', accept: 'application/json' },
    body: new URLSearchParams({
      grant_type: 'authorization_code',
      code,
      redirect_uri: redirect,
      client_id: reg.client_id,
      code_verifier: verifier,
      resource,
    }),
  });
  if (!res.ok || !tok?.access_token) {
    throw new Refusal('oauth_failed', `token exchange failed: ${tok?.error_description ?? `HTTP ${res.status}`}`, 3);
  }
  const issuedAt = Date.now();
  const session = new McpSession(origin, tok.access_token);
  const g = await gate(session, null);
  const record = {
    version: 1,
    origin,
    access_token: tok.access_token,
    issued_at: issuedAt,
    expires_at: issuedAt + Number(tok.expires_in) * 1000,
    scope: tok.scope,
    access,
    label,
    client_id: reg.client_id,
    environment_id: g.environmentId,
    server_version: g.serverVersion,
  };
  writeCredential(file, record);
  return {
    ok: true,
    tokenFile: file,
    origin,
    access,
    expiresAt: new Date(record.expires_at).toISOString(),
    environmentId: g.environmentId,
    serverVersion: g.serverVersion,
  };
}

async function verbStatus(flags) {
  const { cred, gate: g } = await verifiedSession(flags);
  return {
    ok: true,
    origin: cred.origin,
    access: cred.access,
    expiresAt: new Date(cred.expires_at).toISOString(),
    daysLeft: Number(((cred.expires_at - Date.now()) / DAY_MS).toFixed(1)),
    environmentId: g.environmentId,
    serverVersion: g.serverVersion,
    toolCount: g.tools.length,
    threadGroups: g.threadGroups,
    ...(cred.warning ? { credentialWarning: cred.warning } : {}),
  };
}

async function verbCapabilities(flags) {
  const { session } = await verifiedSession(flags);
  const search = typeof flags.search === 'string' ? { search: flags.search } : {};
  const caps = await session.call('orchestrator_capabilities', search);
  return { ok: true, ...caps };
}

async function verbProjects(flags) {
  const { session } = await verifiedSession(flags);
  return { ok: true, projects: await liveProjects(session) };
}

async function verbProjectEnsure(flags) {
  const rootPath = need(flags, 'root');
  if (!path.isAbsolute(rootPath)) usage('--root must be an absolute path');
  const { session } = await verifiedSession(flags);
  const want = realOrRaw(rootPath);
  const existing = (await liveProjects(session)).find((p) => realOrRaw(p.workspaceRoot ?? '') === want);
  if (existing) return { ok: true, projectId: existing.id, created: false };
  const created = await session.call('t3_project_create', {
    title: typeof flags.title === 'string' ? flags.title : path.basename(rootPath),
    workspaceRoot: want,
  });
  const projectId = created?.id ?? created?.projectId ?? created?.project?.id;
  if (!projectId) throw new Refusal('project_unconfirmed', 't3_project_create returned no project id', 1);
  return { ok: true, projectId, created: true };
}

async function verbThreads(flags) {
  const { session } = await verifiedSession(flags);
  const explicitLimit = flags.limit !== undefined ? Number(flags.limit) : null;
  const maxTotal = explicitLimit && Number.isFinite(explicitLimit) && explicitLimit > 0 ? explicitLimit : 500;
  const baseArgs = { allProjects: true };
  if (typeof flags.project === 'string') {
    delete baseArgs.allProjects;
    baseArgs.projectId = flags.project;
  }
  if (typeof flags['client-request-id'] === 'string') {
    baseArgs.clientRequestId = flags['client-request-id'];
  }
  const all = [];
  const seenCursors = new Set();
  let cursor = null;
  let nextCursor = null;
  for (let page = 0; page < 20; page += 1) {
    const remaining = maxTotal - all.length;
    if (remaining <= 0) break;
    const args = { ...baseArgs, limit: Math.min(50, remaining) };
    if (cursor) args.cursor = cursor;
    const listed = await session.call('t3_thread_list', args);
    const batch = Array.isArray(listed?.threads) ? listed.threads : [];
    all.push(...batch);
    nextCursor = listed?.nextCursor ?? null;
    if (!nextCursor || all.length >= maxTotal || seenCursors.has(nextCursor) || batch.length === 0) {
      break;
    }
    seenCursors.add(nextCursor);
    cursor = nextCursor;
  }
  return { ok: true, threads: all.slice(0, maxTotal), nextCursor };
}

function validateLaunchPayload(payload, flags) {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
    usage('--payload must be a JSON object');
  }
  if (typeof payload.title !== 'string' || !payload.title.trim()) {
    usage('launch payload requires a non-empty title');
  }
  const bootstrap = flags.bootstrap === true;
  if (bootstrap && (Object.hasOwn(payload, 'message') || Object.hasOwn(payload, 'attachments'))) {
    throw new Refusal(
      'bootstrap_idle_only',
      '--bootstrap is only valid for idle setup threads without a message or attachments',
      4,
    );
  }
  if (!bootstrap) {
    const meta = payload._meta;
    if (
      !meta ||
      typeof meta !== 'object' ||
      Array.isArray(meta) ||
      typeof meta.task_id !== 'string' ||
      !meta.task_id.trim() ||
      !Number.isInteger(meta.depth) ||
      meta.depth < 0 ||
      meta.depth > 2
    ) {
      throw new Refusal(
        'contract_required',
        'worker launch requires validated _meta {task_id, depth <= 2, contract} and clientRequestId (use --bootstrap only for idle setup threads)',
        4,
      );
    }
    const c = meta.contract;
    const validEffects = ['none', 'local', 'external'];
    const validDelivery = ['report', 'branch', 'pr'];
    const validCheckKinds = ['command', 'file', 'pr_green', 'assertion'];
    const checksValid =
      Array.isArray(c?.done_when) &&
      c.done_when.length > 0 &&
      c.done_when.every((item) =>
        typeof item === 'string'
          ? item.trim().length > 0
          : item &&
            typeof item === 'object' &&
            validCheckKinds.includes(item.kind) &&
            typeof item.value === 'string' &&
            item.value.trim().length > 0,
      );
    const scopeValid =
      Array.isArray(c?.allowed_scope) &&
      c.allowed_scope.length > 0 &&
      c.allowed_scope.every((s) => typeof s === 'string' && s.trim().length > 0);
    const retryValid =
      Number.isInteger(c?.retry_limit) && c.retry_limit >= 0 && c.retry_limit <= 5;
    if (
      !c ||
      typeof c !== 'object' ||
      Array.isArray(c) ||
      typeof c.goal !== 'string' ||
      !c.goal.trim() ||
      !checksValid ||
      !scopeValid ||
      !retryValid ||
      !validEffects.includes(c.effects) ||
      !validDelivery.includes(c.delivery) ||
      typeof payload.clientRequestId !== 'string' ||
      !payload.clientRequestId.trim()
    ) {
      throw new Refusal(
        'contract_invalid',
        'worker launch contract missing valid goal, done_when, allowed_scope, effects, delivery, retry_limit, or clientRequestId',
        4,
      );
    }
  }
  const clean = { ...payload };
  delete clean._meta;
  return clean;
}

async function verbLaunch(flags) {
  const payload = validateLaunchPayload(parseJsonFlag(flags, 'payload'), flags);
  const { session } = await verifiedSession(flags);
  try {
    const out = await session.call('t3_thread_launch', payload);
    if (typeof out?.threadId !== 'string' || !out.threadId) {
      throw new Refusal(
        'launch_unconfirmed',
        't3_thread_launch returned no threadId; inspect T3 before retrying',
        7,
      );
    }
    return { ok: true, ...out };
  } catch (err) {
    if (
      err instanceof Refusal &&
      (err.exit === 1 || err.exit === 7 || err.code === UNPROVEN_TOOL_ERROR)
    ) {
      throw new Refusal(
        'launch_unconfirmed',
        `launch outcome unproven (${err.message}); check T3 before retrying`,
        7,
        { cause: err.code },
      );
    }
    throw err;
  }
}

async function verbSend(flags) {
  const threadId = need(flags, 'thread');
  const clientRequestId = need(flags, 'client-request-id');
  const mode = typeof flags.mode === 'string' ? flags.mode : 'auto';
  const message =
    typeof flags['message-file'] === 'string'
      ? readFileSync(flags['message-file'], 'utf8')
      : typeof flags.message === 'string'
        ? flags.message
        : readFileSync(0, 'utf8');
  if (!message.trim()) usage('message text cannot be empty');
  const { session } = await verifiedSession(flags);
  try {
    const out = await session.call('t3_thread_send', { threadId, mode, message, clientRequestId });
    if (typeof out?.messageId !== 'string' || !out.messageId) {
      throw new Refusal(
        'delivery_unconfirmed',
        't3_thread_send returned no messageId; retry only with the same clientRequestId',
        7,
        { clientRequestId },
      );
    }
    return { ok: true, ...out };
  } catch (err) {
    if (
      err instanceof Refusal &&
      (err.exit === 1 || err.exit === 7 || err.code === UNPROVEN_TOOL_ERROR)
    ) {
      throw new Refusal(
        'delivery_unconfirmed',
        `send outcome unproven (${err.message}); retry only with the same clientRequestId`,
        7,
        { clientRequestId, cause: err.code },
      );
    }
    throw err;
  }
}

async function verbRead(flags) {
  const threadId = need(flags, 'thread');
  const view = typeof flags.view === 'string' ? flags.view : 'activity';
  const limit = Number(flags.limit || 32);
  const runLimit = Number(flags['run-limit'] || 4);
  const { session } = await verifiedSession(flags);
  const out = await session.call('t3_thread_read', {
    threadId,
    view,
    limit,
    runLimit,
    maxCharsPerItem: 2000,
  });
  return { ok: true, ...out };
}

async function verbWait(flags) {
  const threadId = need(flags, 'thread');
  const totalMs = Number(flags['timeout-ms'] || 30_000);
  const runId = typeof flags.run === 'string' ? flags.run : undefined;
  const { session } = await verifiedSession(flags);
  const deadline = Date.now() + totalMs;
  let last = null;
  while (true) {
    const slice = Math.max(1000, Math.min(WAIT_SLICE_MS, deadline - Date.now()));
    const args = { threadId, timeoutMs: slice, ...(runId ? { runId } : {}) };
    last = await session.call('t3_thread_wait', args, { timeoutMs: slice + 15_000 });
    if (!last?.timedOut || TERMINAL_RUN.has(last?.status) || Date.now() >= deadline) {
      return { ok: true, ...last };
    }
  }
}

async function verbConfigure(flags) {
  const threadId = need(flags, 'thread');
  const selection = parseJsonFlag(flags, 'model-selection', true);
  const { session } = await verifiedSession(flags);
  const args = selection ? { threadId, modelSelection: selection } : { threadId };
  const out = await session.call('t3_thread_configure', args);
  return { ok: true, ...out };
}

async function verbGroup(flags) {
  const threadId = need(flags, 'thread');
  const action = typeof flags.action === 'string' ? flags.action : 'group';
  const group = parseJsonFlag(flags, 'group', action === 'ungroup');
  const { session } = await verifiedSession(flags);
  const out = await session.call('t3_thread_group', {
    threadId,
    action,
    ...(group ? { group } : {}),
  });
  return { ok: true, ...out };
}

async function verbOrganize(flags) {
  const threadId = need(flags, 'thread');
  const action = need(flags, 'action');
  const { session } = await verifiedSession(flags);
  const out = await session.call('t3_thread_organize', { threadId, action });
  return { ok: true, ...out };
}

async function verbInterrupt(flags) {
  const threadId = need(flags, 'thread');
  const runId = typeof flags.run === 'string' ? flags.run : undefined;
  const { session } = await verifiedSession(flags);
  const out = await session.call('t3_thread_interrupt', {
    threadId,
    ...(runId ? { runId } : {}),
  });
  return { ok: true, ...out };
}

async function verbRequests(flags) {
  const threadId = need(flags, 'thread');
  const { session } = await verifiedSession(flags);
  const listed = await session.call('t3_pending_request', { action: 'list', threadId });
  const ids = listed?.requestIds ?? [];
  const questions = [];
  for (const requestId of ids) {
    const detail = await session.call('t3_pending_request', { action: 'read', threadId, requestId });
    questions.push({ requestId, ...detail });
  }
  const activity = await session.call('t3_thread_read', {
    threadId,
    view: 'activity',
    limit: 100,
    runLimit: 1,
    maxCharsPerItem: 500,
  });
  const approvals = (activity?.items ?? [])
    .filter((item) => item.type === 'approval_request' && item.status === 'waiting')
    .map((item) => item.id ?? item.itemId ?? 'approval');
  return { ok: true, threadId, questions, approvals, approvalCount: approvals.length };
}

async function verbRespond(flags) {
  const threadId = need(flags, 'thread');
  const requestId = need(flags, 'request');
  const answers = parseJsonFlag(flags, 'answers');
  const { session } = await verifiedSession(flags);
  const out = await session.call('t3_pending_request', {
    action: 'respond',
    threadId,
    requestId,
    answers,
  });
  return { ok: true, ...out };
}

const VERBS = {
  login: verbLogin,
  status: verbStatus,
  capabilities: verbCapabilities,
  projects: verbProjects,
  'project-ensure': verbProjectEnsure,
  threads: verbThreads,
  launch: verbLaunch,
  send: verbSend,
  read: verbRead,
  wait: verbWait,
  configure: verbConfigure,
  group: verbGroup,
  organize: verbOrganize,
  interrupt: verbInterrupt,
  requests: verbRequests,
  respond: verbRespond,
};

async function main() {
  const [verb, ...rest] = process.argv.slice(2);
  if (!verb || !VERBS[verb]) {
    usage(`unknown verb '${verb ?? ''}'; expected one of ${Object.keys(VERBS).join(', ')}`);
  }
  const flags = parseFlags(rest);
  const result = await VERBS[verb](flags);
  process.stdout.write(`${JSON.stringify(result)}\n`);
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main()
    .catch((err) => {
      const refusal =
        err instanceof Refusal
          ? err
          : new Refusal('unexpected', err?.message || String(err), 1);
      process.stdout.write(
        `${JSON.stringify({ ok: false, error: { code: refusal.code, message: refusal.message, ...refusal.extra } })}\n`,
      );
      process.stderr.write(`t3-mcp: ${refusal.code}: ${refusal.message}\n`);
      process.exitCode = refusal.exit;
    })
    .finally(async () => {
      await Promise.all([...SESSIONS].map((s) => s.close()));
    });
}
