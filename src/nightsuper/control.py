"""Stop control for one run, bound to loopback inside its agent container."""
import asyncio
import json
from contextlib import suppress
from time import perf_counter

import httpx

CONTROL_PORT = 8091


async def serve_run(runner, port=CONTROL_PORT, *, ready=None):
    stopped = asyncio.Event()
    requested = False
    run_task = None

    async def handle(reader, writer):
        nonlocal requested
        accepted = False
        try:
            request_line = await reader.readline()
            first = request_line.split()[:2]
            while await reader.readline() not in {b"", b"\r\n", b"\n"}:
                pass
            if first == [b"POST", b"/skip"] and not requested and not run_task.done():
                jumped = getattr(runner, "skip", lambda: False)()
                status, result = "200 OK", {"jumped": jumped}
            elif first != [b"POST", b"/stop"]:
                status, result = "404 Not Found", {"error": "Use POST /stop"}
            elif requested or run_task.done():
                status, result = "409 Conflict", {"error": "Run is already stopping or finished"}
            else:
                requested = accepted = True
                started = perf_counter()
                active = runner.audit.active_order
                owned = sorted(task.get_name() for task in asyncio.all_tasks()
                               if task.get_name().startswith("nightsuper:"))
                runner.checkpoint("stopping")
                run_task.cancel()
                with suppress(asyncio.CancelledError):
                    await run_task
                cancelled_ms = (perf_counter() - started) * 1000
                result = runner.stop(active, owned, cancelled_ms)
                status = "200 OK"
            body = json.dumps(result).encode()
            writer.write(f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
                         f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
            await writer.drain()
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            finally:
                if accepted:
                    stopped.set()

    server = await asyncio.start_server(handle, host="127.0.0.1", port=port)
    async with server:
        run_task = asyncio.create_task(runner.run(), name="nightsuper:run")
        if ready is not None:
            ready.set_result(server.sockets[0].getsockname()[1])
        try:
            await run_task
        except asyncio.CancelledError:
            if not requested:
                raise
            await stopped.wait()
            return "stopped"
    return run_task.result() or "complete"


def request_stop(port=CONTROL_PORT):
    response = httpx.post(f"http://127.0.0.1:{port}/stop", trust_env=False, timeout=2)
    response.raise_for_status()
    return response.json()
