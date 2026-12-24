import assert from 'node:assert/strict';
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const dir = mkdtempSync(join(tmpdir(), 't3-adapter-test-'));
const script = fileURLToPath(new URL('../js/plan-failover-t3.mjs', import.meta.url));
const write = (name, text) => writeFileSync(join(dir, name + '-fixture.mjs'), text);

function probe(ok) {
  const result = spawnSync(process.execPath, [script, dir], {
    input: JSON.stringify({ operation: 'probe' }),
    encoding: 'utf8',
    timeout: 5000,
  });
  assert.ifError(result.error);
  assert.doesNotMatch(result.stderr, /SESSION_OPENED/);
  if (ok) {
    assert.equal(result.status, 0, result.stderr);
    assert.deepEqual(JSON.parse(result.stdout), { outcome: 'compatible', contract: 1 });
  } else {
    assert.notEqual(result.status, 0);
    assert.match(result.stderr, /API contract changed|Unrecognized T3 CLI bundle/);
  }
}

try {
  write(
    'binCli',
    [
      'import(`./thread-fixture.mjs`)',
      'import{x}from"./Schema-fixture.mjs"',
      'import{x}from"./Command-fixture.mjs"',
      'import{t as e}from"./NodeRuntime-fixture.mjs"',
      'import{t}from"./NodeCrypto-fixture.mjs"',
      'import{t as n}from"./NodeServices-fixture.mjs"',
      'import{n as i}from"./Net-fixture.mjs"',
      'import{r as N}from"./FetchHttpClient-fixture.mjs"',
    ].join(';'),
  );
  write('thread', 'export{h as threadCommand}from"./thread-impl-fixture.mjs"');
  const trap = '()=>{throw Error("SESSION_OPENED")}';
  write(
    'thread-impl',
    `// cli.thread.withThreadTools makeThreadTools
    const J=${trap},ThreadServerUnreachableError=1; export{J as _,ThreadServerUnreachableError as a}`,
  );
  write(
    'Schema',
    'const Defect=()=>({}),F_=()=>{},mergeAll=F_,g0=F_; export{Defect as m,F_ as Dc,mergeAll as Hd,g0 as ll}',
  );
  write(
    'Command',
    `const make=${trap},runWith=make,Qn=make;export{runWith as i,Qn as c,make as t}`,
  );
  for (const [name, key] of Object.entries({
    NodeCrypto: 't',
    NodeServices: 't',
    Net: 'n',
    FetchHttpClient: 'r',
  })) {
    write(name, `export const ${key}={build(){}}`);
  }
  write('NodeRuntime', `export const t=${trap}`);
  probe(true);
  write('NodeRuntime', 'export const t=42');
  probe(false);
  write('NodeRuntime', `export const t=${trap}`);
  write('thread', 'export{z as threadCommand}from"./thread-impl-fixture.mjs"');
  probe(false);
  write('binCli-other', '');
  probe(false);
  console.log('plan-adapter checks passed');
} finally {
  rmSync(dir, { recursive: true, force: true });
}
