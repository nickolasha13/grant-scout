import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from grant_scout.desktop import ASSETS, MainWindow
from grant_scout.models import DIRECTORY_SOURCES, SEED_SOURCES, Settings
from grant_scout.storage import Store

DEFAULT_SOURCE_COUNT = len(SEED_SOURCES) + len(DIRECTORY_SOURCES)


class FakeOllama(BaseHTTPRequestHandler):
    installed = ["fixture:tiny"]

    def log_message(self, *_):
        pass

    def reply(self, data):
        raw = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/api/tags":
            self.reply({"models":[{"name":m,"size":1000,"details":{"parameter_size":"1B","quantization_level":"Q4"}} for m in self.server.installed]})
        else:
            self.reply({"data":[{"id":"fixture-api"}]})

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/api/pull":
            self.send_response(200)
            self.send_header("Content-Type","application/x-ndjson")
            self.end_headers()
            try:
                for value in (20,40,60,80,100):
                    self.wfile.write((json.dumps({"status":"pulling fixture","total":100,"completed":value})+'\n').encode())
                    self.wfile.flush()
                    time.sleep(.35)
                if request["model"] not in self.server.installed:
                    self.server.installed.append(request["model"])
                self.wfile.write(b'{"status":"success"}\n')
                self.wfile.flush()
            except (BrokenPipeError,ConnectionResetError):
                pass
        elif self.path == "/api/chat":
            self.reply({"message":{"content":'{"message":"Локальна модель працює"}'},"prompt_eval_count":10,"eval_count":5})
        else:
            self.reply({"choices":[{"message":{"content":'{"message":"API працює"}'},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":5}})


def wait_until(predicate, timeout=8):
    deadline = time.monotonic()+timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return
        time.sleep(.02)
    raise AssertionError("Native UI condition timed out")


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setStyleSheet((ASSETS/'theme.qss').read_text())
    yield app


@pytest.fixture
def desktop(qapp, tmp_path, monkeypatch):
    import keyring
    monkeypatch.setattr(keyring,'get_password',lambda *_:None)
    for name in ('ZAI_API_KEY','LLM_API_KEY'):
        monkeypatch.delenv(name,raising=False)
    fake = ThreadingHTTPServer(('127.0.0.1',0),FakeOllama)
    fake.installed = ['fixture:tiny']
    threading.Thread(target=fake.serve_forever,daemon=True).start()
    store = Store(tmp_path)
    settings = Settings()
    settings.llm.ollama_url = f'http://127.0.0.1:{fake.server_port}'
    store.save_settings(settings)
    window = MainWindow(store)
    window.show()
    wait_until(lambda:window.initialized and window.state['ollama_status']=='connected')
    yield window,store,fake
    window.close()
    QApplication.processEvents()
    fake.shutdown()


def test_native_selection_and_local_connection(desktop):
    window,store,_ = desktop
    window.navigate(3)
    assert window.models_table.rowCount()==1
    QTest.mouseClick(window.models_table.cellWidget(0,4),Qt.MouseButton.LeftButton)
    wait_until(lambda:store.settings().llm.model=='fixture:tiny' and not window.save_pending)
    assert window.local_selection.text()=='Вибрано: fixture:tiny'
    window.save_and('test')
    wait_until(lambda:any(j['kind']=='test' and j['state']=='completed' for j in window.state['jobs']))
    assert 'Локальна модель працює' in window.test_job.message.text()


def test_native_download_progress_completion_and_cancellation(desktop):
    window,store,_ = desktop
    window.navigate(3)
    window.pull_tag.setCurrentText('fixture-new:tiny')
    QTest.mouseClick(window.pull_button,Qt.MouseButton.LeftButton)
    wait_until(lambda:window.pull_job.cancel_button.isVisible())
    assert window.pull_job.progress.isVisible()
    wait_until(lambda:window.models_table.rowCount()==2)
    assert store.settings().llm.model==''  # Download must not silently select a model.
    window.pull_tag.setCurrentText('fixture-cancel:tiny')
    QTest.mouseClick(window.pull_button,Qt.MouseButton.LeftButton)
    wait_until(lambda:window.pull_job.title.text()=='fixture-cancel:tiny' and window.pull_job.cancel_button.isVisible())
    QTest.mouseClick(window.pull_job.cancel_button,Qt.MouseButton.LeftButton)
    wait_until(lambda:any(j['name']=='fixture-cancel:tiny' and j['state']=='cancelled' for j in window.state['jobs']))


def test_native_api_settings_clear_key_and_list_models(desktop):
    window,store,fake = desktop
    window.navigate(3)
    window.model_tabs.setCurrentIndex(1)
    window.provider.setCurrentIndex(window.provider.findData('compatible'))
    window.api_base.setText(f'http://127.0.0.1:{fake.server_port}/v1')
    window.api_model.setCurrentText('fixture-api')
    secret = 'native-test-secret-not-real'
    window.api_key.setText(secret)
    window.save_and('test')
    wait_until(lambda:any(j['kind']=='test' and j['state']=='completed' for j in window.state['jobs']))
    assert window.api_key.text()==''
    assert secret not in json.dumps(window.state)
    assert secret.encode() not in store.path.read_bytes()
    assert 'API працює' in window.test_job.message.text()
    window.save_and('api_models')
    wait_until(lambda:window.state['api_models']==['fixture-api'])
    window.engine.submit('clear_key')
    wait_until(lambda:not window.state['has_api_key'])


def test_all_five_native_pages_and_sources(desktop):
    window,_,_ = desktop
    for i in range(5):
        window.navigate(i)
        QApplication.processEvents()
        assert window.pages.currentIndex()==i
    assert window.source_table.rowCount() == DEFAULT_SOURCE_COUNT
    window.engine.submit('save_source',{'name':'Fixture Foundation','url':'https://example.org/grants'})
    wait_until(lambda:window.source_table.rowCount() == DEFAULT_SOURCE_COUNT + 1)


def test_native_collect_without_model_then_analyze_saved(desktop,monkeypatch):
    from grant_scout import collector,agent
    from grant_scout.models import ExtractionBatch,GrantExtraction
    window,store,_=desktop
    calls=[]
    async def fetch(url):
        return 'Fixture Fund. Software project grant; applications open. '+('Details. '*30),url,[]
    async def complete(*args):
        calls.append(args)
        return ExtractionBatch(items=[GrantExtraction(title='Fixture Fund',funding_type='grant',evidence_excerpt='Fixture Fund. Software project grant; applications open.')]),{'input_tokens':20,'output_tokens':10}
    monkeypatch.setattr(collector,'fetch_page',fetch)
    monkeypatch.setattr(agent,'complete_json',complete)
    window.navigate(0)
    assert store.settings().llm.model==''
    QTest.mouseClick(window.collect_button,Qt.MouseButton.LeftButton)
    wait_until(lambda:window.state.get('latest_collection') is not None and window.analyze_button.isEnabled())
    assert not calls
    assert len(store.latest_collection()['document_ids']) == DEFAULT_SOURCE_COUNT
    window.choose_model('fixture:tiny')
    wait_until(lambda:not window.save_pending)
    async def forbidden(_):
        raise AssertionError('Analysis of saved documents must not download pages')
    monkeypatch.setattr(collector,'fetch_page',forbidden)
    monkeypatch.setattr(agent,'fetch_page',forbidden)
    QTest.mouseClick(window.analyze_button,Qt.MouseButton.LeftButton)
    wait_until(lambda:any(r.get('used_saved_documents') and r['status']=='completed' for r in window.state['runs']))
    assert len(calls) == DEFAULT_SOURCE_COUNT


def test_profile_persists_and_archive_filter_defaults_to_active(desktop):
    window,store,_=desktop
    window.applicant_country.setText('Україна')
    window.applicant_type.setCurrentIndex(window.applicant_type.findData('individual'))
    window.legal_entity.setCurrentIndex(window.legal_entity.findData('no'))
    window.applicant_stage.setText('Ідея без MVP')
    window.save_and()
    wait_until(lambda:not window.save_pending)
    profile=store.settings().search.applicant
    assert profile.applicant_type=='individual' and profile.legal_entity=='no'
    assert profile.stage=='Ідея без MVP'
    from grant_scout.models import GrantExtraction
    for title,status in [('Current grant','open'),('Archive grant','closed')]:
        g=GrantExtraction(title=title,status=status,funding_type='grant').model_dump(mode='json')
        store.upsert_grant({**g,'fetched_url':'https://example.org/'+status})
    window.engine.submit('snapshot')
    wait_until(lambda:len(window.state['grants'])==2)
    assert window.grant_filter.currentData()=='active'
    assert window.grant_table.rowCount()==1
    window.grant_filter.setCurrentIndex(window.grant_filter.findData('closed'))
    assert window.grant_table.rowCount()==1
    assert window.grant_table.item(0,0).text()=='Archive grant'
    assert 'Архів' in window.grant_table.item(0,3).text()
    assert all(g['profile_changed'] for g in window.state['grants'])


def test_ollama_budget_controls_persist_manual_override(desktop):
    window, store, _ = desktop
    assert window.auto_budget.isChecked()
    assert not window.output_tokens.isEnabled()
    window.model_tabs.setCurrentIndex(1)
    assert window.output_tokens.isEnabled()
    window.model_tabs.setCurrentIndex(0)
    window.auto_budget.setChecked(False)
    window.output_tokens.setValue(7168)
    window.save_and()
    wait_until(lambda: not window.save_pending)
    assert not store.settings().llm.ollama_output_auto
    assert store.settings().llm.max_output_tokens == 7168


def test_ollama_notice_clears_after_background_reconnect(desktop, monkeypatch):
    from grant_scout import service

    window, _, _ = desktop
    original = service.ollama_models
    offline = threading.Event()
    offline.set()

    async def models(url):
        if offline.is_set():
            raise service.ModelError("Немає з'єднання із сервісом.")
        return await original(url)

    monkeypatch.setattr(service, "ollama_models", models)
    monkeypatch.setattr(service.ApplicationService, "OLLAMA_CHECK_INTERVAL", 0.1)
    window.engine.submit("models")
    wait_until(lambda: window.notification.isVisible() and window.state["ollama_status"] == "offline")
    offline.clear()
    wait_until(lambda: window.state["ollama_status"] == "connected" and not window.notification.isVisible())
    assert not window.statusBar().currentMessage()


def test_ollama_refresh_keeps_unrelated_error_notice(desktop):
    window, _, _ = desktop
    window.show_notice("Звіт не знайдено.", True)
    window.receive_state(window.state)
    assert window.notification.isVisible()
    assert window.notification.text() == "Звіт не знайдено."
