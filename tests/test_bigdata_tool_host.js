// Offline host dispatch only. No actual tool or forecast is invoked.
const assert = require('node:assert/strict');
const {test} = require('node:test');
const {serveBigdataTools} = require('../scripts/bigdata_tool_host.js');

const find = 'mcp__codex_apps__bigdata_com_find_securities';
const tearsheet = 'mcp__codex_apps__bigdata_com_bigdata_company_tearsheet';
const line = (id, name, args = {}) => 'BIGDATA_TOOL_REQUEST ' +
  JSON.stringify({id, name, arguments: args}) + '\n';

test('actual named tools are awaited and their opaque results reach only stdin', async () => {
  const calls = [];
  const secrets = {content: [{type: 'text', text: 'SYNTHETIC_PRIVATE_PROVIDER_BODY'}]};
  const tools = {
    [find]: async args => {calls.push([find, args]); return secrets;},
    [tearsheet]: async args => {calls.push([tearsheet, args]); return secrets;},
    write_stdin: async args => {
      assert.equal(args.session_id, 42);
      const reply = JSON.parse(args.chars);
      assert.deepEqual(reply.result, secrets);
      if (reply.id === 1) return {session_id: 42, output: line(2, tearsheet, {rp_entity_id: 'MOCK'})};
      return {exit_code: 0, output: 'OFFLINE_PASS\r\n'};
    },
  };
  const result = await serveBigdataTools(tools, {session_id: 42, output: line(1, find, {query: '6857'})});
  assert.deepEqual(calls, [[find, {query: '6857'}], [tearsheet, {rp_entity_id: 'MOCK'}]]);
  assert.deepEqual(result, {exit_code: 0, output: 'OFFLINE_PASS'});
  assert(!JSON.stringify(result).includes('PRIVATE_PROVIDER'));
});

test('partial tool request lines and process exit codes are preserved', async () => {
  const request = line(1, find);
  let polls = 0;
  const tools = {
    [find]: async () => ({}),
    write_stdin: async args => {
      polls++;
      if (args.chars === '') return {session_id: 42, output: request.slice(10)};
      return {exit_code: 1, output: 'TARGET_SKIP'};
    },
  };
  assert.deepEqual(await serveBigdataTools(tools, {session_id: 42, output: request.slice(0, 10)}),
    {exit_code: 1, output: 'TARGET_SKIP'});
  assert.equal(polls, 2);
});

test('tool errors are sanitized before returning them to the callback', async () => {
  const tools = {
    [find]: async () => {throw new Error('PRIVATE_BODY');},
    write_stdin: async args => {
      assert.deepEqual(JSON.parse(args.chars), {id: 1, error: true});
      return {exit_code: 1, output: 'TARGET_SKIP\n'};
    },
  };
  assert.deepEqual(await serveBigdataTools(tools, {session_id: 42, output: line(1, find)}),
    {exit_code: 1, output: 'TARGET_SKIP'});
});

test('unknown tool requests are refused without dispatch', async () => {
  await assert.rejects(serveBigdataTools({}, {session_id: 42, output: line(1, 'invented_tool')}),
    /BIGDATA_HOST_REQUEST_INVALID/);
});

test('a hung provider times out and the following target can succeed', async context => {
  const start = Date.parse('2026-10-16T08:35:00+09:00');
  context.mock.timers.enable({apis: ['Date', 'setTimeout'], now: start});
  const replies = [];
  const calls = [];
  let rejectLate;
  const tools = {
    [find]: args => {
      calls.push(args.query);
      if (args.query === 'hung') return new Promise((_resolve, reject) => {rejectLate = reject;});
      return Promise.resolve({target: 'ready'});
    },
    write_stdin: async args => {
      const reply = JSON.parse(args.chars);
      replies.push(reply);
      if (reply.id === 1) return {session_id: 42, output: line(2, find, {query: 'ready'})};
      return {exit_code: 0, output: 'OTHER_TARGET_PASS\n'};
    },
  };
  const running = serveBigdataTools(tools,
    {session_id: 42, output: line(1, find, {query: 'hung'})},
    {deadline: '2026-10-16T08:45:00+09:00', requestTimeoutMs: 25});
  await Promise.resolve();
  assert.deepEqual(calls, ['hung']);
  context.mock.timers.tick(25);
  assert.deepEqual(await running, {exit_code: 0, output: 'OTHER_TARGET_PASS'});
  assert.deepEqual(calls, ['hung', 'ready']);
  assert.deepEqual(replies, [{id: 1, error: true}, {id: 2, result: {target: 'ready'}}]);
  // A provider rejecting after the host has moved on must remain handled and
  // must not leak its response or change the reply for another request.
  rejectLate(new Error('SYNTHETIC_PRIVATE_LATE_PROVIDER_BODY'));
  await Promise.resolve();
  assert(!JSON.stringify(replies).includes('PRIVATE'));
});

test('exact cutoff refuses every provider dispatch and returns sanitized errors', async context => {
  context.mock.timers.enable({apis: ['Date', 'setTimeout'],
    now: Date.parse('2026-10-16T08:45:00+09:00')});
  const replies = [];
  const tools = {
    [find]: async () => assert.fail('Provider dispatch at cutoff'),
    write_stdin: async args => {
      replies.push(JSON.parse(args.chars));
      if (replies.length === 1) return {session_id: 42, output: line(2, find)};
      return {exit_code: 1, output: 'TARGET_SKIP\nLOCAL_RESULTS_SAVED\n'};
    },
  };
  assert.deepEqual(await serveBigdataTools(tools,
    {session_id: 42, output: line(1, find)},
    {deadline: '2026-10-16T08:45:00+09:00'}),
  {exit_code: 1, output: 'TARGET_SKIP\nLOCAL_RESULTS_SAVED'});
  assert.deepEqual(replies, [{id: 1, error: true}, {id: 2, error: true}]);
});

