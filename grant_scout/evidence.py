"""Provider-independent checks of literal evidence, never site-specific parsers."""
import hashlib
import json
import re


def normalized(value):
    return " ".join(str(value).casefold().replace("’", "'").split())


def profile_id(search):
    payload = {"description": search.profile, "applicant": search.applicant.model_dump()}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def check_fields(data, text, facts, search=None, evidence_documents=None):
    quotes = data.get("field_evidence", {})
    if facts.get("deadline_date"):
        quotes["deadline"] = facts["excerpt"]
    checked = {}
    for field in ("deadline", "amount", "applicants", "ukraine_eligibility"):
        quote = quotes.get(field, "").strip()
        origin = next((d for d in (evidence_documents or [{"text":text,"url":data["fetched_url"]}]) if len(normalized(quote)) >= 12 and normalized(quote) in normalized(d["text"])), None)
        literal = origin is not None
        supported = literal
        if field == "deadline":
            # Reuse the date check from the caller; this is only the provenance check.
            supported = literal and bool(data.get("deadline_date"))
        elif field == "amount":
            numbers = re.findall(r"\d+(?:[.,]\d+)?", str(data.get("amount") or ""))
            budget_only = bool(re.search(r"total budget|overall budget|загальн.{0,12}бюджет", quote, re.I)) and not re.search(r"per (?:project|applicant|beneficiary)|на (?:один )?про[єе]кт|each (?:project|grant)", quote, re.I)
            supported = literal and bool(numbers) and all(re.sub(r"[.,]", "", n) in {re.sub(r"[.,]", "", v) for v in re.findall(r"\d+(?:[.,]\d+)*", quote)} for n in numbers) and not budget_only
            if data.get("amount") and not supported:
                data["amount"] = None
                data["issues"].append("Суму не підтверджено окремою цитатою; її відкинуто.")
        elif field == "applicants":
            if not supported:
                data["applicants"] = "Умови участі не підтверджено. Перевірте детальну сторінку конкурсу."
        else:
            # A general country list or absence of a ban does not establish Ukraine eligibility.
            supported = literal and bool(re.search(r"ukrain|україн", quote, re.I)) and data.get(field) in {"yes", "no"}
            if not supported:
                data[field] = "unknown"
        checked[field] = {"status": "supported" if supported else "unconfirmed", "excerpt": quote if literal else "", "url": origin["url"] if origin else data["fetched_url"]}
    data["field_evidence"] = {k: v["excerpt"] for k, v in checked.items()}
    data["field_checks"] = checked
    if checked["deadline"]["status"] != "supported":
        if data.get("deadline_date"):
            data["issues"].append("Дедлайн не має окремого підтвердження; дату відкинуто.")
        data.update(deadline_date=None, deadline_time=None, deadline_timezone=None)
        if data["status"] not in {"closed", "upcoming"}:
            data["status"] = "unknown"
    if checked["applicants"]["status"] != "supported":
        data.update(applicant_fit="unknown", fit_reason="Умови участі для профілю не підтверджено.")
    elif data.get("ukraine_eligibility") == "no" and search and re.search(r"україн|ukrain", search.applicant.country, re.I):
        data.update(applicant_fit="ineligible", fit_reason="Джерело вказує обмеження для заявників з України; перевірте формулювання умов.")
    elif search:
        quote = checked["applicants"]["excerpt"]
        requires_entity = bool(re.search(r"(?:only|must be|restricted to).{0,45}(?:registered|legal entit|companies)|лише.{0,35}юридичн|тільки.{0,35}юридичн", quote, re.I))
        if requires_entity and search.applicant.legal_entity != "yes":
            data.update(applicant_fit="ineligible" if search.applicant.legal_entity == "no" else "conditional", fit_reason="Потрібна зареєстрована юридична особа; у профілі її наявність " + ("заперечено." if search.applicant.legal_entity == "no" else "не вказана."))
        elif data.get("applicant_fit") == "eligible" and data.get("ukraine_eligibility") != "yes" and re.search(r"україн|ukrain", search.applicant.country, re.I):
            data.update(applicant_fit="conditional", fit_reason="Тип заявника може підходити, але доступність для України не підтверджено.")
    if data.get("applicant_fit") == "ineligible":
        data["relevance"] = "not_relevant"
    elif data.get("applicant_fit") in {"conditional", "unknown"} and data.get("relevance") == "interesting":
        data["relevance"] = "conditional"
    status_text = data.get("evidence_excerpt", "")
    if not facts.get("status") and not facts.get("deadline_date"):
        patterns = {"closed": r"closed|закрит|завершено|завершився|завершилася", "open": r"applications (?:are )?open|call status:\s*open|прийом.{0,25}відкрит|відкрито.{0,25}(?:набір|прийом)", "rolling": r"rolling|постійний прийом", "upcoming": r"upcoming|opens? (?:on|in)|незабаром|очікується"}
        if data.get("status") in patterns and not re.search(patterns[data["status"]], status_text, re.I):
            data["status"] = "unknown"
            data["issues"].append("Статус прийому не підтверджено явною вказівкою в цитаті.")
    if search:
        data["profile_id"] = profile_id(search)
        data["applicant_profile"] = search.applicant.model_dump()
    return data


def checked_analysis(data):
    """Use checked fields for the visible summary; retain free model prose for audit."""
    data['model_analysis'] = data.get('analysis', '')
    topic = {'interesting':'Тематично цікаво', 'conditional':'Умовно цікаво', 'not_relevant':'Не відповідає профілю', 'unknown':'Тематична відповідність потребує перевірки'}[data['relevance']]
    state = {'open':'прийом відкритий', 'rolling':'постійний прийом', 'upcoming':'очікується відкриття', 'closed':'прийом завершено', 'unknown':'статус прийому не підтверджено'}[data['status']]
    facts = [f"{topic}; {state}."]
    if data.get('deadline_date'):
        suffix = f" (залишилося {data['days_left']} дн.)" if data.get('days_left') is not None and data['days_left'] >= 0 else ''
        facts.append(f"Підтверджений дедлайн: {data['deadline_date']}{suffix}.")
    fit = {'eligible':'Профіль може підходити за автоматичною оцінкою; перевірте офіційні умови.', 'conditional':'Для участі є додаткові або непідтверджені умови.', 'ineligible':'Профіль не відповідає виявленим умовам участі.', 'unknown':'Право заявника на участь не підтверджено.'}[data.get('applicant_fit','unknown')]
    facts.append(fit)
    data['analysis'] = ' '.join(facts)
    return data
