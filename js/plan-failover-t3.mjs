// Use the installed T3 CLI's local-tool session, including its normal authentication
// and cleanup. "t3 thread send" may answer a pending question, so send via the
// server's queue tool directly. The CLI bundle layout is checked before any call.
import { readFileSync, readdirSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { supports, goalStatus, failureClass, threadShape, maySwitch, queueReport, queueNotice } from './plan-catalog.mjs';

const [root] = process.argv.slice(2);
const request = JSON.parse(readFileSync(0, 'utf8'));
contract(
  [
    'probe',
    'catalog',
    'read',
    'configure',
    'queue',
    'notice',
    'report',
    'reportCheck',
    'routineGroup',
  ].includes(request.operation),
);
const files = readdirSync(root);
function moduleName(prefix) {
  const matches = files.filter((name) => name.startsWith(prefix + '-') && name.endsWith('.mjs'));
  if (matches.length !== 1) throw new Error('Unrecognized T3 CLI bundle');
  return matches[0];
}
function contract(condition) {
  if (!condition) throw new Error('T3 local-tool API contract changed; plan failover is held');
}

const load = (name) => import(pathToFileURL(join(root, name)));
const source = (name) => readFileSync(join(root, name), 'utf8');
const cli = source(moduleName('binCli'));
function cliDependency(prefix) {
  const name = [...cli.matchAll(/from"\.\/([^"]+)"/g)]
    .map((match) => match[1])
    .find((value) => value.startsWith(prefix + '-'));
  contract(name);
  return name;
}
const threadEntryName = cli.match(/import\(`\.\/(thread-[^`]+\.mjs)`\)/)?.[1];
contract(threadEntryName);
const threadImpl = source(threadEntryName).match(
  /export\{h as threadCommand\}from"\.\/(thread-[^"]+)"/,
)?.[1];
contract(threadImpl);
const threadApi = source(threadImpl);
contract(
  threadApi.includes('J as _,ThreadServerUnreachableError as a') &&
    threadApi.includes('cli.thread.withThreadTools') &&
    threadApi.includes('makeThreadTools'),
);

const modules = Object.fromEntries(
  ['Schema', 'Command', 'NodeServices', 'NodeCrypto', 'Net', 'FetchHttpClient', 'NodeRuntime'].map(
    (prefix) => [prefix, cliDependency(prefix)],
  ),
);
// The T3 bundle exposes these aliases for its own CLI. Check the exact
// import/export bindings before constructing a session or invoking a tool.
const schemaSource = source(modules.Schema);
for (const binding of ['Defect as m', 'F_ as Dc', 'mergeAll as Hd', 'g0 as ll']) {
  contract(schemaSource.includes(binding));
}
const commandSource = source(modules.Command);
for (const binding of ['runWith as i', 'Qn as c', 'make as t']) {
  contract(commandSource.includes(binding));
}
for (const binding of [
  '{t as e}from"./NodeRuntime-',
  '{t}from"./NodeCrypto-',
  '{t as n}from"./NodeServices-',
  '{n as i}from"./Net-',
  '{r as N}from"./FetchHttpClient-',
]) {
  contract(cli.includes(binding));
}
const [
  { _: withThreadTools },
  schema,
  command,
  { t: services },
  { t: crypto },
  { n: net },
  { r: fetchHttp },
  { t: runMain },
] = await Promise.all([load(threadImpl), ...Object.values(modules).map(load)]);
for (const fn of [
  withThreadTools,
  schema.m,
  schema.Dc,
  schema.ll,
  schema.Hd,
  command.t,
  command.c,
  command.i,
  runMain,
]) {
  contract(typeof fn === 'function');
}
for (const layer of [services, crypto, net, fetchHttp]) {
  contract(typeof layer?.build === 'function');
}

const schemaUnknown = schema.m();
const effect = schema.Dc;
function* snapshot(client, threadId) {
  const { modelSelection } = yield* client.call('t3_thread_configure', { threadId }, schemaUnknown);
  const selection = modelSelection && { ...modelSelection, options: modelSelection.options ?? [] };
  const result = yield* client.call(
    't3_thread_read',
    {
      threadId,
      view: 'activity',
      limit: 32,
      runLimit: 2,
      maxCharsPerItem: 1500,
    },
    schemaUnknown,
  );
  const { thread, recentRuns, items } = result;
  contract(
    threadShape(thread) &&
      thread.threadId === threadId &&
      typeof selection?.model === 'string' &&
      typeof selection.instanceId === 'string' &&
      selection.model === thread.model &&
      selection.instanceId === thread.providerInstanceId &&
      Array.isArray(recentRuns) &&
      Array.isArray(items),
  );
  const latestRun = recentRuns.find((run) => run.runId === thread.latestRunId) ?? null;
  contract(thread.latestRunId === null || latestRun?.runId === thread.latestRunId);
  const errors = items
    .filter((item) => item.type === 'error' && item.runId === thread.latestRunId)
    .map((item) => item.text)
    .filter((message) => typeof message === 'string');
  if (typeof latestRun?.error === 'string') errors.push(latestRun.error);
  const db = new DatabaseSync(join(process.env.T3CODE_HOME, 'userdata/statev2.sqlite'), {
    readOnly: true,
  });
  let goal;
  let failure;
  try {
    goal = goalStatus(db, threadId);
    failure = failureClass(db, threadId, thread.latestRunId);
  } finally {
    db.close();
  }
  return {
    thread,
    selection,
    latestRun,
    goalStatus: goal,
    failureClass: failure,
    error: errors.join('\n'),
  };
}

function fingerprint(selection) {
  return JSON.stringify([
    selection.instanceId,
    selection.model,
    [...(selection.options ?? [])].map(({ id, value }) => [id, value]).sort(),
  ]);
}

// This path validates the real bundle without opening a client or reading user data.
if (request.operation === 'probe') {
  console.log(JSON.stringify({ outcome: 'compatible', contract: 1 }));
} else {
  startSession();
}

function startSession() {
  const cmd = command.t('plan-failover-t3').pipe(
    command.c(() =>
      withThreadTools({ json: true, baseDir: { _tag: 'None' } }, (client) =>
        effect(function* () {
          const { threadId, operation } = request;
          if (operation === 'routineGroup') {
            contract(/^thread:project:[a-f0-9-]+:[a-f0-9-]+$/.test(threadId));
            const read = () =>
              client.call(
                't3_thread_read',
                { threadId, view: 'activity', limit: 1, runLimit: 1 },
                schemaUnknown,
              );
            const { thread } = yield* read();
            contract(
              thread.threadId === threadId &&
                thread.projectId === request.project &&
                thread.createdBy === 'agent' &&
                thread.creationSource === 'mcp' &&
                !thread.parentThreadId &&
                thread.title === request.title &&
                thread.title.startsWith('routine · ') &&
                thread.archived === false,
            );
            if (thread.group != null || !request.apply) {
              return console.log(JSON.stringify({ outcome: thread.group ? 'existing' : 'loose' }));
            }
            contract(request.group.name === 'Routines');
            yield* client.call(
              't3_thread_group',
              { threadId, action: 'group', group: request.group },
              schemaUnknown,
            );
            const verified = yield* read();
            contract(verified.thread.group?.id === request.group.id);
            return console.log(JSON.stringify({ outcome: 'grouped' }));
          }
          contract(typeof client.call === 'function' && /^mcp:(?:launch:)?[a-f0-9-]+$/.test(threadId));
          if (operation === 'report' || operation === 'reportCheck') {
            const result = yield* queueReport(
              (name, args) => client.call(name, args, schemaUnknown),
              request,
            );
            return console.log(JSON.stringify(result));
          }
          if (operation === 'notice') {
            const result = yield* queueNotice(
              (name, args) => client.call(name, args, schemaUnknown),
              request,
            );
            return console.log(JSON.stringify(result));
          }
          if (operation === 'catalog') {
            const caps = yield* client.call('orchestrator_capabilities', {}, schemaUnknown);
            contract(Array.isArray(caps.providers));
            contract(caps.providers.length > 0);
            const allowed = request.targets.map(({ selection, driver }) =>
              supports(caps.providers, selection, driver),
            );
            return console.log(JSON.stringify({ allowed }));
          }
          // Keep the final thread check adjacent to the write.
          const caps =
            operation === 'read'
              ? null
              : yield* client.call('orchestrator_capabilities', {}, schemaUnknown);
          const state = yield* snapshot(client, threadId);
          if (operation === 'read') return console.log(JSON.stringify(state));
          let response = { outcome: 'deferred' };
          if (
            (state.goalStatus === null || state.goalStatus === 'complete') &&
            maySwitch(state.thread) &&
            state.thread.latestRunId === request.expectedRunId &&
            state.thread.activeRunId === request.expectedActiveRunId &&
            fingerprint(state.selection) === fingerprint(request.expectedSelection)
          ) {
            const target = operation === 'configure' ? request.selection : state.selection;
            if (!supports(caps.providers, target, request.driver)) {
              return console.log(JSON.stringify({ outcome: 'deferred', reason: 'catalog' }));
            }
            if (operation === 'configure') {
              yield* client.call(
                't3_thread_configure',
                { threadId, modelSelection: request.selection },
                schemaUnknown,
              );
              const verified = yield* snapshot(client, threadId);
              response = { outcome: 'configured', verified };
            } else if (operation === 'queue') {
              const delivered = yield* client.call(
                't3_thread_send',
                {
                  threadId,
                  mode: 'queue',
                  message: request.message,
                  clientRequestId: request.key,
                },
                schemaUnknown,
              );
              contract(
                delivered?.threadId === threadId &&
                  ['queued', 'started', 'steered'].includes(delivered.delivery) &&
                  typeof delivered.messageId === 'string' &&
                  delivered.messageId.length > 0,
              );
              response = {
                outcome: 'queued',
                runId: delivered.runId,
                messageId: delivered.messageId,
              };
            }
          }
          return console.log(JSON.stringify(response));
        }),
      ),
    ),
  );
  runMain(
    schema.ll(command.i(cmd, { version: '1' })([]), schema.Hd(services, crypto, net, fetchHttp)),
    { disableErrorReporting: true },
  );
}
