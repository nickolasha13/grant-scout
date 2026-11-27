import asyncio
import json
from datetime import datetime, timezone

import httpx
import pytest
from pydantic import BaseModel, ValidationError

from grant_scout import agent, jobs, llm
from grant_scout.jobs import BusyError, Jobs, pull_model
from grant_scout.models import DIRECTORY_SOURCES, SEED_SOURCES, ExtractionBatch, GrantExtraction, LLMSettings, Settings, Source, deadline_state
from grant_scout.service import ApplicationService
from grant_scout.storage import Store

DEFAULT_SOURCE_COUNT = len(SEED_SOURCES) + len(DIRECTORY_SOURCES)


@pytest.fixture(autouse=True)
def isolate_secrets(monkeypatch):
    import keyring
    monkeypatch.setattr(keyring, "get_password", lambda *_: None)
    for name in ("ZAI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "DEEPSEEK_API_KEY", "LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)


def test_empty_workspace_and_settings_persist(tmp_path):
    store = Store(tmp_path)
    service = ApplicationService(store)
    state = service.snapshot()
    assert len(state["sources"]) == DEFAULT_SOURCE_COUNT and state["grants"] == []
    settings = Settings()
    settings.llm.model = "qwen2.5:3b"
    service.save({"settings": settings.model_dump()})
    store.delete_source("ngi")
    reopened = Store(tmp_path)
    assert reopened.settings().llm.model == "qwen2.5:3b"
    assert len(reopened.sources()) == DEFAULT_SOURCE_COUNT - 1


def test_secret_scoped_and_not_written_to_database(tmp_path):
    service = ApplicationService(Store(tmp_path))
    settings = Settings()
    settings.llm.mode = "api"
    settings.llm.model = "unit-test-model"
    secret = "unit-test-secret-not-real"
    service.save({"settings": settings.model_dump(), "api_key": secret, "secret_action": "session"})
    state = service.snapshot()
    assert state["has_api_key"]
    assert secret not in json.dumps(state)
    assert secret.encode() not in service.store.path.read_bytes()
    settings.llm.base_url = "https://another.example/v1"
    service.save({"settings": settings.model_dump()})
    assert not service.snapshot()["has_api_key"]


def test_schedule_requires_model_and_does_not_run_on_enable(tmp_path):
    service = ApplicationService(Store(tmp_path))
    settings = Settings()
    settings.schedule.enabled = True
    with pytest.raises(ValueError):
        service.save({"settings": settings.model_dump()})
    settings.llm.model = "local-test"
    service.save({"settings": settings.model_dump()})
    assert datetime.fromisoformat(service.snapshot()["next_run"]) > datetime.now(timezone.utc)
    assert service.snapshot()["jobs"] == []


def test_keyring_failure_has_no_plaintext_fallback(tmp_path, monkeypatch):
    import keyring
    def fail(*_):
        raise RuntimeError("No keyring")
    monkeypatch.setattr(keyring, "set_password", fail)
    service = ApplicationService(Store(tmp_path))
    with pytest.raises(ValueError):
        service.save({"settings": Settings().model_dump(), "api_key": "secret-test", "secret_action": "keyring"})
    assert b"secret-test" not in service.store.path.read_bytes()


async def test_source_commands_and_invalid_tags(tmp_path):
    service = ApplicationService(Store(tmp_path))
    source = await service.dispatch("save_source", {"name":"Example","url":"https://example.org/grants"})
    assert len(service.snapshot()["sources"]) == DEFAULT_SOURCE_COUNT + 1
    await service.dispatch("delete_source", {"id": source["id"]})
    assert len(service.snapshot()["sources"]) == DEFAULT_SOURCE_COUNT
    with pytest.raises(ValueError):
        await service.dispatch("pull", {"model":"qwen; rm -rf something"})
    with pytest.raises(ValidationError):
        Source(name="Invalid", url="file:///etc/passwd")


@pytest.mark.parametrize("deadline,status,expected", [("2026-10-28","open","closed"),("2026-10-29","open","unknown"),("2026-11-03","open","open")])
def test_clock_overrides_model_status(deadline, status, expected):
    now = datetime(2026,10,29,12,tzinfo=timezone.utc)
    result = deadline_state({"deadline_date":deadline,"status":status},now)
    assert result["status"] == expected


