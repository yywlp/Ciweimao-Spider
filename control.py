"""Private GUI stdin protocol: blank line confirms login; STOP requests cleanup."""

import asyncio
import os
import sys
import threading


_stopped = threading.Event()
_login = threading.Event()


class TaskStopped(Exception):
    pass


def check_stop():
    if _stopped.is_set():
        raise TaskStopped()


def start_control():
    if os.environ.get('CIWEIMAO_GUI_CONTROL') != '1':
        return
    try:
        loop, task = asyncio.get_running_loop(), asyncio.current_task()
    except RuntimeError:
        loop, task = None, None

    def listen():
        for line in sys.stdin:
            if line.strip() == 'STOP':
                _stopped.set()
                if loop is not None:
                    try:
                        loop.call_soon_threadsafe(task.cancel)
                    except RuntimeError:
                        pass  # The task may have already finished.
                return
            if not line.strip():
                _login.set()

    threading.Thread(target=listen, daemon=True).start()


async def confirm_login(prompt):
    if os.environ.get('CIWEIMAO_GUI_CONTROL') != '1':
        await asyncio.to_thread(input, prompt)
        return
    print(prompt, flush=True)
    while not _login.is_set():
        check_stop()
        await asyncio.sleep(0.1)
