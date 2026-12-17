/* Host-side companion for providers.jp.bigdata.live. No process is launched here.
 * Call only for an explicitly authorized live process. Never print tool results.
 * `tools` is the tool-enabled host's API (not a Node Bigdata SDK).
 * Optional third argument: {deadline: timezone-aware ISO string or epoch ms,
 * requestTimeoutMs: positive integer}. Tool waits default to 30 seconds and are
 * shortened to the remaining deadline; timed-out/late bodies are discarded.
 */
async function serveBigdataTools(tools, initial, options = {}) {
  if (options === null || typeof options !== 'object') {
    throw new Error('BIGDATA_HOST_OPTIONS_INVALID');
  }
  const requestTimeoutMs = options.requestTimeoutMs ?? 30000;
  if (!Number.isSafeInteger(requestTimeoutMs) || requestTimeoutMs <= 0
      || requestTimeoutMs > 2147483647) {
    throw new Error('BIGDATA_HOST_TIMEOUT_INVALID');
  }
  let deadline = Infinity;
  if (options.deadline !== undefined) {
    if (typeof options.deadline === 'number') {
      deadline = options.deadline;
    } else if (typeof options.deadline === 'string'
        && /T.*(?:Z|[+-]\d{2}:\d{2})$/i.test(options.deadline)) {
      deadline = Date.parse(options.deadline);
    } else {
      throw new Error('BIGDATA_HOST_DEADLINE_INVALID');
    }
    if (!Number.isFinite(deadline)) throw new Error('BIGDATA_HOST_DEADLINE_INVALID');
  }
  const dispatch = {
    mcp__codex_apps__bigdata_com_find_securities:
      args => tools.mcp__codex_apps__bigdata_com_find_securities(args),
    mcp__codex_apps__bigdata_com_bigdata_company_tearsheet:
      args => tools.mcp__codex_apps__bigdata_com_bigdata_company_tearsheet(args),
  };
  const sessionId = initial.session_id;
  let state = initial;
  let buffer = '';
  const output = [];
  while (true) {
    buffer += state.output || '';
    let request = null;
    let newline;
    while ((newline = buffer.indexOf('\n')) >= 0) {
      const line = buffer.slice(0, newline).replace(/\r$/, '');
      buffer = buffer.slice(newline + 1);
      if (line.startsWith('BIGDATA_TOOL_REQUEST ')) {
        if (request !== null) throw new Error('BIGDATA_MULTIPLE_PENDING_REQUESTS');
        request = JSON.parse(line.slice('BIGDATA_TOOL_REQUEST '.length));
      } else if (line.trim()) {
        output.push(line);
      }
    }
    if (request !== null) {
      if (state.exit_code !== undefined || sessionId === undefined
          || !Number.isInteger(request.id)
          || !Object.hasOwn(dispatch, request.name)) {
        throw new Error('BIGDATA_HOST_REQUEST_INVALID');
      }
      let reply;
      let timer;
      try {
        const requestDeadline = Math.min(deadline, Date.now() + requestTimeoutMs);
        const remainingMs = requestDeadline - Date.now();
        if (remainingMs <= 0) throw new Error('BIGDATA_HOST_DEADLINE');
        const result = await Promise.race([
          Promise.resolve().then(() => {
            if (Date.now() >= requestDeadline) throw new Error('BIGDATA_HOST_DEADLINE');
            return dispatch[request.name](request.arguments);
          }),
          new Promise((_resolve, reject) => {
            timer = setTimeout(() => reject(new Error('BIGDATA_HOST_TIMEOUT')),
              remainingMs);
          }),
        ]);
        // The remote tool may settle after its allowed window. Never forward
        // that body, even if its completion won the Promise scheduling race.
        if (Date.now() >= requestDeadline) throw new Error('BIGDATA_HOST_DEADLINE');
        reply = {id: request.id, result};
      } catch {
        reply = {id: request.id, error: true};
      } finally {
        if (timer !== undefined) clearTimeout(timer);
      }
      state = await tools.write_stdin({session_id: sessionId,
        chars: JSON.stringify(reply) + '\n', yield_time_ms: 1000, max_output_tokens: 2000});
    } else if (state.exit_code !== undefined) {
      if (buffer.trim()) output.push(buffer);
      return {exit_code: state.exit_code, output: output.join('\n')};
    } else {
      if (sessionId === undefined) throw new Error('BIGDATA_HOST_SESSION_REQUIRED');
      state = await tools.write_stdin({session_id: sessionId, chars: '',
        yield_time_ms: 1000, max_output_tokens: 2000});
    }
  }
}

if (typeof module !== 'undefined') module.exports = {serveBigdataTools};
