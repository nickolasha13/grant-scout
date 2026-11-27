"""Native desktop UI: Python + Qt Widgets. No browser, HTML renderer or HTTP server."""
import argparse
import json
import logging
import os
from pathlib import Path
import sys

from platformdirs import user_data_path
from PySide6.QtCore import Qt, QTimer, QUrl, QLockFile
from PySide6.QtGui import QColor, QDesktopServices, QFont, QIcon
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
    QFormLayout, QFrame, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton,
    QScrollArea, QSizePolicy, QSpinBox, QStackedWidget, QTabWidget, QTableWidget,
    QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget,
)

from .engine import Engine
from .models import PROVIDERS, Settings, Source, opportunity_note
from .storage import Store


ASSETS = Path(__file__).parent / "assets"
STATUS = {"open":"Прийом відкрито", "upcoming":"Очікується", "closed":"Завершено", "rolling":"Постійний прийом", "unknown":"Потрібна перевірка"}
RELEVANCE = {"interesting":"Цікаво", "conditional":"Умовно цікаво", "not_relevant":"Не підходить", "unknown":"Потрібна перевірка"}
FUNDING = {"grant":"Грант", "investment":"Інвестиції", "credits":"Кредити на сервіси", "training":"Навчання", "procurement":"Закупівля", "prize":"Премія", "unknown":"Тип не підтверджено"}
FIT = {"eligible":"Може підходити", "ineligible":"Не відповідає умовам", "conditional":"Є додаткові умови", "unknown":"Участь не підтверджено"}
APPLICANTS = {"student":"Студент/студентка", "individual":"Фізична особа", "team":"Команда", "company":"Компанія", "nonprofit":"Неприбуткова організація", "university":"Університет", "unknown":"Не вказано"}


def fit_label(grant):
    return "Повторіть аналіз профілю" if grant.get("profile_changed") else FIT.get(grant.get("applicant_fit"), FIT["unknown"])


RUN_STATUS = {"running":"Виконується", "completed":"Завершено", "partial":"Частково", "failed":"Помилка", "cancelled":"Скасовано", "interrupted":"Перервано"}


def data_directory():
    return Path(os.environ["GRANT_SCOUT_DATA_DIR"]) if os.environ.get("GRANT_SCOUT_DATA_DIR") else user_data_path("Grant Scout", appauthor=False)


def label(text="", role=None, wrap=False):
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    if role:
        widget.setProperty("role", role)
    widget.setWordWrap(wrap)
    return widget


def button(text, callback=None, primary=False, name=None):
    widget = QPushButton(text)
    widget.setProperty("primary", primary)
    widget.setCursor(Qt.CursorShape.PointingHandCursor)
    if name:
        widget.setObjectName(name)
    if callback:
        widget.clicked.connect(callback)
    return widget


def row(*widgets, stretch=False):
    layout = QHBoxLayout()
    layout.setSpacing(10)
    for widget in widgets:
        layout.addWidget(widget)
    if stretch:
        layout.addStretch()
    return layout


def table(headers, name=None):
    widget = QTableWidget(0, len(headers))
    if name:
        widget.setObjectName(name)
    widget.setHorizontalHeaderLabels(headers)
    widget.verticalHeader().hide()
    widget.verticalHeader().setDefaultSectionSize(51)
    widget.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    widget.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
    widget.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    widget.setAlternatingRowColors(True)
    widget.setShowGrid(False)
    widget.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    widget.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    widget.setMinimumHeight(160)
    return widget


def put_item(target, r, c, text, identity=None):
    item = QTableWidgetItem(str(text or "—"))
    item.setToolTip(str(text or "—"))
    if identity:
        item.setData(Qt.ItemDataRole.UserRole, identity)
    target.setItem(r, c, item)
    return item


def spin(value, minimum, maximum, step=1):
    widget = QSpinBox()
    widget.setRange(minimum, maximum)
    widget.setSingleStep(step)
    widget.setValue(value)
    return widget


def date_text(value):
    if not value:
        return "Не підтверджено"
    return str(value).replace("T", " ")[:16]


class JobPanel(QFrame):
    def __init__(self, kind, cancel):
        super().__init__()
        self.kind, self.job_id = kind, None
        self.setProperty("role", "card")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(17, 13, 17, 13)
        self.title = label("", "section")
        self.message = label("", "subtitle", True)
        self.cancel_button = button("Скасувати", lambda: cancel(self.job_id))
        layout.addLayout(row(self.title, self.cancel_button))
        layout.addWidget(self.message)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        layout.addWidget(self.progress)
        self.hide()

    def update_job(self, jobs):
        kinds = {"run", "collect"} if self.kind == "run" else {self.kind}
        job = next((j for j in reversed(jobs) if j["kind"] in kinds), None)
        self.setVisible(job is not None)
        if not job:
            return
        self.job_id = job["id"]
        running = job["state"] == "running"
        self.title.setText(job["name"])
        message = job["message"]
        if self.kind == "pull" and running:
            if message.startswith("pulling "):
                message = "Завантажую ваги моделі…" if job.get("total_bytes") else "Отримую опис моделі…"
            if job.get("total_bytes"):
                message += f" Поточний шар: {job.get('progress', 0)}% · {job.get('completed_bytes', 0)/1e9:.2f} / {job['total_bytes']/1e9:.2f} GB"
        if job["state"] == "completed" and self.kind == "test":
            message += " " + job.get("result", {}).get("reply", "")
        self.message.setText(message)
        self.cancel_button.setVisible(running)
        self.progress.setVisible(running)
        self.progress.setRange(0, 100 if job.get("progress") else 0)
        self.progress.setValue(job.get("progress", 0))