test('absolute cutoff shortens a pending request timeout', async context => {
  const cutoff = Date.parse('2026-10-16T08:45:00+09:00');
  context.mock.timers.enable({apis: ['Date', 'setTimeout'], now: cutoff - 10});
  let called = false;
  let replied = false;
  const tools = {
    [find]: async () => {called = true; return new Promise(() => {});},
    write_stdin: async args => {
      replied = true;
      assert.deepEqual(JSON.parse(args.chars), {id: 1, error: true});
      return {exit_code: 1, output: 'CUTOFF_FINALIZED\n'};
    },
  };
  const running = serveBigdataTools(tools, {session_id: 42, output: line(1, find)},
    {deadline: cutoff, requestTimeoutMs: 1000});
  await Promise.resolve();
  assert.equal(called, true);
  context.mock.timers.tick(9);
  await Promise.resolve();
  assert.equal(replied, false);
  context.mock.timers.tick(1);
  assert.deepEqual(await running, {exit_code: 1, output: 'CUTOFF_FINALIZED'});
  assert.equal(Date.now(), cutoff);
});

test('a result settling at cutoff is discarded even before timeout callback runs', async context => {
  const cutoff = Date.parse('2026-10-16T08:45:00+09:00');
  context.mock.timers.enable({apis: ['Date', 'setTimeout'], now: cutoff - 10});
  const tools = {
    [find]: async () => {
      // setTime advances Date without running the due timer callback.
      context.mock.timers.setTime(cutoff);
      return {privateBody: 'SYNTHETIC_PRIVATE_PROVIDER_BODY'};
    },
    write_stdin: async args => {
      assert.deepEqual(JSON.parse(args.chars), {id: 1, error: true});
      return {exit_code: 1, output: 'TARGET_SKIP\n'};
    },
  };
  assert.deepEqual(await serveBigdataTools(tools, {session_id: 42, output: line(1, find)},
    {deadline: cutoff}), {exit_code: 1, output: 'TARGET_SKIP'});
});

test('per-request timeout rejects a late result even while absolute cutoff is still ahead', async context => {
  const start = Date.parse('2026-10-16T08:35:00+09:00');
  context.mock.timers.enable({apis: ['Date', 'setTimeout'], now: start});
  const tools = {
    [find]: async () => {
      context.mock.timers.setTime(start + 25);
      return {privateBody: 'SYNTHETIC_PRIVATE_PROVIDER_BODY'};
    },
    write_stdin: async args => {
      assert.deepEqual(JSON.parse(args.chars), {id: 1, error: true});
      return {exit_code: 1, output: 'TARGET_SKIP\n'};
    },
  };
  assert.deepEqual(await serveBigdataTools(tools, {session_id: 42, output: line(1, find)},
    {deadline: '2026-10-16T08:45:00+09:00', requestTimeoutMs: 25}),
  {exit_code: 1, output: 'TARGET_SKIP'});
});

test('two-argument callers also have a bounded default provider wait', async context => {
  context.mock.timers.enable({apis: ['Date', 'setTimeout'], now: 0});
  const tools = {
    [find]: async () => new Promise(() => {}),
    write_stdin: async args => {
      assert.deepEqual(JSON.parse(args.chars), {id: 1, error: true});
      return {exit_code: 1, output: 'TARGET_SKIP\n'};
    },
  };
  const running = serveBigdataTools(tools, {session_id: 42, output: line(1, find)});
  await Promise.resolve();
  context.mock.timers.tick(30000);
  assert.deepEqual(await running, {exit_code: 1, output: 'TARGET_SKIP'});
});

test('successful provider calls before cutoff preserve their opaque result', async context => {
  const start = Date.parse('2026-10-16T08:35:00+09:00');
  context.mock.timers.enable({apis: ['Date', 'setTimeout'], now: start});
  const tools = {
    [find]: async () => ({content: [{text: 'SYNTHETIC_PRIVATE_PROVIDER_BODY'}]}),
    write_stdin: async args => {
      assert.deepEqual(JSON.parse(args.chars),
        {id: 1, result: {content: [{text: 'SYNTHETIC_PRIVATE_PROVIDER_BODY'}]}});
      return {exit_code: 0, output: 'TARGET_PASS\n'};
    },
  };
  assert.deepEqual(await serveBigdataTools(tools, {session_id: 42, output: line(1, find)},
    {deadline: '2026-10-16T08:45:00+09:00', requestTimeoutMs: 20000}),
  {exit_code: 0, output: 'TARGET_PASS'});
});

test('invalid deadline and timeout options fail before any dispatch', async () => {
  const initial = {session_id: 42, output: line(1, find)};
  for (const deadline of ['2026-10-16T08:45:00', 'not-a-dateZ', Infinity, null]) {
    await assert.rejects(serveBigdataTools({}, initial, {deadline}), /BIGDATA_HOST_DEADLINE_INVALID/);
  }
  for (const requestTimeoutMs of [0, -1, 1.5, Infinity, 2147483648]) {
    await assert.rejects(serveBigdataTools({}, initial, {requestTimeoutMs}), /BIGDATA_HOST_TIMEOUT_INVALID/);
  }
});
