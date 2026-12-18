import asyncio
import concurrent.futures
import logging
import os
import sys
import threading
import time

logger = logging.getLogger("flud.async_runtime")


def _diag_enabled():
    return os.environ.get("FLUD_ASYNC_DIAG") == "1"


async def maybe_await(result, loop=None):
    if isinstance(result, concurrent.futures.Future):
        if loop is None:
            loop = asyncio.get_running_loop()
        return await asyncio.wrap_future(result, loop=loop)
    if asyncio.isfuture(result) or asyncio.iscoroutine(result):
        return await result
    return result


class AsyncRuntime:
    def __init__(self, name="flud-async-runtime"):
        self._name = name
        self._thread = None
        self._thread_id = None
        self._loop = None
        self._ready = threading.Event()

    def start(self):
        if self._thread is not None:
            return

        def _run():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            self._thread_id = threading.get_ident()
            self._ready.set()
            loop.run_forever()
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True)
                )
            loop.close()

        self._thread = threading.Thread(target=_run, name=self._name, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=5.0)

    @property
    def loop(self):
        self.start()
        return self._loop

    def submit(self, coro):
        self.start()
        if self.in_runtime_thread():
            if _diag_enabled():
                logger.warning("submit called from runtime thread; scheduling task inline")
            future = concurrent.futures.Future()
            task = asyncio.create_task(coro)

            def _copy_result(done_task):
                if future.done():
                    return
                if done_task.cancelled():
                    future.cancel()
                    return
                exc = done_task.exception()
                if exc is not None:
                    future.set_exception(exc)
                else:
                    future.set_result(done_task.result())

            def _propagate_cancel(fut):
                if fut.cancelled() and not task.done():
                    task.cancel()

            task.add_done_callback(_copy_result)
            future.add_done_callback(_propagate_cancel)
            return future
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def stop(self):
        if self._loop is None:
            return
        self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        self._thread = None
        self._thread_id = None
        self._loop = None
        self._ready.clear()

    def in_runtime_thread(self):
        return self._thread_id is not None and threading.get_ident() == self._thread_id
