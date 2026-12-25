import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { supports, goalStatus, failureClass, threadShape, maySwitch, queueReport, queueNotice } from '../js/plan-catalog.mjs';

const model = {
  id: 'example',
  options: [
    { id: 'fastMode', values: [false, true] },
    { id: 'effort', values: ['low', 'high'] },
  ],
};
const provider = { providerInstanceId: 'p', driverKind: 'driver', constraints: [], models: [model] };
const target = {
  instanceId: 'p',
  model: 'example',
  options: [
    { id: 'fastMode', value: false },
    { id: 'effort', value: 'high' },
  ],
};
const valid = (providers, selection = target) => supports(providers, selection, 'driver');
assert.equal(valid([provider]), true);
for (const items of [
  [],
  [provider, provider],
  [null],
  [{ ...provider, driverKind: 'other' }],
  [{ ...provider, constraints: ['disabled'] }],
  [{ ...provider, models: [] }],
  [{ ...provider, models: [model, model] }],
  [{ ...provider, models: [{ ...model, options: [] }] }],
  [{ ...provider, constraints: null }],
]) {
  assert.equal(valid(items), false);
}
for (const options of [
  [{ id: 'fastMode', value: 0 }],
  [{ id: 'effort', value: 'max' }],
  [null],
  [...target.options, ...target.options],
  { bad: true },
  [{ id: 'unrecognized', value: 'a' }],
]) {
  assert.equal(valid([provider], { ...target, options }), false);
}
assert.equal(supports([provider], target, undefined), false);

const db = new DatabaseSync(':memory:');
db.exec(`CREATE TABLE orchestration_v2_projection_threads(thread_id,active_provider_thread_id);
CREATE TABLE orchestration_v2_projection_provider_threads(thread_id,provider_thread_id,payload_json);
INSERT INTO orchestration_v2_projection_threads VALUES ('t','p');
INSERT INTO orchestration_v2_projection_provider_threads VALUES ('t','old','{"goal":{"status":"paused"}}');`);
assert.throws(() => goalStatus(db, 't'));
assert.throws(() => goalStatus(db, 'missing'));
db.exec("INSERT INTO orchestration_v2_projection_provider_threads VALUES ('t','p','{}')");
assert.equal(goalStatus(db, 't'), null);
for (const status of ['active', 'paused', 'complete', 'usage_limited', 'blocked', 'budget_limited']) {
  db.prepare(
    "UPDATE orchestration_v2_projection_provider_threads SET payload_json=? WHERE provider_thread_id='p'",
  ).run(JSON.stringify({ goal: { status } }));
  assert.equal(goalStatus(db, 't'), status);
}
db.exec(`UPDATE orchestration_v2_projection_provider_threads SET payload_json='{"goal":{}}'`);
assert.throws(() => goalStatus(db, 't'));
db.exec(`CREATE TABLE orchestration_v2_projection_turn_items(thread_id,run_id,type,status,ordinal,payload_json);
INSERT INTO orchestration_v2_projection_turn_items VALUES
  ('t','r1','error','completed',1,'{"failure":{"class":"transport_error"}}'),
  ('t','r1','error','failed',2,'{"failure":{"class":"usage_limit"}}'),
  ('t','r2','error','failed',3,'{}');`);
assert.equal(failureClass(db, 't', 'r1'), 'usage_limit');
assert.equal(failureClass(db, 't', 'r2'), null);
assert.equal(failureClass(db, 't', 'missing'), null);
assert.equal(failureClass(db, 't', null), null);
db.close();

const ready = {
  status: 'completed',
  activeRunId: null,
  latestRunId: 'r',
  pendingRequestCount: 0,
  archived: false,
  settled: false,
  snoozed: false,
};
assert.equal(maySwitch(ready), true);
for (const key of Object.keys(ready)) {
  const partial = { ...ready };
  delete partial[key];
  assert.equal(threadShape(partial), false, key);
  assert.equal(maySwitch(partial), false, key);
}
for (const extra of [
  { pendingRequestCount: 1 },
  { pendingRequestCount: false },
  { settled: true },
  { snoozed: true },
  { archived: true },
  { waitingForInput: true },
  { readOnly: true },
  { activeRunId: 'a' },
  { blockedOnThreadWait: true },
  { pendingBackgroundTasks: [{ taskId: 't', awaited: true }] },
  { pendingBackgroundTasks: [{}] },
  { pendingBackgroundTasks: 'changed' },
  { status: 'new_status' },
]) {
  assert.equal(maySwitch({ ...ready, ...extra }), false);
}

