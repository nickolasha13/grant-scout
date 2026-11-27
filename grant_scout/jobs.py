import asyncio
import json
from uuid import uuid4

import httpx

from .llm import ModelError, client, transport_error
from .storage import utcnow


class BusyError(ValueError):
    pass


class Jobs:
    def __init__(self):
        self.items = {}
        self.tasks = {}

    def create(self, kind, name, operation):
        resource = "download" if kind == "pull" else "inference"
        if any(j["state"] == "running" and j["resource"] == resource for j in self.items.values()):
            raise BusyError("Зачекайте завершення поточного завдання або скасуйте його.")
        job = {"id": uuid4().hex, "kind": kind, "resource": resource, "name": name,
               "state": "running", "progress": 0, "message": "Починаю…", "created_at": utcnow(), "result": None}
        self.items[job["id"]] = job

        async def execute():
            try:
                result = await operation(job)
                job.update(state="completed", progress=100, result=result)
            except asyncio.CancelledError:
                job.update(state="cancelled", message="Скасовано")
            except (ValueError, ModelError) as exc:
                job.update(state="failed", message=str(exc))
            except Exception:
                # Do not put raw provider responses or credentials into logs / job output.
                job.update(state="failed", message="Неочікувана помилка. Спробуйте ще раз або перевірте підключення.")
            finally:
                job["finished_at"] = utcnow()
                self.tasks.pop(job["id"], None)

        self.tasks[job["id"]] = asyncio.create_task(execute())
        # Retain only a bounded number of finished transient jobs.
        old = [jid for jid, j in self.items.items() if j["state"] != "running"]
        for jid in old[:-40]:
            self.items.pop(jid, None)
        return job

    async def cancel(self, jid):
        task = self.tasks.get(jid)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def close(self):
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def pull_model(base_url: str, model: str, job: dict):
    success = False
    try:
        async with client(timeout=httpx.Timeout(180, connect=8)) as http:
            async with http.stream("POST", base_url + "/api/pull", json={"model": model, "stream": True}) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line.strip():
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError as exc:
                        raise ModelError("Ollama повернула некоректний потік завантаження.") from exc
                    if event.get("error"):
                        raise ModelError("Ollama не змогла завантажити модель. Перевірте тег у бібліотеці та місце на диску.")
                    total, completed = event.get("total", 0), event.get("completed", 0)
                    job.update(message=str(event.get("status", "Завантаження"))[:160], total_bytes=total, completed_bytes=completed,
                               progress=min(99, round(completed / total * 100)) if total else 0,
                               progress_scope="current_layer")
                    if event.get("status") == "success":
                        success = True
        if not success:
            raise ModelError("З'єднання закрилося до підтвердження завантаження. Оновіть список і повторіть спробу.")
    except httpx.HTTPError as exc:
        raise ModelError(transport_error(exc)) from exc
    job.update(message=f"{model} завантажено", progress_scope="complete")
    return {"model": model}