def test_precise_deadline_and_timezone():
    now = datetime(2026,11,3,11,1,tzinfo=timezone.utc)
    result = deadline_state({"deadline_date":"2026-11-03","deadline_time":"12:00:00","deadline_timezone":"Europe/Brussels","status":"open"},now)
    assert result["status"] == "closed"


def test_invalid_timezone_is_not_silently_accepted():
    with pytest.raises(ValidationError):
        GrantExtraction(title="Test grant",deadline_timezone="MadeUp/Zone")


def test_hallucinated_date_and_link_are_not_trusted():
    item = GrantExtraction(title="Example Fund",status="open",deadline_date="2026-11-03",
                           source_url="https://invented.example/fake",evidence_excerpt="This is an invented quote")
    grant = agent.verify_extraction(item,"The example fund opens soon.","https://example.org/calls",[],"run1")
    assert grant["source_url"] == "https://example.org/calls"
    assert grant["deadline_date"] is None and grant["status"] == "unknown"
    assert grant["evidence_origin"] == "code"
    assert grant["evidence_excerpt"] in "The example fund opens soon."
    assert "example fund" in grant["evidence_excerpt"]
    assert grant["issues"] and grant["ukraine_eligibility"] == "unknown"


@pytest.mark.parametrize("quote", ["Deadline: November 3rd 2026 at 12:00 CET.","Дедлайн — 3 листопада 2026 року.","Подання до 03.11.2026."])
def test_date_supported_in_english_and_ukrainian(quote):
    assert agent.evidence_has_date(quote,"2026-11-03")
    assert not agent.evidence_has_date(quote,"2026-12-03")


class Reply(BaseModel):
    message: str


