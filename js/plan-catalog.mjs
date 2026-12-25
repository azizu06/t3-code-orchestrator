// Catalog data changes with T3 versions, login state, and provider availability.
// Require one exact descriptor per setting. Never coerce false into numeric zero.
function unique(rows, key, value) {
  if (!Array.isArray(rows) || typeof value !== 'string' || !value) return undefined;
  const matches = rows.filter((row) => row?.[key] === value);
  return matches.length === 1 ? matches[0] : undefined;
}

export function supports(providers, selection, driver) {
  const instance = unique(providers, 'providerInstanceId', selection?.instanceId);
  if (
    !driver ||
    instance?.driverKind !== driver ||
    !Array.isArray(instance.constraints) ||
    instance.constraints.length
  ) {
    return false;
  }
  const model = unique(instance.models, 'id', selection.model);
  if (!model || !Array.isArray(selection.options)) return false;
  const seen = new Set();
  return selection.options.every((option) => {
    const descriptor = unique(model.options, 'id', option?.id);
    if (!descriptor || seen.has(option.id) || !Array.isArray(descriptor.values)) return false;
    seen.add(option.id);
    return (
      ['string', 'boolean', 'number'].includes(typeof option.value) &&
      descriptor.values.includes(option.value)
    );
  });
}

// MCP thread summaries omit native goals. Read only the current provider's status.
export function goalStatus(db, threadId) {
  const rows = db
    .prepare(
      `
    SELECT json_type(p.payload_json,'$.goal') AS kind,
           json_extract(p.payload_json,'$.goal.status') AS status
    FROM orchestration_v2_projection_threads t
    JOIN orchestration_v2_projection_provider_threads p ON p.thread_id=t.thread_id
      AND p.provider_thread_id=t.active_provider_thread_id
    WHERE t.thread_id=?`,
    )
    .all(threadId);
  if (rows.length !== 1) throw new Error('Unknown active provider thread');
  const { kind, status } = rows[0];
  if (kind === null || kind === 'null') return null;
  if (kind !== 'object' || typeof status !== 'string' || !status) {
    throw new Error('Unknown native goal state');
  }
  return status;
}

export function failureClass(db, threadId, runId) {
  const row = db
    .prepare(
      `
    SELECT json_extract(payload_json,'$.failure.class') AS class
    FROM orchestration_v2_projection_turn_items
    WHERE thread_id=? AND run_id=? AND type='error' AND status='failed'
    ORDER BY ordinal DESC LIMIT 1`,
    )
    .get(threadId, runId);
  return typeof row?.class === 'string' ? row.class : null;
}

// Required fields must still exist even when they are null or false. T3
// omits some optional fields on idle threads, including the background list.
export function threadShape(thread) {
  const run = (value) => value === null || (typeof value === 'string' && value.length > 0);
  const optionalFlag = (value) => value == null || typeof value === 'boolean';
  return (
    !!thread &&
    typeof thread.status === 'string' &&
    ['archived', 'settled', 'snoozed'].every((key) => typeof thread[key] === 'boolean') &&
    ['waitingForInput', 'readOnly', 'blockedOnThreadWait'].every((key) =>
      optionalFlag(thread[key]),
    ) &&
    Number.isSafeInteger(thread.pendingRequestCount) &&
    thread.pendingRequestCount >= 0 &&
    run(thread.activeRunId) &&
    run(thread.latestRunId) &&
    (thread.pendingBackgroundTasks == null ||
      (Array.isArray(thread.pendingBackgroundTasks) &&
        thread.pendingBackgroundTasks.every(
          (task) =>
            typeof task?.taskId === 'string' &&
            task.taskId.length > 0 &&
            optionalFlag(task.awaited),
        )))
  );
}

const idle = new Set(['idle', 'completed', 'failed', 'cancelled', 'interrupted', 'rolled_back']);
export function maySwitch(thread) {
  return (
    threadShape(thread) &&
    thread.pendingRequestCount === 0 &&
    !thread.waitingForInput &&
    !thread.archived &&
    !thread.readOnly &&
    !thread.settled &&
    !thread.snoozed &&
    !thread.blockedOnThreadWait &&
    !thread.pendingBackgroundTasks?.some((task) => task.awaited) &&
    idle.has(thread.status) &&
    thread.activeRunId === null
  );
}

// CLI "thread send" can answer a question. This path has no answer operation.
export function* queueReport(call, request) {
  const { threadId, operation, key, message } = request;
  const { thread } = yield* call('t3_thread_read', {
    threadId,
    view: 'activity',
    limit: 1,
    runLimit: 1,
  });
  if (
    !threadShape(thread) ||
    thread.threadId !== threadId ||
    thread.archived ||
    thread.snoozed ||
    thread.settled ||
    thread.readOnly ||
    thread.waitingForInput ||
    thread.pendingRequestCount !== 0
  ) {
    return { outcome: 'deferred' };
  }
  if (operation === 'reportCheck') return { outcome: 'ready' };
  if (
    operation !== 'report' ||
    !/^[a-f0-9]{24}$/.test(key) ||
    typeof message !== 'string' ||
    !message.trim()
  ) {
    throw new Error('Invalid report');
  }
  const reply = yield* call('t3_thread_send', {
    threadId,
    mode: 'queue',
    message,
    clientRequestId: key,
  });
  if (
    reply?.threadId !== threadId ||
    !['started', 'queued'].includes(reply.delivery) ||
    typeof reply.messageId !== 'string' ||
    !reply.messageId ||
    typeof reply.runId !== 'string' ||
    !reply.runId
  ) {
    throw new Error('Unconfirmed queue receipt');
  }
  return { outcome: 'queued', messageId: reply.messageId, runId: reply.runId };
}

export function* queueNotice(call, request) {
  const { threadId, operation, key, message } = request;
  const { thread } = yield* call('t3_thread_read', {
    threadId,
    view: 'activity',
    limit: 1,
    runLimit: 1,
  });
  if (
    !threadShape(thread) ||
    thread.threadId !== threadId ||
    thread.archived ||
    thread.snoozed ||
    thread.settled ||
    thread.readOnly ||
    thread.waitingForInput ||
    thread.blockedOnThreadWait ||
    thread.pendingBackgroundTasks?.some((task) => task.awaited)
  ) {
    return { outcome: 'deferred' };
  }
  if (
    operation !== 'notice' ||
    !/^[a-f0-9]{24}$/.test(key) ||
    typeof message !== 'string' ||
    !message.trim()
  ) {
    throw new Error('Invalid notice');
  }
  const reply = yield* call('t3_thread_send', {
    threadId,
    mode: 'queue',
    message,
    clientRequestId: key,
  });
  if (
    reply?.threadId !== threadId ||
    !['started', 'queued'].includes(reply.delivery) ||
    typeof reply.messageId !== 'string' ||
    !reply.messageId ||
    typeof reply.runId !== 'string' ||
    !reply.runId
  ) {
    throw new Error('Unconfirmed notice receipt');
  }
  return { outcome: 'queued', messageId: reply.messageId, runId: reply.runId };
}
