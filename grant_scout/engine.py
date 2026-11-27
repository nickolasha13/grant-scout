import asyncio
import logging

from PySide6.QtCore import QThread, Signal

from .service import ApplicationService


class Engine(QThread):
    """One persistent asyncio loop off the GUI thread; signals carry copies to Qt."""
    ready = Signal()
    state_changed = Signal(dict)
    completed = Signal(str, object)
    failed = Signal(str, str)

    def __init__(self, store):
        super().__init__()
        self.service = ApplicationService(store)
        self.loop = None
        self.poll_pending = False

    def run(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self.service.start())
            self.ready.emit()
            self.loop.run_forever()
        finally:
            pending = asyncio.all_tasks(self.loop)
            for task in pending:
                task.cancel()
            self.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            self.loop.run_until_complete(self.loop.shutdown_asyncgens())
            self.loop.close()

    def submit(self, action, payload=None):
        if not self.loop or not self.loop.is_running():
            return
        if action == "snapshot":
            if self.poll_pending:
                return
            self.poll_pending = True

        async def execute():
            try:
                result = await self.service.dispatch(action, payload)
                self.state_changed.emit(self.service.snapshot())
                if action != "snapshot":
                    self.completed.emit(action, result)
            except asyncio.CancelledError:
                raise
            except ValueError as exc:
                self.state_changed.emit(self.service.snapshot())
                self.failed.emit(action, str(exc))
            except Exception:
                logging.exception("Application command failed: %s", action)
                self.failed.emit(action, "Неочікувана помилка. Перевірте налаштування та повторіть дію.")
            finally:
                if action == "snapshot":
                    self.poll_pending = False
        asyncio.run_coroutine_threadsafe(execute(), self.loop)

    def stop(self):
        if self.loop and self.loop.is_running():
            future = asyncio.run_coroutine_threadsafe(self.service.close(), self.loop)
            try:
                future.result(timeout=8)
            except Exception:
                logging.warning("Background shutdown took longer than expected")
            self.loop.call_soon_threadsafe(self.loop.stop)
        self.wait(10000)
