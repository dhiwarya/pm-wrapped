"""Read CLI output as it arrives, with a deadline even when stdout is silent."""

import json
import os
import selectors
import signal
import subprocess
import time
from contextlib import suppress


def run(args, *, cwd, env, timeout, on_line, input=None):
    stdin = memoryview(input.encode()) if input else None
    stderr = bytearray()
    pending = bytearray()
    with subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True) as child:
        deadline = time.monotonic() + timeout
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdout, selectors.EVENT_READ)
                selector.register(child.stderr, selectors.EVENT_READ)
                if child.stdin:
                    os.set_blocking(child.stdin.fileno(), False)
                    selector.register(child.stdin, selectors.EVENT_WRITE)
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    ready = selector.select(remaining) if remaining > 0 else ()
                    if not ready:
                        raise subprocess.TimeoutExpired(args, timeout)
                    for key, _ in ready:
                        pipe = key.fileobj
                        if pipe is child.stdin:
                            try:
                                stdin = stdin[os.write(key.fd, stdin[:65536]):]
                            except BlockingIOError:
                                continue
                            except BrokenPipeError:
                                stdin = None
                            if not stdin:
                                selector.unregister(pipe)
                                pipe.close()
                            continue
                        chunk = os.read(key.fd, 65536)
                        if not chunk:
                            selector.unregister(pipe)
                            if pipe is child.stdout and pending:
                                on_line(pending.decode(errors="replace"))
                        elif pipe is child.stderr:
                            stderr.extend(chunk)
                        else:
                            lines = chunk.split(b"\n")
                            pending.extend(lines[0])
                            if len(lines) > 1:
                                on_line(pending.decode(errors="replace"))
                                for line in lines[1:-1]:
                                    on_line(line.decode(errors="replace"))
                                pending = bytearray(lines[-1])
            child.wait(timeout=max(0, deadline - time.monotonic()))
        except BaseException as exc:
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            child.wait()
            if isinstance(exc, subprocess.TimeoutExpired):
                os.set_blocking(child.stderr.fileno(), False)
                with suppress(BlockingIOError):
                    stderr.extend(os.read(child.stderr.fileno(), 65536))
                exc.stderr = stderr.decode(errors="replace")
            raise
        return subprocess.CompletedProcess(args, child.returncode, stderr=stderr.decode(errors="replace"))


def object_line(line):
    try:
        value = json.loads(line)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def objects(value):
    return (item for item in value if isinstance(item, dict)) if isinstance(value, list) else ()


def command_text(command, *, exit_code=None, output="", status=""):
    if type(exit_code) is int:
        command += f"\nExit code {exit_code}"
    elif status:
        command += f"\n{status}"
    if isinstance(output, str) and output:
        command += "\n" + ("…" if len(output) > 2000 else "") + output[-2000:]
    return command
