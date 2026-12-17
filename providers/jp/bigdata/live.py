"""Concrete Fresh callback for a tool-enabled host, using memory-only JSONL IPC.

Exported as providers.jp.bigdata.live:fetch_company_overview for the existing
daily entry. The host forwards named requests to its actual Bigdata tools and
returns their MCP results on stdin. Importing this module does nothing.
"""
from contextlib import contextmanager
import json
import sys

from providers.jp.bigdata.adapter import CompanyOverviewAdapter, TOOL_NAMES

REQUEST_PREFIX = 'BIGDATA_TOOL_REQUEST '


@contextmanager
def _no_terminal_echo(stream):
    # exec_command's interactive transport uses a PTY. Raw mode prevents both
    # response echo into the output log and canonical-input line truncation.
    if stream.isatty():
        import termios
        import tty
        fd = stream.fileno()
        previous = termios.tcgetattr(fd)
        tty.setraw(fd, termios.TCSANOW)
        try:
            yield
        finally:
            termios.tcsetattr(fd, termios.TCSANOW, previous)
    else:
        yield


class StdioToolCaller:
    """One outstanding request; no response is printed, saved or cached."""

    def __init__(self, reader=None, writer=None):
        self.reader = sys.stdin if reader is None else reader
        self.writer = sys.stdout if writer is None else writer
        self.sequence = 0

    def __call__(self, name, arguments):
        if name not in TOOL_NAMES:
            raise ValueError('BIGDATA_TOOL_NOT_ALLOWED')
        self.sequence += 1
        request_id = self.sequence
        with _no_terminal_echo(self.reader):
            self.writer.write(REQUEST_PREFIX + json.dumps(
                {'id': request_id, 'name': name, 'arguments': arguments}) + '\n')
            self.writer.flush()
            try:
                reply = json.loads(self.reader.readline())
            except (TypeError, ValueError):
                raise ValueError('BIGDATA_TOOL_REPLY_REQUIRED') from None
        if (not isinstance(reply, dict) or type(reply.get('id')) is not int
                or reply['id'] != request_id or reply.get('error')
                or not isinstance(reply.get('result'), dict)):
            raise ValueError('BIGDATA_TOOL_REPLY_INVALID')
        return reply['result']


# No tool call occurs until the existing Input Resolver invokes the callback.
fetch_company_overview = CompanyOverviewAdapter(StdioToolCaller())