@pytest.mark.parametrize("provider", ["ollama","zai","deepseek","gemini","compatible","anthropic","openai"])
async def test_provider_payload_and_structured_response(provider, monkeypatch):
    calls = []
    def handler(request):
        payload = json.loads(request.content)
        calls.append((str(request.url),payload,dict(request.headers)))
        content = '{"message":"Працює"}'
        if provider == "ollama":
            return httpx.Response(200,json={"message":{"content":content},"eval_count":4,"prompt_eval_count":10})
        if provider == "anthropic":
            return httpx.Response(200,json={"content":[{"type":"text","text":content}],"usage":{"input_tokens":10,"output_tokens":4}})
        if provider == "openai":
            return httpx.Response(200,json={"status":"completed","output":[{"content":[{"type":"output_text","text":content}]}],"usage":{"input_tokens":10,"output_tokens":4}})
        return httpx.Response(200,json={"choices":[{"message":{"content":content},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":4}})
    monkeypatch.setattr(llm,"client",lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler),**kwargs))
    settings = LLMSettings(model="unit-test",mode="ollama" if provider == "ollama" else "api",provider="zai" if provider == "ollama" else provider)
    result, usage = await llm.complete_json(settings,"test-key","Test","Return JSON",Reply)
    assert result.message == "Працює" and usage["output_tokens"] == 4
    url,payload,headers = calls[-1]
    assert "test-key" not in json.dumps(payload)
    if provider == "ollama":
        assert url.endswith('/api/chat') and isinstance(payload['format'],dict)
        assert 'authorization' not in headers
    elif provider == "openai":
        assert url.endswith('/responses') and not payload['store']
        assert payload['text']['format']['strict']
    elif provider == "anthropic":
        assert headers['x-api-key'] == 'test-key' and url.endswith('/messages')
    else:
        assert url.endswith('/chat/completions') and payload['response_format']['type'] == 'json_object'


async def test_auth_error_does_not_leak_provider_body(monkeypatch):
    monkeypatch.setattr(llm,"client",lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(lambda _:httpx.Response(401,json={"error":"sensitive-provider-body"})),**kwargs))
    with pytest.raises(llm.ModelError,match="401") as exc:
        await llm.complete_json(LLMSettings(mode="api",model="x"),"secret-value","test","test",Reply)
    assert 'sensitive' not in str(exc.value) and 'secret-value' not in str(exc.value)


@pytest.mark.parametrize("events,success", [([{"status":"pulling abc","total":100,"completed":50},{"status":"success"}],True),([{"status":"pulling abc","total":100,"completed":50}],False),([{"error":"model missing"}],False)])
async def test_pull_stream_requires_success_and_surfaces_errors(events,success,monkeypatch):
    content = '\n'.join(json.dumps(e) for e in events)
    monkeypatch.setattr(jobs,"client",lambda **kwargs:httpx.AsyncClient(transport=httpx.MockTransport(lambda _:httpx.Response(200,text=content)),**kwargs))
    job = {}
    if success:
        assert (await pull_model("http://localhost:11434","test:small",job))["model"] == "test:small"
        assert job['progress_scope'] == 'complete'
    else:
        with pytest.raises(llm.ModelError):
            await pull_model("http://localhost:11434","test:small",job)


async def test_jobs_cancel_and_block_duplicate_inference():
    manager = Jobs()
    async def blocking(job):
        await asyncio.Event().wait()
    first = manager.create("test","test-model",blocking)
    await asyncio.sleep(0)
    with pytest.raises(BusyError):
        manager.create("run","search",blocking)
    await manager.cancel(first['id'])
    assert first['state'] == 'cancelled'


async def test_agent_pipeline_saves_results_updates_deadlines_and_exports(tmp_path,monkeypatch):
    store = Store(tmp_path)
    settings = Settings();settings.llm.model='fixture';settings.search.max_pages=1
    quote = "The Open Source Fund accepts applications until November 3rd 2026."
    text = quote + " Free software and security testing projects are eligible."
    async def fetch(_url):
        return text,"https://nlnet.nl/restack",[]
    async def complete(*_):
        return ExtractionBatch(items=[GrantExtraction(title="Open Source Fund",organizer="Example",funding_type="grant",deadline_date="2026-11-03",status="open",evidence_excerpt=quote,analysis="Цікаво для відкритого ПЗ.")]),{"input_tokens":100,"output_tokens":30}
    monkeypatch.setattr(agent,'fetch_page',fetch);monkeypatch.setattr(agent,'complete_json',complete)
    first = await agent.run_agent(store,settings,'',{'id':'run1'})
    assert first['new'] == 1 and first['pages_checked'] == 1
    second = await agent.run_agent(store,settings,'',{'id':'run2'})
    assert second['new'] == 0 and len(store.grants()) == 1
    assert store.grants()[0]['evidence_verified']
    report = agent.markdown_report(second)
    assert 'Open Source Fund' in report and 'https://nlnet.nl/restack' in report


async def test_source_fetch_refuses_private_networks():
    with pytest.raises(ValueError,match='публічними'):
        await agent.public_url('http://127.0.0.1/private')


@pytest.mark.parametrize("policy,controls,expected", [
    ("auto",{"values":[False,True],"default":True},False),
    ("on",{"values":[False,True],"default":True},True),
    ("auto",{"values":["low","high"],"default":"high"},"low"),
    ("auto",{},None),
])
async def test_ollama_thinking_controls_are_applied(policy,controls,expected,monkeypatch):
    calls=[]
    def handler(request):
        if request.url.path=='/api/show':
            return httpx.Response(200,json={"thinking":controls})
        payload=json.loads(request.content);calls.append(payload)
        return httpx.Response(200,json={"message":{"content":'{"message":"ok"}'},"eval_count":10})
    monkeypatch.setattr(llm,'client',lambda **kwargs:httpx.AsyncClient(transport=httpx.MockTransport(handler),**kwargs))
    await llm.complete_json(LLMSettings(model='fixture-thinking',ollama_thinking=policy),'','test','test',Reply)
    if expected is None:
        assert 'think' not in calls[0]
    else:
        assert calls[0]['think']==expected


async def test_failed_generation_retains_token_usage(monkeypatch):
    def handler(request):
        if request.url.path=='/api/show':
            return httpx.Response(200,json={"thinking":{"values":[False,True]}})
        return httpx.Response(200,json={"message":{"content":"","thinking":"private trace"},"done_reason":"length","prompt_eval_count":123,"eval_count":4096})
    monkeypatch.setattr(llm,'client',lambda **kwargs:httpx.AsyncClient(transport=httpx.MockTransport(handler),**kwargs))
    with pytest.raises(llm.ModelError) as result:
        await llm.complete_json(LLMSettings(model='fixture', ollama_output_auto=False),'','test','test',Reply)
    assert result.value.usage == {"input_tokens": 123, "output_tokens": 4096, "generation_limits": [4096], "thinking": False}
    assert result.value.reason=='output_limit'
    assert 'private trace' not in str(result.value)


async def test_collection_is_persisted_without_llm_and_can_be_reanalyzed_offline(tmp_path,monkeypatch):
    from grant_scout.collector import collect_pages
    store=Store(tmp_path);settings=Settings();settings.llm.model='fixture';settings.search.max_pages=1
    text='Open Source Fund. Applications close November 3rd 2026. Funding for software.'
    async def fetch(_):
        return text,'https://example.org/fund',[]
    collection=await collect_pages(store,settings,{'id':'collect-only'},fetcher=fetch)
    assert collection['status']=='completed'
    assert store.document(collection['document_ids'][0])['text']==text
    async def no_network(_):
        raise AssertionError('Re-analysis must not fetch a page')
    async def complete(*_):
        return ExtractionBatch(items=[GrantExtraction(title='Open Source Fund',organizer='Example',funding_type='grant',evidence_excerpt=text)]),{"input_tokens":20,"output_tokens":10}
    monkeypatch.setattr(agent,'fetch_page',no_network)
    monkeypatch.setattr(agent,'complete_json',complete)
    result=await agent.run_agent(store,settings,'',{'id':'analyze-only'},collection_id=collection['id'])
    assert result['found']==1 and result['used_saved_documents']


def test_deterministic_deadline_overrides_wrong_model_closed_status():
    text='Restack\nThe first call of Restack opened up on September 3rd 2026, with a deadline of November 3rd 2026 12:00 CET (noon).'
    item=GrantExtraction(title='Restack',status='closed',deadline_date='2026-11-04',evidence_excerpt='Wrong translated quotation')
    result=agent.verify_extraction(item,text,'https://nlnet.nl/restack',[],'fixture')
    assert result['deadline_date']=='2026-11-03'
    assert result['deadline_time']=='12:00:00'
    assert result['evidence_verified'] and result['evidence_origin']=='code'
    assert result['source_url']=='https://nlnet.nl/restack'
    assert result['status']==('open' if datetime.now(timezone.utc).date()<=datetime(2026,11,3).date() else 'closed')


def test_code_does_not_invent_timezone_and_excludes_prize_from_grants():
    text='Конкурс на присудження Премії дослідникам\nПрийом заявок завершено\n01.03.2026, 23:59'
    item=GrantExtraction(title='Конкурс на присудження Премії дослідникам',funding_type='grant',deadline_date='2026-03-01',deadline_time='23:59:00Z',deadline_timezone='UTC',evidence_excerpt=text)
    result=agent.verify_extraction(item,text,'https://example.org/calls',[],'test')
    assert result['funding_type']=='prize'
    assert result['deadline_time']=='23:59:00'
    assert result['deadline_timezone'] is None
    assert result['status']=='closed'


def test_catalogue_duplicate_cannot_overwrite_direct_grant(tmp_path):
    store=Store(tmp_path)
    first={'title':'Restack','organizer':'NLnet','round':None,'funding_type':'grant','status':'open','fetched_url':'https://nlnet.nl/restack','source_url':'https://nlnet.nl/restack','evidence_verified':True}
    gid,change=store.upsert_grant(first)
    second={**first,'title':'OIS Restack | Building a healthy Open Internet Stack','organizer':'Different generated publisher','status':'closed','fetched_url':'https://ngi.eu/opencalls','evidence_verified':False}
    assert store.upsert_grant(second)==(gid,'unchanged')
    assert len(store.grants())==1
    assert store.grants()[0]['status']=='open'


def test_catalogue_dates_stay_inside_the_matching_call():
    text = "EIC Accelerator\nExplore\nCall status: Open\nEIC Accelerator 2026\nDeadline dates:\n7.01.2026 | 4.03.2026 | 4.11.2026\nCall status: Open\nEIC STEP Scale Up\nDeadline dates:\n11.02.2026 | 25.11.2026"
    item = GrantExtraction(title='EIC Accelerator', deadline_date='2026-02-11', status='closed', evidence_excerpt=text)
    result = agent.verify_extraction(item,text,'https://example.org/calls',[],'test')
    from datetime import datetime, timezone
    today = datetime.now(timezone.utc).date().isoformat()
    expected = next((d for d in ['2026-01-07','2026-03-04','2026-11-04'] if d >= today),'2026-11-04')
    assert result['deadline_date'] == expected
    assert 'STEP Scale Up' not in result['evidence_excerpt']
    assert result['evidence_verified']


def test_directory_import_updates_existing_profile_once(tmp_path):
    store = Store(tmp_path)
    for source_id, _, _ in DIRECTORY_SOURCES:
        store.delete_source(source_id)
    with store.connect() as db:
        db.execute("DELETE FROM preferences WHERE key = 'lecturer_directory_2023_imported'")
    custom = store.save_source(Source(name="Мій ГУРТ", url="https://www.gurt.org.ua/news/grants", enabled=False))
    settings = store.settings()
    settings.search.max_pages = 8
    settings.llm.model = "local-model"
    store.save_settings(settings)

    migrated = Store(tmp_path)
    sources = migrated.sources()
    assert len(sources) == DEFAULT_SOURCE_COUNT
    assert custom in sources
    assert migrated.settings().search.max_pages == 24
    assert migrated.settings().llm.model == "local-model"
    migrated.delete_source("directory-ncn")
    assert len(Store(tmp_path).sources()) == DEFAULT_SOURCE_COUNT - 1


@pytest.mark.parametrize("size,controls,thinking,limit", [
    ("3.1B", {}, None, 3072),
    ("4.5B", {"values": [False, True]}, False, 3072),
    ("27.8B", {"values": [False, "low", "medium"]}, "low", 12288),
])
async def test_ollama_auto_budget_uses_model_metadata(size, controls, thinking, limit, monkeypatch):
    requests = []

    def handler(request):
        if request.url.path == '/api/show':
            return httpx.Response(200, json={"details": {"parameter_size": size}, "thinking": controls})
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": '{"message":"ok"}'}, "eval_count": 11})

    monkeypatch.setattr(llm, "client", lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs))
    _, usage = await llm.complete_json(LLMSettings(model="alias"), "", "test", "test", Reply)
    assert requests[0].get("think") == thinking
    assert requests[0]["options"]["num_predict"] == limit
    assert usage["generation_limits"] == [limit]


