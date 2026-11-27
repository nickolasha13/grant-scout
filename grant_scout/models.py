from datetime import date, datetime, time, timezone
from typing import Literal
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def http_url(value: str) -> str:
    value = value.strip().rstrip("/")
    u = urlsplit(value)
    if u.scheme not in {"http", "https"} or not u.hostname or u.username or u.password:
        raise ValueError("Вкажіть HTTP(S) URL без логіна й пароля.")
    if u.query or u.fragment:
        raise ValueError("Вкажіть URL без query-параметрів і фрагмента.")
    return value


PROVIDERS = {
    "zai": {"name": "Z.ai", "base_url": "https://api.z.ai/api/paas/v4", "env": "ZAI_API_KEY", "models": ["glm-5.3-flash", "glm-5.3"]},
    "deepseek": {"name": "DeepSeek", "base_url": "https://api.deepseek.com", "env": "DEEPSEEK_API_KEY", "models": ["deepseek-flash"]},
    "gemini": {"name": "Google Gemini", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai", "env": "GEMINI_API_KEY", "models": ["gemini-3.8-flash", "gemini-3.5-flash-lite"]},
    "anthropic": {"name": "Anthropic", "base_url": "https://api.anthropic.com/v1", "env": "ANTHROPIC_API_KEY", "models": ["claude-haiku-5-5", "claude-sonnet-5-5"]},
    "openai": {"name": "OpenAI", "base_url": "https://api.openai.com/v1", "env": "OPENAI_API_KEY", "models": ["gpt-6-luna", "gpt-6.1-terra", "gpt-6.1-sol"]},
    "compatible": {"name": "Сумісний API / LM Studio", "base_url": "http://127.0.0.1:1234/v1", "env": "LLM_API_KEY", "models": []},
}


class LLMSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["ollama", "api"] = "ollama"
    model: str = Field(default="", max_length=200)
    ollama_url: str = "http://127.0.0.1:11434"
    provider: Literal["zai", "deepseek", "gemini", "anthropic", "openai", "compatible"] = "zai"
    base_url: str = PROVIDERS["zai"]["base_url"]
    api_key_env: str = "ZAI_API_KEY"
    max_output_tokens: int = Field(default=4096, ge=128, le=32768)
    context_tokens: int = Field(default=16384, ge=4096, le=131072)
    timeout_seconds: int = Field(default=180, ge=10, le=900)
    ollama_thinking: Literal["auto", "off", "on"] = "auto"
    ollama_output_auto: bool = True

    @model_validator(mode="before")
    @classmethod
    def preserve_custom_output_limit(cls, value):
        if isinstance(value, dict) and "ollama_output_auto" not in value:
            limit = value.get("max_output_tokens", 4096)
            if str(limit) != "4096":
                return {**value, "ollama_output_auto": False}
        return value

    _urls = field_validator("ollama_url", "base_url")(http_url)

    @field_validator("api_key_env")
    @classmethod
    def env_name(cls, value: str):
        import re
        if value and not re.fullmatch(r"[A-Z_][A-Z_0-9]*", value):
            raise ValueError("Назва змінної: великі латинські літери, цифри й підкреслення.")
        return value


class ApplicantProfile(BaseModel):
    country: str = Field(default="Україна", min_length=2, max_length=100)
    applicant_type: Literal["student", "individual", "team", "company", "nonprofit", "university", "unknown"] = "student"
    legal_entity: Literal["yes", "no", "unknown"] = "unknown"
    stage: str = Field(default="Не вказано", max_length=300)


class SearchSettings(BaseModel):
    profile: str = Field(default="Розробники, студенти, дослідницькі команди та ІТ-стартапи з України. Програмна інженерія, якість ПЗ, кібербезпека, ШІ та відкриті технології.", min_length=5, max_length=4000)
    applicant: ApplicantProfile = Field(default_factory=ApplicantProfile)
    max_pages: int = Field(default=24, ge=1, le=40)
    follow_links: bool = True


class ScheduleSettings(BaseModel):
    enabled: bool = False
    interval_hours: Literal[24, 168] = 168


class Settings(BaseModel):
    llm: LLMSettings = Field(default_factory=LLMSettings)
    search: SearchSettings = Field(default_factory=SearchSettings)
    schedule: ScheduleSettings = Field(default_factory=ScheduleSettings)


class SettingsSave(BaseModel):
    settings: Settings
    api_key: str | None = Field(default=None, max_length=4096)
    secret_action: Literal["keep", "session", "keyring", "clear"] = "keep"


class Source(BaseModel):
    id: str = Field(default="", max_length=80)
    name: str = Field(min_length=2, max_length=150)
    url: str
    enabled: bool = True

    @field_validator("url")
    @classmethod
    def valid_url(cls, value: str):
        u = urlsplit(value.strip())
        if u.scheme not in {"http", "https"} or not u.hostname or u.username or u.password:
            raise ValueError("Потрібен HTTP(S) URL без облікових даних.")
        return urlunsplit((u.scheme, u.netloc, u.path or "/", u.query, ""))


SEED_SOURCES = [
    ("nlnet-restack", "NLnet · Restack", "https://nlnet.nl/restack/"),
    ("nlnet-codesupply", "NLnet · CodeSupply", "https://nlnet.nl/codesupply/"),
    ("usf-edge", "УФС · Startup EDGE", "https://usf.com.ua/programs/startup-edge"),
    ("ngi", "NGI · Open Calls", "https://ngi.eu/opencalls"),
    ("usf-news", "УФС · Новини", "https://usf.com.ua/news/"),
    ("nrfu", "НФДУ · Конкурси", "https://nrfu.org.ua/category/contests-posts/"),
    ("eic", "EIC · Funding opportunities", "https://eic.ec.europa.eu/eic-funding-opportunities_en"),
    ("eu-digital", "ЄС · Digital funding", "https://digital-strategy.ec.europa.eu/en/activities/funding-digital"),
]


# Funding pages selected from the lecturer's 2023 directory. See sources.md.
DIRECTORY_SOURCES = [
    ("directory-digital-skills", "ЄС · Digital Skills and Jobs", "https://digital-skills-jobs.europa.eu/en/initiatives/funding"),
    ("directory-gurt", "ГУРТ · Гранти", "https://gurt.org.ua/news/grants/"),
    ("directory-prostir", "Громадський Простір · Конкурси", "https://www.prostir.ua/category/grants/"),
    ("directory-dfg", "DFG · Конкурси", "https://www.dfg.de/en/research-funding/funding-opportunities/calls-for-proposals"),
    ("directory-ncn", "NCN · Календар конкурсів", "https://www.ncn.gov.pl/en/finansowanie-nauki/konkursy/harmonogram"),
    ("directory-nsf-cise", "NSF · Computer and Information Science", "https://www.nsf.gov/cise"),
    ("directory-uk-grants", "GOV.UK · Find a grant", "https://www.find-government-grants.service.gov.uk/grants"),
]


class FieldEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    deadline: str = Field(default="", max_length=600)
    amount: str = Field(default="", max_length=600)
    applicants: str = Field(default="", max_length=600)
    ukraine_eligibility: str = Field(default="", max_length=600)


class GrantExtraction(BaseModel):
    """Untrusted model output. Rules and source URLs are verified after parsing."""
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=3, max_length=300)
    organizer: str = Field(default="Не вказано", max_length=200)
    round: str | None = Field(default=None, max_length=150)
    funding_type: Literal["grant", "investment", "credits", "training", "procurement", "prize", "unknown"] = "unknown"
    amount: str | None = Field(default=None, max_length=200)
    applicants: str = Field(default="Потрібна перевірка", max_length=1200)
    ukraine_eligibility: Literal["yes", "no", "unknown"] = "unknown"
    topic: str = Field(default="", max_length=800)
    status: Literal["open", "upcoming", "closed", "rolling", "unknown"] = "unknown"
    deadline_date: date | None = None
    deadline_time: time | None = None
    deadline_timezone: str | None = None
    relevance: Literal["interesting", "conditional", "not_relevant", "unknown"] = "unknown"
    analysis: str = Field(default="Потрібна перевірка умов.", max_length=1600)
    source_url: str = ""
    evidence_excerpt: str = Field(default="", max_length=600)
    field_evidence: FieldEvidence = Field(default_factory=FieldEvidence)
    applicant_fit: Literal["eligible", "ineligible", "conditional", "unknown"] = "unknown"
    fit_reason: str = Field(default="Умови участі для профілю не підтверджено.", max_length=800)

    @field_validator("deadline_timezone")
    @classmethod
    def valid_timezone(cls, value):
        if value:
            aliases = {"CET": "Europe/Brussels", "CEST": "Europe/Brussels", "EET": "Europe/Kyiv", "EEST": "Europe/Kyiv"}
            value = aliases.get(value, value)
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise ValueError("Часовий пояс має бути IANA, наприклад Europe/Kyiv.") from exc
        return value

    @model_validator(mode="after")
    def date_required(self):
        if not self.deadline_date:
            self.deadline_time = None
            self.deadline_timezone = None
        return self


class ExtractionBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[GrantExtraction] = Field(max_length=12)


def deadline_state(grant: dict, now: datetime | None = None) -> dict:
    """Clock-dependent flags are computed, never trusted to the language model."""
    now = now or datetime.now(timezone.utc)
    result = {**grant, "urgency": "unknown", "days_left": None, "deadline_note": "Дедлайн не підтверджено"}
    if not grant.get("deadline_date"):
        return result
    d = date.fromisoformat(str(grant["deadline_date"]))
    tz = ZoneInfo(grant.get("deadline_timezone") or "Europe/Kyiv")
    days = (d - now.astimezone(tz).date()).days
    past = days < 0
    precise_remaining = None
    if grant.get("deadline_time") and grant.get("deadline_timezone"):
        stamp = datetime.combine(d, time.fromisoformat(str(grant["deadline_time"])), tz)
        past = stamp <= now
        precise_remaining = (stamp - now).total_seconds() / 86400
        result["deadline_note"] = "Дата і час із джерела"
    else:
        result["deadline_note"] = "Час або часовий пояс не вказаний; календарна різниця"
        if days == 0:
            result["status"] = "unknown"
            result["deadline_note"] = "Дедлайн сьогодні; час закриття не підтверджений"
    result["days_left"] = days
    if past:
        result.update(status="closed", urgency="closed")
    elif (precise_remaining if precise_remaining is not None else days) <= 7:
        result["urgency"] = "urgent"
    elif (precise_remaining if precise_remaining is not None else days) <= 14:
        result["urgency"] = "soon"
    else:
        result["urgency"] = "later"
    return result


def opportunity_key(grant):
    """Active calls first, then announcements/unknown; archives last."""
    order = {"open": 0, "rolling": 0, "upcoming": 1, "unknown": 2, "closed": 3}
    return (order.get(grant.get("status"), 2), grant.get("deadline_date") or "9999-12-31", grant.get("title", "").casefold())


def opportunity_note(grant):
    if grant.get("status") == "closed":
        return "Архів · прийом завершено"
    if grant.get("status") == "upcoming":
        return "Очікується відкриття"
    if grant.get("urgency") in {"urgent", "soon"} and grant.get("status") in {"open", "rolling"}:
        return f"Дедлайн наближається · {grant['days_left']} дн."
    if grant.get("status") in {"open", "rolling"}:
        return "Прийом відкритий"
    return "Статус прийому не підтверджено"