class MainWindow(QMainWindow):
    def __init__(self, store):
        super().__init__()
        self.setWindowTitle("Grant Scout")
        self.setWindowIcon(QIcon(str(ASSETS / "icon.svg")))
        self.resize(1280, 890)
        self.setMinimumSize(1000, 700)
        self.state = None
        self.initialized = False
        self.local_selected = ""
        self.after_save = None
        self.save_pending = False
        self.last_tables = {}
        self.seen_jobs = {}
        self.notice_source = None
        self.run_export_id = ""
        self.engine = Engine(store)
        self.engine.state_changed.connect(self.receive_state)
        self.engine.completed.connect(self.command_completed)
        self.engine.failed.connect(self.command_failed)
        self.engine.ready.connect(self.engine_ready)
        self.build_ui()
        self.timer = QTimer(self)
        self.timer.setInterval(1100)
        self.timer.timeout.connect(lambda: self.engine.submit("snapshot"))
        self.engine.start()

    def build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        layout = QHBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        sidebar = QWidget()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(210)
        nav = QVBoxLayout(sidebar)
        nav.setContentsMargins(18, 30, 18, 24)
        nav.setSpacing(7)
        nav.addWidget(label("Grant Scout", "brand"))
        nav.addSpacing(20)
        self.nav_buttons = []
        for index, text in enumerate(("Огляд", "Конкурси", "Джерела", "Моделі та API", "Історія запусків")):
            item = button(text, lambda _=False, i=index: self.navigate(i))
            item.setProperty("nav", True)
            item.setCheckable(True)
            nav.addWidget(item)
            self.nav_buttons.append(item)
        nav.addStretch()
        layout.addWidget(sidebar)
        right = QWidget()
        right.setObjectName("mainArea")
        content = QVBoxLayout(right)
        content.setContentsMargins(30, 25, 30, 10)
        content.setSpacing(16)
        self.notification = label("", "message", True)
        self.notification.hide()
        content.addWidget(self.notification)
        self.pages = QStackedWidget()
        content.addWidget(self.pages, 1)
        layout.addWidget(right, 1)
        self.build_overview()
        self.build_grants()
        self.build_sources()
        self.build_models()
        self.build_history()
        self.navigate(0)

    def new_page(self, title):
        inner = QWidget()
        layout = QVBoxLayout(inner)
        layout.setContentsMargins(0, 0, 0, 15)
        layout.setSpacing(20)
        layout.addWidget(label(title, "title"))
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(inner)
        self.pages.addWidget(scroll)
        return layout

    def navigate(self, index):
        self.pages.setCurrentIndex(index)
        for i, item in enumerate(self.nav_buttons):
            item.setChecked(i == index)

    def build_overview(self):
        page = self.new_page("Огляд")
        self.run_button = button("Знайти конкурси", self.start_search, True, "runButton")
        self.collect_button = button("Зібрати сторінки", lambda: self.save_and("collect"), name="collectPages")
        self.analyze_button = button("Аналізувати зібране", lambda: self.save_and("analyze_saved"), name="analyzeSaved")
        self.documents_button = button("Зібрані документи…", lambda: self.engine.submit("documents"))
        page.addLayout(row(self.run_button, self.collect_button, self.analyze_button, self.documents_button, stretch=True))
        self.collection_note = label("", "subtitle", True)
        self.collection_note.hide()
        page.addWidget(self.collection_note)
        self.overview_run = JobPanel("run", self.cancel_job)
        page.addWidget(self.overview_run)
        self.stats = label("", "subtitle", True)
        page.addWidget(self.stats)
        page.addLayout(row(label("Знайдені можливості", "section"), button("Усі конкурси →", lambda: self.navigate(1))))
        self.overview_empty = label("Поки немає актуальних грантів.", "subtitle", True)
        page.addWidget(self.overview_empty)
        self.recent_table = table(["Конкурс", "Дедлайн", "Оцінка"], "recentTable")
        self.recent_table.cellDoubleClicked.connect(lambda r, _: self.open_grant(self.recent_table.item(r,0).data(Qt.ItemDataRole.UserRole)))
        page.addWidget(self.recent_table)
        self.current_model_label = label("Модель ще не вибрана", "subtitle")
        self.current_model_label.setObjectName("currentModel")
        page.addWidget(self.current_model_label)
        page.addStretch()

    def build_grants(self):
        page = self.new_page("Конкурси")
        self.grant_search = QLineEdit()
        self.grant_search.setPlaceholderText("Пошук за назвою, організатором чи темою…")
        self.grant_search.setObjectName("grantSearch")
        self.grant_filter = QComboBox()
        self.grant_filter.setObjectName("statusFilter")
        self.grant_filter.addItem("Актуальні та очікувані", "active")
        self.grant_filter.addItem("Усі статуси", "all")
        for code, name in STATUS.items():
            self.grant_filter.addItem(name, code)
        self.funding_filter = QComboBox()
        self.funding_filter.addItem("Уся підтримка", "all")
        for code, name in FUNDING.items():
            self.funding_filter.addItem(name, code)
        self.funding_filter.setCurrentIndex(1)
        for control in (self.grant_search, self.grant_filter, self.funding_filter):
            (control.textChanged if isinstance(control,QLineEdit) else control.currentIndexChanged).connect(self.update_grants)
        page.addLayout(row(self.grant_search, self.grant_filter, self.funding_filter))
        self.grant_table = table(["Конкурс", "Організатор", "Дедлайн", "Статус", "Оцінка", "Участь для профілю"], "grantsTable")
        self.grant_table.setMinimumHeight(360)
        self.grant_table.cellDoubleClicked.connect(lambda r, _: self.open_grant(self.grant_table.item(r,0).data(Qt.ItemDataRole.UserRole)))
        page.addWidget(self.grant_table)
        self.grants_count = label("Поки немає результатів", "subtitle")
        page.addWidget(self.grants_count)
        page.addLayout(row(button("Відкрити картку", self.open_selected_grant), button("Знайти конкурси", self.start_search, True), stretch=True))
        page.addStretch()

    def build_sources(self):
        page = self.new_page("Джерела та пошук")
        page.addLayout(row(button("Додати джерело", self.add_source, True, "addSource"), stretch=True))
        self.source_table = table(["Джерело", "URL", "Увімкнено", "Дія"], "sourcesTable")
        self.source_table.horizontalHeader().setSectionResizeMode(1,QHeaderView.ResizeMode.Stretch)
        self.source_table.setMinimumHeight(260)
        page.addWidget(self.source_table)
        group = QGroupBox("Профіль пошуку")
        form = QFormLayout(group)
        form.setSpacing(13)
        self.profile = QPlainTextEdit()
        self.profile.setMaximumHeight(105)
        self.profile.setObjectName("searchProfile")
        self.applicant_country = QLineEdit()
        self.applicant_country.setObjectName("applicantCountry")
        self.applicant_type = QComboBox()
        self.applicant_type.setObjectName("applicantType")
        for code, name in APPLICANTS.items():
            self.applicant_type.addItem(name,code)
        self.legal_entity = QComboBox()
        self.legal_entity.setObjectName("legalEntity")
        for name, code in (("Не вказано","unknown"),("Є юридична особа","yes"),("Немає юридичної особи","no")):
            self.legal_entity.addItem(name,code)
        self.applicant_stage = QLineEdit()
        self.applicant_stage.setObjectName("applicantStage")
        self.max_pages = spin(24,1,40)
        self.follow_links = QCheckBox("Переходити до пов’язаних умов конкурсів")
        form.addRow("Для кого й що шукаємо",self.profile)
        form.addRow("Країна заявника",self.applicant_country)
        form.addRow("Тип заявника",self.applicant_type)
        form.addRow("Юридична особа",self.legal_entity)
        form.addRow("Стадія проєкту",self.applicant_stage)
        form.addRow("Сторінок за запуск (разом з умовами)",self.max_pages)
        form.addRow("",self.follow_links)
        page.addWidget(group)
        schedule = QGroupBox("Автоматичні перевірки")
        form = QFormLayout(schedule)
        self.schedule_enabled = QCheckBox("Увімкнути розклад")
        self.schedule_interval = QComboBox()
        self.schedule_interval.addItem("Раз на тиждень",168)
        self.schedule_interval.addItem("Щодня",24)
        self.schedule_note = label("Розклад працює, поки відкрито застосунок.","subtitle",True)
        form.addRow(self.schedule_enabled)
        form.addRow("Як часто",self.schedule_interval)
        form.addRow(self.schedule_note)
        page.addWidget(schedule)
        page.addLayout(row(button("Зберегти налаштування",lambda: self.save_and(),True),stretch=True))
        page.addStretch()

    def build_models(self):
        page = self.new_page("Моделі та API")
        page.addLayout(row(button("Перевірити модель",lambda: self.save_and("test"),False,"testModel"),button("Зберегти налаштування",lambda: self.save_and(),True,"saveSettings"),stretch=True))
        self.test_job = JobPanel("test", self.cancel_job)
        self.pull_job = JobPanel("pull", self.cancel_job)
        page.addWidget(self.test_job)
        page.addWidget(self.pull_job)
        self.model_tabs = QTabWidget()
        self.model_tabs.setObjectName("modelTabs")
        page.addWidget(self.model_tabs)
        local = QWidget()
        content = QVBoxLayout(local)
        content.setContentsMargins(20,22,20,22)
        content.setSpacing(16)
        self.ollama_connection = label("Перевіряю Ollama…", "subtitle", True)
        self.ollama_url = QLineEdit("http://127.0.0.1:11434")
        self.ollama_url.setObjectName("ollamaURL")
        content.addWidget(self.ollama_connection)
        content.addLayout(row(self.ollama_url,button("Оновити",lambda: self.save_and("models"),name="refreshModels")))
        content.addWidget(label("Встановлені моделі", "section"))
        self.models_table = table(["Модель", "Параметри", "Квантизація", "Розмір", "Дія"],"modelsTable")
        content.addWidget(self.models_table)
        self.local_selection = label("Модель ще не вибрана", "subtitle")
        content.addWidget(self.local_selection)
        group = QGroupBox("Завантажити модель до Ollama")
        form = QVBoxLayout(group)
        self.pull_tag = QComboBox()
        self.pull_tag.setObjectName("pullTag")
        self.pull_tag.setEditable(True)
        self.pull_tag.addItems(["qwen3.5:4b","qwen3.5:9b","gemma4:12b"])
        self.pull_button = button("Завантажити",self.download_model,True,"downloadModel")
        form.addLayout(row(self.pull_tag,self.pull_button))
        form.addWidget(button("Відкрити бібліотеку Ollama ↗",lambda: QDesktopServices.openUrl(QUrl("https://ollama.com/library"))))
        content.addWidget(group)
        self.model_tabs.addTab(local,"Локально · Ollama")

        remote = QWidget()
        form = QFormLayout(remote)
        form.setContentsMargins(22,25,22,25)
        form.setSpacing(15)
        self.provider = QComboBox()
        self.provider.setObjectName("apiProvider")
        for code, item in PROVIDERS.items():
            self.provider.addItem(item["name"], code)
        self.provider.currentIndexChanged.connect(self.provider_changed)
        self.api_model = QComboBox()
        self.api_model.setEditable(True)
        self.api_model.setObjectName("apiModel")
        self.api_base = QLineEdit()
        self.api_base.setObjectName("apiBase")
        self.api_key = QLineEdit()
        self.api_key.setObjectName("apiKey")
        self.api_key.setMaxLength(4096)
        self.api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_key.setPlaceholderText("Новий ключ або залиште порожнім")
        self.remember_key = QCheckBox("Зберегти новий ключ у системній в’язці ключів")
        self.api_env = QLineEdit()
        self.api_env.setObjectName("apiEnvironment")
        self.key_note = label("Без збереження ключ доступний лише до закриття програми.","subtitle",True)
        form.addRow("Провайдер",self.provider)
        form.addRow("Модель · точний ID",self.api_model)
        form.addRow("Адреса API",self.api_base)
        form.addRow("Ключ API",self.api_key)
        form.addRow("",self.remember_key)
        form.addRow("Або змінна середовища",self.api_env)
        form.addRow(self.key_note)
        form.addRow(button("Отримати список моделей",lambda: self.save_and("api_models"),name="listAPIModels"))
        form.addRow(button("Прибрати збережений ключ",lambda: self.save_and("clear_key")))
        self.model_tabs.addTab(remote,"Хмарний API")
        limits = QGroupBox("Ліміти генерації")
        form = QFormLayout(limits)
        self.output_tokens = spin(4096,128,32768,256)
        self.context_tokens = spin(16384,4096,131072,4096)
        self.timeout = spin(180,10,900,10)
        self.thinking_mode = QComboBox()
        self.thinking_mode.setObjectName("thinkingMode")
        self.thinking_mode.addItem("Авто","auto")
        self.thinking_mode.addItem("Вимкнути thinking","off")
        self.thinking_mode.addItem("Увімкнути thinking","on")
        self.auto_budget = QCheckBox("Підбирати ліміт за моделлю та thinking")
        self.auto_budget.setObjectName("ollamaAutoBudget")
        self.auto_budget.setChecked(True)
        self.auto_budget.toggled.connect(self.update_budget_controls)
        self.model_tabs.currentChanged.connect(self.update_budget_controls)
        form.addRow("Бюджет Ollama", self.auto_budget)
        form.addRow("Ручний ліміт вихідних токенів",self.output_tokens)
        self.update_budget_controls()
        form.addRow("Контекст Ollama, токенів",self.context_tokens)
        form.addRow("Базовий час очікування, с",self.timeout)
        form.addRow("Thinking в Ollama",self.thinking_mode)
        page.addWidget(limits)
        page.addStretch()

    def update_budget_controls(self, *_):
        local = self.model_tabs.currentIndex() == 0
        self.auto_budget.setEnabled(local)
        self.output_tokens.setEnabled(not local or not self.auto_budget.isChecked())

    def build_history(self):
        page = self.new_page("Історія запусків")
        self.history_table = table(["Запуск", "Модель", "Стан", "Картки", "Нові / зміни"],"historyTable")
        self.history_table.setMinimumHeight(350)
        self.history_table.cellDoubleClicked.connect(lambda r,_: self.open_run(self.history_table.item(r,0).data(Qt.ItemDataRole.UserRole)))
        page.addWidget(self.history_table)
        page.addLayout(row(button("Докладніше",self.open_selected_run),button("Зберегти звіт…",self.export_selected_run,True,"exportReport"),stretch=True))
        page.addStretch()

    def engine_ready(self):
        self.engine.submit("snapshot")
        self.engine.submit("models")
        self.timer.start()

    def show_notice(self,text,error=False, *, source=None):
        self.notice_source = source
        self.notification.setText(text)
        self.notification.setProperty("role","error" if error else "message")
        self.notification.style().unpolish(self.notification)
        self.notification.style().polish(self.notification)
        self.notification.show()
        self.statusBar().showMessage(text,10000)

    def load_settings(self,settings):
        llm = settings["llm"]
        self.local_selected = llm["model"] if llm["mode"] == "ollama" else ""
        self.ollama_url.setText(llm["ollama_url"])
        self.provider.blockSignals(True)
        self.provider.setCurrentIndex(self.provider.findData(llm["provider"]))
        self.provider.blockSignals(False)
        self.provider_changed()
        self.api_base.setText(llm["base_url"])
        self.api_env.setText(llm["api_key_env"])
        if llm["mode"] == "api":
            self.api_model.setCurrentText(llm["model"])
        self.model_tabs.setCurrentIndex(0 if llm["mode"] == "ollama" else 1)
        self.auto_budget.setChecked(llm["ollama_output_auto"])
        self.output_tokens.setValue(llm["max_output_tokens"])
        self.context_tokens.setValue(llm["context_tokens"])
        self.timeout.setValue(llm["timeout_seconds"])
        self.thinking_mode.setCurrentIndex(self.thinking_mode.findData(llm.get("ollama_thinking","auto")))
        self.profile.setPlainText(settings["search"]["profile"])
        applicant = settings["search"]["applicant"]
        self.applicant_country.setText(applicant["country"])
        self.applicant_type.setCurrentIndex(self.applicant_type.findData(applicant["applicant_type"]))
        self.legal_entity.setCurrentIndex(self.legal_entity.findData(applicant["legal_entity"]))
        self.applicant_stage.setText(applicant["stage"])
        self.max_pages.setValue(settings["search"]["max_pages"])
        self.follow_links.setChecked(settings["search"]["follow_links"])
        self.schedule_enabled.setChecked(settings["schedule"]["enabled"])
        self.schedule_interval.setCurrentIndex(self.schedule_interval.findData(settings["schedule"]["interval_hours"]))
        self.local_selection.setText("Вибрано: " + (self.local_selected or "модель ще не вибрана"))

    def provider_changed(self):
        if not hasattr(self,"api_base"):
            return
        provider = PROVIDERS[self.provider.currentData()]
        self.api_base.setText(provider["base_url"])
        self.api_env.setText(provider["env"])
        self.api_model.clear()
        self.api_model.addItems(provider["models"])
        self.api_key.clear()

    def collect_settings(self):
        value = Settings.model_validate({
            "llm":{"mode":"ollama" if self.model_tabs.currentIndex() == 0 else "api",
                   "model":self.local_selected if self.model_tabs.currentIndex() == 0 else self.api_model.currentText().strip(),
                   "ollama_url":self.ollama_url.text(),"provider":self.provider.currentData(),
                   "base_url":self.api_base.text(),"api_key_env":self.api_env.text(),
                   "max_output_tokens":self.output_tokens.value(),"context_tokens":self.context_tokens.value(),"timeout_seconds":self.timeout.value(),
                   "ollama_thinking":self.thinking_mode.currentData(), "ollama_output_auto":self.auto_budget.isChecked()},
            "search":{"profile":self.profile.toPlainText(),"applicant":{"country":self.applicant_country.text(),"applicant_type":self.applicant_type.currentData(),"legal_entity":self.legal_entity.currentData(),"stage":self.applicant_stage.text()},"max_pages":self.max_pages.value(),"follow_links":self.follow_links.isChecked()},
            "schedule":{"enabled":self.schedule_enabled.isChecked(),"interval_hours":self.schedule_interval.currentData()}})
        return {"settings":value.model_dump(),"api_key":self.api_key.text() or None,
                "secret_action":("keyring" if self.remember_key.isChecked() else "session") if self.api_key.text() else "keep"}

    def save_and(self, action=None, payload=None):
        if self.save_pending:
            self.show_notice("Зачекайте завершення збереження.")
            return
        try:
            data = self.collect_settings()
        except ValueError:
            self.show_notice("Перевірте URL підключення, назву змінної середовища та профіль пошуку.",True)
            return
        self.after_save = (action,payload)
        self.save_pending = True
        self.engine.submit("save_settings",data)

    def choose_model(self,name):
        self.local_selected = name
        self.local_selection.setText("Вибрано: " + name)
        self.model_tabs.setCurrentIndex(0)
        self.save_and()

    def download_model(self):
        self.save_and("pull",{"model":self.pull_tag.currentText().strip()})

    def start_search(self):
        self.save_and("run")

    def cancel_job(self,jid):
        if jid:
            self.engine.submit("cancel",{"id":jid})

    def command_completed(self,action,result):
        if action == "save_settings":
            self.save_pending = False
            self.api_key.clear()
            pending = self.after_save
            self.after_save = None
            if pending and pending[0]:
                self.engine.submit(*pending)
            else:
                self.show_notice("Налаштування збережено.")
        elif action == "api_models":
            current = self.api_model.currentText()
            self.api_model.clear()
            self.api_model.addItems(self.state["api_models"])
            self.api_model.setCurrentText(current)
            self.show_notice(f"Отримано моделей: {len(self.state['api_models'])}. ID також можна ввести вручну.")
        elif action == "report":
            path,_ = QFileDialog.getSaveFileName(self,"Зберегти звіт",f"grant-scout-{self.run_export_id[:8]}.md","Markdown (*.md)")
            if path:
                try:
                    Path(path).write_text(result,encoding="utf-8")
                    self.show_notice("Звіт збережено: " + path)
                except OSError:
                    self.show_notice("Не вдалося зберегти файл. Виберіть іншу папку.",True)
        elif action == "documents":
            self.open_documents(result)
        elif action == "save_source":
            self.show_notice("Джерело додано.")
        elif action == "clear_key":
            self.show_notice("Збережений ключ прибрано. Змінні середовища залишаються без змін.")

    def command_failed(self,action,message):
        if action == "save_settings":
            self.save_pending = False
            self.after_save = None
        if action == "models":
            if not self.state or self.state["ollama_status"] != "connected":
                self.show_notice(message, True, source="ollama")
        else:
            self.show_notice(message, True)

    def receive_state(self,state):
        self.state = state
        if state["ollama_status"] == "connected" and self.notice_source == "ollama":
            self.notification.hide()
            self.statusBar().clearMessage()
            self.notice_source = None
        if not self.initialized:
            self.load_settings(state["settings"])
            self.initialized = True
        self.overview_run.update_job(state["jobs"])
        self.test_job.update_job(state["jobs"])
        self.pull_job.update_job(state["jobs"])
        running = {j["kind"] for j in state["jobs"] if j["state"] == "running"}
        idle = not ({"run","test","collect"} & running)
        self.run_button.setEnabled(idle)
        self.collect_button.setEnabled(idle)
        self.analyze_button.setEnabled(idle and bool(state.get("latest_collection")))
        collection = state.get("latest_collection")
        self.documents_button.setEnabled(bool(collection))
        self.collection_note.setVisible(bool(collection))
        if collection:
            self.collection_note.setText(f"Збережено документів: {len(collection['document_ids'])} · {date_text(collection['finished_at'])}")
        if collection and collection.get("limit_reached"):
            self.collection_note.setText(self.collection_note.text()+f" Ліміт досягнуто: ще {len(collection.get('pending_urls', []))} посилань у черзі.")
        self.run_button.setText("Пошук триває…" if "run" in running else "Знайти конкурси")
        self.pull_button.setEnabled("pull" not in running)
        self.ollama_connection.setText("Ollama підключена" if state["ollama_status"] == "connected" else state["ollama_error"] or "Перевіряю Ollama…")
        llm = state["settings"]["llm"]
        self.current_model_label.setText("Агент: " + (llm["model"] or "модель ще не вибрана") + (" · Ollama" if llm["mode"] == "ollama" else " · " + PROVIDERS[llm["provider"]]["name"]))
        origin = {"none":"Ключ ще не додано.","session":"Ключ доступний до закриття застосунку.","environment":"Ключ отримано зі змінної середовища.","keyring":"Ключ збережено в системній в’язці ключів."}
        self.key_note.setText(origin[state["key_source"]])
        note = "Розклад працює, поки відкрито застосунок."
        if state["next_run"]:
            note += " Наступний запуск: " + date_text(state["next_run"])
        if state["schedule_error"]:
            note += " " + state["schedule_error"]
        self.schedule_note.setText(note)
        grants = [g for g in state["grants"] if g["funding_type"] == "grant"]
        opened = [g for g in grants if g["status"] in {"open","rolling"}]
        active = [g for g in grants if g["status"] != "closed"]
        due = sum(g["urgency"] in {"urgent", "soon"} for g in opened)
        enabled_sources = sum(source["enabled"] for source in state["sources"])
        self.stats.setText(f"Відкриті гранти: {len(opened)}   ·   Дедлайн до 14 днів: {due}   ·   Джерела: {enabled_sources}")
        self.overview_empty.setVisible(not active)
        self.recent_table.setVisible(bool(active))
        self.refresh_tables(state, active)
        for job in state["jobs"]:
            previous = self.seen_jobs.get(job["id"])
            if previous == "running" and job["state"] in {"failed","completed","cancelled"}:
                partial = isinstance(job.get("result"),dict) and job["result"].get("status") == "partial"
                self.show_notice(job["message"],job["state"] == "failed" or partial)
            self.seen_jobs[job["id"]] = job["state"]

    def refresh_tables(self,state,grants):
        for key, data, draw in (("models",state["local_models"],self.draw_models),("sources",state["sources"],self.draw_sources),("runs",state["runs"],self.draw_runs),("grants",state["grants"],lambda _: self.update_grants())):
            stamp = json.dumps(data,sort_keys=True,ensure_ascii=False)
            if self.last_tables.get(key) != stamp:
                draw(data)
                self.last_tables[key] = stamp
        self.recent_table.setRowCount(min(4,len(grants)))
        for r,g in enumerate(grants[:4]):
            for c,value in enumerate((g["title"],date_text(g.get("deadline_date")),opportunity_note(g))):
                put_item(self.recent_table,r,c,value,g["id"] if c == 0 else None)

    def draw_models(self,models):
        self.models_table.setRowCount(len(models))
        for r,model in enumerate(models):
            details = model.get("details",{})
            for c,value in enumerate((model["name"],details.get("parameter_size"),details.get("quantization_level"),f"{model.get('size',0)/1e9:.1f} GB")):
                put_item(self.models_table,r,c,value)
            use = button("Використовувати",lambda _=False,name=model["name"]: self.choose_model(name))
            use.setObjectName("useModel_" + model["name"])
            self.models_table.setCellWidget(r,4,use)

    def draw_sources(self,sources):
        self.source_table.setRowCount(len(sources))
        for r,source in enumerate(sources):
            put_item(self.source_table,r,0,source["name"],source["id"])
            put_item(self.source_table,r,1,source["url"])
            enabled = QCheckBox()
            enabled.setChecked(source["enabled"])
            enabled.toggled.connect(lambda value,s=source.copy(): self.engine.submit("save_source",{**s,"enabled":value}))
            self.source_table.setCellWidget(r,2,enabled)
            self.source_table.setCellWidget(r,3,button("Видалити",lambda _=False,sid=source["id"]: self.engine.submit("delete_source",{"id":sid})))

    def draw_runs(self,runs):
        self.history_table.setRowCount(len(runs))
        for r,run in enumerate(runs):
            values = (date_text(run["started_at"]),run["model"],RUN_STATUS[run["status"]],run["found"],f"{run['new']} / {run['updated']}")
            for c,value in enumerate(values):
                put_item(self.history_table,r,c,value,run["id"] if c == 0 else None)

    def update_grants(self,*_):
        if not self.state:
            return
        search = self.grant_search.text().casefold()
        status,funding = self.grant_filter.currentData(),self.funding_filter.currentData()
        grants = [g for g in self.state["grants"] if (status == "all" or (status == "active" and g["status"] != "closed") or g["status"] == status) and (funding == "all" or g["funding_type"] == funding) and search in (g["title"] + " " + g["organizer"] + " " + g["topic"]).casefold()]
        self.grant_table.setRowCount(len(grants))
        for r,g in enumerate(grants):
            values = (g["title"],g["organizer"],date_text(g.get("deadline_date")),opportunity_note(g),RELEVANCE[g["relevance"]],fit_label(g))
            for c,value in enumerate(values):
                item = put_item(self.grant_table,r,c,value,g["id"] if c == 0 else None)
                if c == 2 and g["urgency"] in {"urgent","soon"}:
                    item.setForeground(QColor("#b47750"))
        self.grants_count.setText(f"Показано: {len(grants)} · Усі знайдені записи: {len(self.state['grants'])}")

    def open_selected_grant(self):
        r = self.grant_table.currentRow()
        if r >= 0:
            self.open_grant(self.grant_table.item(r,0).data(Qt.ItemDataRole.UserRole))

    def open_grant(self,gid):
        g = next((g for g in self.state["grants"] if g["id"] == gid),None)
        if not g:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(g["title"])
        dialog.resize(680,650)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(25,25,25,25)
        layout.setSpacing(15)
        layout.addWidget(label(g["organizer"],"eyebrow"))
        layout.addWidget(label(g["title"],"title",True))
        detail = QPlainTextEdit()
        detail.setReadOnly(True)
        text = [g["analysis"],"",f"Тип: {FUNDING[g['funding_type']]}",f"Статус: {STATUS[g['status']]}",f"Оцінка: {RELEVANCE[g['relevance']]}",f"Фінансування: {g.get('amount') or 'Не вказано'}",f"Дедлайн: {g.get('deadline_date') or 'Не підтверджено'} {g.get('deadline_time') or ''} {g.get('deadline_timezone') or ''}",g["deadline_note"],"", "Хто може подаватися:",g["applicants"],"", "Фрагмент джерела:",g.get("evidence_excerpt") or "Цитата не підтверджена.","",*g.get("issues",[]),"", "Автоматичний аналіз. Перед поданням перевірте офіційні умови."]
        text += ["", "Відповідність профілю: " + fit_label(g), g.get("fit_reason", "Потрібен повторний аналіз."), "Профіль під час аналізу: " + json.dumps(g.get("applicant_profile", {}), ensure_ascii=False), "", "Підтвердження окремих полів (цитата не гарантує правильності тлумачення):"]
        for field, check in g.get("field_checks", {}).items():
            names = {"deadline":"Дедлайн", "amount":"Сума", "applicants":"Заявники", "ukraine_eligibility":"Доступність для України"}
            text += ["", names[field] + ": " + ("Є цитата" if check["status"] == "supported" else "Не підтверджено"), check.get("excerpt", ""), check.get("url", "")]
        detail.setPlainText("\n".join(text))
        layout.addWidget(detail,1)
        layout.addLayout(row(button("Закрити",dialog.accept),button("Відкрити джерело ↗",lambda: self.open_external(g["source_url"]),True)))
        dialog.exec()

    def open_external(self,url):
        target = QUrl(url)
        if target.scheme() in {"https","http"}:
            QDesktopServices.openUrl(target)

    def add_source(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Додати джерело")
        dialog.resize(520,210)
        form = QFormLayout(dialog)
        form.setContentsMargins(22,22,22,22)
        name,url = QLineEdit(),QLineEdit()
        name.setObjectName("sourceName")
        url.setObjectName("sourceURL")
        url.setPlaceholderText("https://…")
        error = label("","subtitle",True)
        controls = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        controls.button(QDialogButtonBox.StandardButton.Save).setText("Додати")
        controls.button(QDialogButtonBox.StandardButton.Cancel).setText("Скасувати")
        def save():
            try:
                source = Source(name=name.text(),url=url.text())
            except ValueError:
                error.setText("Вкажіть назву та коректний HTTP(S) URL сторінки.")
                return
            self.engine.submit("save_source",source.model_dump())
            dialog.accept()
        controls.accepted.connect(save)
        controls.rejected.connect(dialog.reject)
        form.addRow("Назва",name)
        form.addRow("Сторінка конкурсів",url)
        form.addRow(error)
        form.addRow(controls)
        dialog.exec()

    def open_selected_run(self):
        r = self.history_table.currentRow()
        if r >= 0:
            self.open_run(self.history_table.item(r,0).data(Qt.ItemDataRole.UserRole))

    def open_documents(self,documents):
        if not documents:
            self.show_notice("Спочатку виконайте збір сторінок.")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Документи, зібрані кодом")
        dialog.resize(850,650)
        layout = QVBoxLayout(dialog)
        choices = QComboBox()
        choices.addItems([d["source"] + " · " + d["url"] for d in documents])
        info = label("","subtitle",True)
        text = QPlainTextEdit()
        text.setReadOnly(True)
        def show(index):
            doc = documents[index]
            info.setText(f"Завантажено: {date_text(doc['fetched_at'])} · {len(doc['text'])} символів. LLM не брала участі у зборі.")
            text.setPlainText(doc["text"])
        choices.currentIndexChanged.connect(show)
        layout.addWidget(choices)
        layout.addWidget(info)
        layout.addWidget(text,1)
        layout.addWidget(button("Закрити",dialog.accept))
        show(0)
        dialog.exec()

    def open_run(self,rid):
        run = next((r for r in self.state["runs"] if r["id"] == rid),None)
        if not run:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Перевірка від " + date_text(run["started_at"]))
        dialog.resize(720,550)
        layout = QVBoxLayout(dialog)
        details = QPlainTextEdit()
        details.setReadOnly(True)
        lines = [run["model"],RUN_STATUS[run["status"]],f"Зібрано документів: {run.get('pages_collected','—')}. Успішно проаналізовано: {run['pages_checked']}. Карток: {run['found']}.",
                 "Режим: " + ("повторна обробка збереженого" if run.get("used_saved_documents") else "збір кодом і аналіз LLM"),
                 f"Токени, включно з невдалими генераціями: {run['input_tokens']} вхідних / {run['output_tokens']} вихідних.","","Покриття:"]
        for page in run["pages"]:
            limits = page.get("generation_limits", [])
            budget = f" · ліміт: {' / '.join(map(str, limits))}" if limits else ""
            lines.append(page["status"] + ": " + page["url"] + budget)
        lines += ["","Помилки:"] + [e["source"] + ": " + e["message"] for e in run["errors"]]
        lines += [f"Частин для LLM: {run.get('analysis_units', '—')}"]
        if run.get("collection_limit_reached") or run.get("analysis_limit_reached") or run.get("context_truncated"):
            lines += ["Покриття обмежене лімітом сторінок або частин. Збільшіть ліміт чи додайте конкретні сторінки конкурсів."]
        details.setPlainText("\n".join(lines))
        layout.addWidget(details)
        layout.addLayout(row(button("Закрити",dialog.accept),button("Зберегти звіт…",lambda: self.export_run(rid),True)))
        dialog.exec()

    def export_selected_run(self):
        r = self.history_table.currentRow()
        if r < 0:
            self.show_notice("Виберіть запуск в історії.")
            return
        self.export_run(self.history_table.item(r,0).data(Qt.ItemDataRole.UserRole))

    def export_run(self,rid):
        self.run_export_id = rid
        self.engine.submit("report",{"id":rid})

    def closeEvent(self,event):
        self.timer.stop()
        self.engine.stop()
        event.accept()


def main():
    parser = argparse.ArgumentParser(description="Grant Scout — настільний агент пошуку грантів")
    parser.add_argument("--smoke-test",metavar="DIRECTORY",help=argparse.SUPPRESS)
    args = parser.parse_args()
    directory = data_directory()
    directory.mkdir(parents=True,exist_ok=True)
    logging.basicConfig(filename=directory / "grant-scout.log",level=logging.WARNING,format="%(asctime)s %(levelname)s %(message)s")
    app = QApplication(sys.argv[:1])
    app.setApplicationName("Grant Scout")
    app.setApplicationVersion("0.1.0")
    app.setOrganizationName("Grant Scout")
    app.setStyle("Fusion")
    app.setStyleSheet((ASSETS / "theme.qss").read_text(encoding="utf-8"))
    app.setWindowIcon(QIcon(str(ASSETS / "icon.svg")))
    instance_lock = QLockFile(str(directory / "instance.lock"))
    if not instance_lock.tryLock(0):
        QMessageBox.information(None,"Grant Scout","Застосунок уже запущено. Відкрийте його на панелі Dock або панелі завдань.")
        return 0
    window = MainWindow(Store(directory))
    window.show()
    if args.smoke_test:
        output = Path(args.smoke_test)
        output.mkdir(parents=True,exist_ok=True)
        attempts = [0]
        timer = QTimer()
        def check_ui():
            attempts[0] += 1
            if window.initialized and window.state["ollama_status"] != "unknown":
                window.navigate(0)
                window.grab().save(str(output / "native-overview.png"))
                window.navigate(3)
                QApplication.processEvents()
                window.grab().save(str(output / "native-models.png"))
                (output / "desktop-smoke.json").write_text(json.dumps({"native_widgets":True,"collect_button":window.findChild(QPushButton,"collectPages") is not None,"analyze_saved_button":window.findChild(QPushButton,"analyzeSaved") is not None,"thinking_control":window.findChild(QComboBox,"thinkingMode") is not None,"applicant_profile_controls":window.findChild(QLineEdit,"applicantCountry") is not None,"default_status_filter":window.grant_filter.currentData(),"window_title":window.windowTitle(),"sources":len(window.state["sources"]),"ollama_status":window.state["ollama_status"],"model_rows":window.models_table.rowCount(),"platform":sys.platform},indent=2))
                window.navigate(2)
                window.pages.currentWidget().ensureWidgetVisible(window.applicant_country)
                QApplication.processEvents()
                window.grab().save(str(output / "native-profile.png"))
                window.navigate(1)
                QApplication.processEvents()
                window.grab().save(str(output / "native-grants.png"))
                timer.stop()
                window.close()
                app.quit()
            elif attempts[0] > 100:
                timer.stop()
                window.close()
                app.exit(1)
        timer.timeout.connect(check_ui)
        timer.start(200)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