async def test_ollama_auto_budget_retries_only_after_output_limit(monkeypatch):
    limits = []

    def handler(request):
        if request.url.path == "/api/show":
            return httpx.Response(200, json={})
        limit = json.loads(request.content)["options"]["num_predict"]
        limits.append(limit)
        if len(limits) == 1:
            return httpx.Response(200, json={"done_reason": "length", "prompt_eval_count": 200, "eval_count": limit})
        return httpx.Response(200, json={"done_reason": "stop", "message": {"content": '{"message":"ok"}'}, "prompt_eval_count": 200, "eval_count": 3200})

    monkeypatch.setattr(llm, "client", lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs))
    result, usage = await llm.complete_json(LLMSettings(model="fixture"), "", "test", "test", Reply)
    assert result.message == "ok"
    assert limits == [3072, 6144]
    assert usage["output_tokens"] == 6272 and usage["input_tokens"] == 400


def test_ollama_output_budget_fits_context_and_keeps_legacy_manual_value():
    tiny_context = LLMSettings(model="large", context_tokens=4096)
    fast, ceiling = llm.ollama_output_limits(tiny_context, 27, True, "schema", "a" * 6000)
    assert fast == ceiling == 1582
    manual = LLMSettings.model_validate({"model": "large", "max_output_tokens": 5100})
    assert not manual.ollama_output_auto
    assert llm.ollama_output_limits(manual, 27, True, "", "") == (5100, 5100)
    assert llm.ollama_request_timeout(tiny_context, 12288, True) == 645
    assert llm.ollama_request_timeout(manual, 12288, True) == manual.timeout_seconds
