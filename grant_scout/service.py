"""UI-independent application commands, used directly by native Qt widgets."""
import asyncio
import copy
import re
from datetime import datetime, timedelta, timezone

import httpx
from pydantic import BaseModel, ValidationError

from .agent import markdown_report, run_agent
from .collector import collect_pages
from .evidence import profile_id
from .jobs import BusyError, Jobs, pull_model
from .llm import ModelError, client, complete_json, ollama_models, require_key, transport_error
from .models import PROVIDERS, SettingsSave, Source
from .storage import Secrets, utcnow


class ConnectionReply(BaseModel):
    message: str


class ApplicationService:
    OLLAMA_CHECK_INTERVAL = 5

    def __init__(self, store):
        self.store = store
        self.secrets = Secrets()
        self.jobs = Jobs()
        self.local_models = []
        self.ollama_status = "unknown"
        self.ollama_error = ""
        self.ollama_check_after = 0.0
        self.ollama_check_lock = asyncio.Lock()
        self.api_models = []
        self.scheduler = None
        self.completed_pulls = set()

    async def start(self):
        for run in self.store.runs():
            if run["status"] == "running":
                run.update(status="interrupted", finished_at=utcnow())
                self.store.save_run(run)
        self.scheduler = asyncio.create_task(self.schedule_loop())

    async def close(self):
        if self.scheduler:
            self.scheduler.cancel()
            await asyncio.gather(self.scheduler, return_exceptions=True)
        await self.jobs.close()

    def snapshot(self):
        settings = self.store.settings()
        key, origin = self.secrets.resolve(settings.llm) if settings.llm.mode == "api" else ("", "none")
        return {"settings": settings.model_dump(), "has_api_key": bool(key), "key_source": origin,
                "providers": PROVIDERS, "next_run": self.store.get("next_run"),
                "sources": self.store.sources(), "grants": [{**g, "profile_changed": g.get("profile_id") != profile_id(settings.search)} for g in self.store.grants()],
                "runs": [{k: v for k, v in r.items() if k != "grants"} for r in self.store.runs()],
                "jobs": copy.deepcopy(list(self.jobs.items.values())[-12:]),
                "local_models": copy.deepcopy(self.local_models), "api_models": self.api_models[:],
                "ollama_status": self.ollama_status, "ollama_error": self.ollama_error,
                "schedule_error": self.store.get("schedule_error"),
                "latest_collection": self.store.latest_collection()}

    def save(self, payload):
        try:
            request = SettingsSave.model_validate(payload)
        except ValidationError as exc:
            raise ValueError("Перевірте поля налаштувань і довжину ключа API.") from exc
        previous = self.store.settings()
        value = request.settings
        if value.llm.mode == "api" and value.llm.base_url.startswith("http:"):
            from urllib.parse import urlsplit
            if urlsplit(value.llm.base_url).hostname not in {"localhost", "127.0.0.1", "::1"}:
                raise ValueError("Для зовнішнього API використовуйте HTTPS.")
        if value.schedule.enabled:
            if not value.llm.model:
                raise ValueError("Для розкладу спочатку виберіть модель.")
            proposed_key = request.api_key if request.secret_action in {"session", "keyring"} else self.secrets.resolve(value.llm)[0]
            require_key(value.llm, proposed_key or "")
        self.secrets.update(value.llm, request.secret_action, request.api_key)
        self.store.save_settings(value)
        if value.schedule != previous.schedule:
            next_run = datetime.now(timezone.utc) + timedelta(hours=value.schedule.interval_hours)
            self.store.put("next_run", next_run.isoformat() if value.schedule.enabled else None)
            self.store.put("schedule_error", None)

    def start_run(self, *, saved=False):
        settings = self.store.settings()
        if not settings.llm.model:
            raise ValueError("Спочатку виберіть модель в налаштуваннях.")
        if not saved and not any(s["enabled"] for s in self.store.sources()):
            raise ValueError("Увімкніть хоча б одне джерело.")
        collection = self.store.latest_collection() if saved else None
        if saved and not collection:
            raise ValueError("Спочатку зберіть сторінки. LLM зможе обробити їх без повторного завантаження.")
        key = self.secrets.resolve(settings.llm)[0] if settings.llm.mode == "api" else ""
        require_key(settings.llm, key)
        return self.jobs.create("run", "Аналіз зібраного" if saved else "Збір і аналіз", lambda job: run_agent(self.store, settings, key, job, collection_id=collection["id"] if collection else None))

    async def refresh_models(self):
        async with self.ollama_check_lock:
            try:
                self.local_models = await ollama_models(self.store.settings().llm.ollama_url)
                self.ollama_status, self.ollama_error = "connected", ""
            except ModelError as exc:
                self.ollama_status, self.ollama_error = "offline", str(exc)
                self.local_models = []
                raise
            finally:
                self.ollama_check_after = asyncio.get_running_loop().time() + self.OLLAMA_CHECK_INTERVAL

    async def list_api_models(self):
        llm = self.store.settings().llm
        key = self.secrets.resolve(llm)[0]
        require_key(llm, key)
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        if llm.provider == "anthropic":
            headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
        try:
            async with client(timeout=15) as http:
                response = await http.get(llm.base_url + "/models", headers=headers)
                response.raise_for_status()
                data = response.json()
            self.api_models = sorted({m["id"] for m in data.get("data", []) if isinstance(m.get("id"), str)})
        except httpx.HTTPError as exc:
            raise ModelError(transport_error(exc) + " ID моделі можна ввести вручну.") from exc
        except (KeyError, TypeError, ValueError) as exc:
            raise ModelError("Сервіс не повернув список моделей. Введіть ID вручну.") from exc

    async def dispatch(self, action, payload=None):
        payload = payload or {}
        if action == "save_settings":
            self.save(payload)
        elif action == "models":
            await self.refresh_models()
        elif action == "api_models":
            await self.list_api_models()
        elif action == "clear_key":
            settings = self.store.settings()
            if settings.schedule.enabled:
                raise ValueError("Спочатку вимкніть розклад, щоб він не запускався без ключа.")
            self.secrets.update(settings.llm, "clear", None)
        elif action == "run":
            return self.start_run()
        elif action == "collect":
            settings = self.store.settings()
            if not any(s["enabled"] for s in self.store.sources()):
                raise ValueError("Увімкніть хоча б одне джерело.")
            return self.jobs.create("collect", "Збір сторінок кодом", lambda job: collect_pages(self.store, settings, job))
        elif action == "analyze_saved":
            return self.start_run(saved=True)
        elif action == "documents":
            collection = self.store.latest_collection()
            return [self.store.document(did) for did in collection["document_ids"]] if collection else []
        elif action == "pull":
            model = payload["model"].strip()
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,179}", model):
                raise ValueError("Вкажіть тег моделі з бібліотеки Ollama.")
            base = self.store.settings().llm.ollama_url
            return self.jobs.create("pull", model, lambda job: pull_model(base, model, job))
        elif action == "test":
            llm = self.store.settings().llm
            key = self.secrets.resolve(llm)[0] if llm.mode == "api" else ""
            if not llm.model:
                raise ModelError("Спочатку виберіть модель.")
            require_key(llm, key)
            async def test(job):
                job["message"] = "Очікую відповідь моделі…"
                reply, usage = await complete_json(llm, key, "Тест підключення. Відповідай українською.",
                                                  'Поверни JSON з полем message: "Підключення працює".', ConnectionReply)
                job["message"] = "Модель відповіла; JSON перевірено."
                return {"reply": reply.message, "usage": usage}
            return self.jobs.create("test", llm.model, test)
        elif action == "cancel":
            await self.jobs.cancel(payload["id"])
        elif action == "save_source":
            return self.store.save_source(Source.model_validate(payload))
        elif action == "delete_source":
            self.store.delete_source(payload["id"])
        elif action == "report":
            run = self.store.run(payload["id"])
            if not run:
                raise ValueError("Звіт не знайдено.")
            return markdown_report(run)
        elif action == "snapshot":
            completed = {
                job["id"] for job in self.jobs.items.values()
                if job["kind"] == "pull" and job["state"] == "completed"
            }
            refresh_due = (
                self.ollama_status != "unknown"
                and asyncio.get_running_loop().time() >= self.ollama_check_after
            )
            if (completed - self.completed_pulls or refresh_due) and not self.ollama_check_lock.locked():
                self.completed_pulls.update(completed)
                try:
                    await self.refresh_models()
                except ModelError:
                    pass
        else:
            raise ValueError("Невідома дія застосунку.")

    async def schedule_loop(self):
        while True:
            settings = self.store.settings()
            if settings.schedule.enabled:
                now = datetime.now(timezone.utc)
                next_run = self.store.get("next_run")
                if not next_run:
                    self.store.put("next_run", (now + timedelta(hours=settings.schedule.interval_hours)).isoformat())
                elif datetime.fromisoformat(next_run) <= now:
                    try:
                        self.start_run()
                        self.store.put("schedule_error", None)
                        self.store.put("next_run", (now + timedelta(hours=settings.schedule.interval_hours)).isoformat())
                    except BusyError:
                        pass
                    except ValueError as exc:
                        self.store.put("schedule_error", str(exc))
                        self.store.put("next_run", (now + timedelta(hours=settings.schedule.interval_hours)).isoformat())
            await asyncio.sleep(20)