const report = {
  threadId: 'mcp:00000000-0000-4000-8000-000000000001',
  key: 'a'.repeat(24),
  message: 'report',
  operation: 'report',
};
const readyHub = {
  threadId: report.threadId,
  archived: false,
  snoozed: false,
  settled: false,
  pendingRequestCount: 0,
  status: 'running',
  activeRunId: 'run',
  latestRunId: 'run',
};
function exerciseReport(thread, delivery = 'queued', request = report) {
  const calls = [];
  function* call(name, args) {
    calls.push([name, args]);
    if (name === 't3_thread_read') return { thread };
    assert.equal(name, 't3_thread_send');
    assert.deepEqual(args, {
      threadId: report.threadId,
      mode: 'queue',
      message: report.message,
      clientRequestId: report.key,
    });
    return { threadId: report.threadId, delivery, messageId: 'message', runId: 'new' };
  }
  const result = queueReport(call, request).next().value;
  return { result, calls };
}
for (const change of [
  { pendingRequestCount: 1 },
  { waitingForInput: true },
  { snoozed: true },
  { archived: true },
  { readOnly: true },
  { threadId: 'mcp:00000000-0000-4000-8000-000000000002' },
  { pendingRequestCount: null },
]) {
  const { calls, result } = exerciseReport({ ...readyHub, ...change });
  assert.equal(calls.length, 1);
  assert.equal(result.outcome, 'deferred');
}
assert.equal(exerciseReport(readyHub).result.messageId, 'message');
assert.equal(exerciseReport(readyHub, 'started').result.outcome, 'queued');
assert.throws(() => exerciseReport(readyHub, 'answered'));
assert.throws(() => exerciseReport(readyHub, 'steered'));
assert.equal(
  exerciseReport(readyHub, 'queued', { ...report, operation: 'reportCheck' }).calls.length,
  1,
);

const notice = {
  threadId: report.threadId,
  key: 'b'.repeat(24),
  message: '[plan-failover] quota devin: 100% left; next reset soon.',
  operation: 'notice',
};
function exerciseNotice(thread, delivery = 'queued', request = notice) {
  const calls = [];
  function* call(name, args) {
    calls.push([name, args]);
    if (name === 't3_thread_read') return { thread };
    assert.equal(name, 't3_thread_send');
    assert.deepEqual(args, {
      threadId: notice.threadId,
      mode: 'queue',
      message: notice.message,
      clientRequestId: notice.key,
    });
    return { threadId: notice.threadId, delivery, messageId: 'notice-message', runId: 'notice-run' };
  }
  const result = queueNotice(call, request).next().value;
  return { result, calls };
}
for (const change of [
  { status: 'running', activeRunId: 'run' },
  { status: 'queued', activeRunId: 'run', pendingRequestCount: 2 },
]) {
  const { calls, result } = exerciseNotice({ ...readyHub, ...change });
  assert.equal(calls.length, 2);
  assert.equal(result.outcome, 'queued');
  assert.equal(result.messageId, 'notice-message');
}
for (const change of [
  { waitingForInput: true },
  { snoozed: true },
  { archived: true },
  { readOnly: true },
  { blockedOnThreadWait: true },
  { pendingBackgroundTasks: [{ taskId: 't', awaited: true }] },
  { threadId: 'mcp:00000000-0000-4000-8000-000000000002' },
]) {
  const { calls, result } = exerciseNotice({ ...readyHub, ...change });
  assert.equal(calls.length, 1);
  assert.equal(result.outcome, 'deferred');
}
assert.throws(() => exerciseNotice(readyHub, 'answered'));

console.log('plan-catalog checks passed');
