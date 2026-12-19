"""Socket-free review harness for asyncio+SQLite in this Windows sandbox.

This changes event-loop wakeup only: a bounded polling selector replaces the
loopback self-pipe that cannot be created here. No sockets/network are allowed.
It is not a substitute for the normal-platform CI integration run.
"""
import asyncio
import selectors
import time


class PollingSelector(selectors.BaseSelector):
    def register(self, *args, **kwargs):
        raise RuntimeError("Network/file-descriptor I/O forbidden in review harness")

    def unregister(self, *args, **kwargs):
        raise RuntimeError("No descriptors are registered")

    def select(self, timeout=None):
        delay = 0.003 if timeout is None else min(0.003, max(0.0, timeout))
        if delay:
            time.sleep(delay)
        return []

    def get_map(self):
        return {}


class PollingLoop(asyncio.SelectorEventLoop):
    def __init__(self):
        super().__init__(selector=PollingSelector())

    def _make_self_pipe(self):
        self._ssock = self._csock = None

    def _close_self_pipe(self):
        pass

    def _write_to_self(self):
        pass


class PollingPolicy(asyncio.DefaultEventLoopPolicy):
    def new_event_loop(self):
        return PollingLoop()
