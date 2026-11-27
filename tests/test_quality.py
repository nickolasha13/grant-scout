import json
from pathlib import Path
from datetime import datetime,timezone

import httpx
import pytest

from grant_scout import agent,collector
from grant_scout.evidence import profile_id
from grant_scout.evaluate import score
from grant_scout.models import FieldEvidence,GrantExtraction,Settings,Source,opportunity_key
from grant_scout.storage import Store


async def test_link_details_get_budget_and_keep_provenance(tmp_path):
    store=Store(tmp_path)
    for s in store.sources(): store.delete_source(s['id'])
    for n in range(4): store.save_source(Source(name=f'Unseen source {n}',url=f'https://unseen.example/catalogue/{n}'))
    seen=[]
    async def fetch(url):
        seen.append(url)
        return 'Application requirements for software researchers. '*8,url,([f'https://unseen.example/opportunity/{url[-1]}'] if '/catalogue/' in url else [])
    settings=Settings();settings.search.max_pages=5
    result=await collector.collect_pages(store,settings,{'id':'budget'},fetcher=fetch)
    assert seen[3] == 'https://unseen.example/catalogue/3'
    assert '/opportunity/' in seen[4]
    detail=store.document(result['document_ids'][-1])
    assert detail['parent_url']==seen[0] and detail['depth']==1
    assert result['limit_reached'] and result['pending_urls']
    assert len(seen)==5


async def test_unseen_html_links_rank_calls_above_footer(monkeypatch):
    html='<main><h1>New research opportunities</h1><p>'+('Public academic funding. '*15)+'</p><a href="/privacy">Privacy</a><a href="/funding/quantum-2027">Read requirements</a><a href="/call/software">Apply for software research</a></main>'
    async def allow(_): pass
    monkeypatch.setattr(collector,'public_url',allow)
    monkeypatch.setattr(collector,'client',lambda **kw:httpx.AsyncClient(transport=httpx.MockTransport(lambda _:httpx.Response(200,text=html,headers={'content-type':'text/html'})),**kw))
    text,url,links=await collector.fetch_page('https://unseen.example/catalogue')
    assert 'New research opportunities' in text
    assert 'https://unseen.example/funding/quantum-2027' in links
    assert all('privacy' not in link for link in links)


def verified(item,text,settings=None):
    return agent.verify_extraction(item,text,'https://unseen.example/research',[],'test',settings.search if settings else None)


def test_independent_quotes_remove_fabricated_amount_and_eligibility():
    text='Independent Software Fund. Applications open. Support for open source tools.'
    item=GrantExtraction(title='Independent Software Fund',amount='EUR 50000',applicants='Students from Ukraine',ukraine_eligibility='yes',applicant_fit='eligible',relevance='interesting',evidence_excerpt=text,field_evidence=FieldEvidence(amount='Invented budget EUR 50000',applicants='Invented eligibility for students',ukraine_eligibility='Applicants from Ukraine are eligible.'))
    g=verified(item,text,Settings())
    assert g['amount'] is None and g['ukraine_eligibility']=='unknown'
    assert g['applicant_fit']=='unknown' and g['relevance']=='conditional'
    assert all(c['status']=='unconfirmed' for c in g['field_checks'].values())


def test_separate_deadline_quote_works_when_general_quote_has_no_date():
    text='Fund for Secure Code. Supports security researchers.\nSubmit by 03.11.2026.'
    item=GrantExtraction(title='Fund for Secure Code',deadline_date='2026-11-03',evidence_excerpt='Fund for Secure Code. Supports security researchers.',field_evidence=FieldEvidence(deadline='Submit by 03.11.2026.'))
    g=verified(item,text)
    assert g['deadline_date']=='2026-11-03'
    assert g['field_checks']['deadline']['status']=='supported'
    assert g['field_checks']['deadline']['url']=='https://unseen.example/research'


def test_budget_is_not_award_and_legal_entity_changes_fit():
    text='Secure Systems Call. Only registered legal entities may apply. Total budget EUR 1000000.'
    item=GrantExtraction(title='Secure Systems Call',amount='EUR 1000000',applicants='Registered entities',applicant_fit='eligible',evidence_excerpt=text,field_evidence=FieldEvidence(amount='Total budget EUR 1000000.',applicants='Only registered legal entities may apply.'))
    settings=Settings();settings.search.applicant.legal_entity='no'
    g=verified(item,text,settings)
    assert g['amount'] is None
    assert g['applicant_fit']=='ineligible' and g['relevance']=='not_relevant'
    assert g['profile_id']==profile_id(settings.search)
    settings.search.applicant.legal_entity='unknown'
    assert verified(item,text,settings)['applicant_fit']=='conditional'


def test_country_permission_needs_country_quote_and_is_separate_from_topic():
    text='Code Research Grant. Students and individuals may apply. Applicants from Ukraine are eligible. EUR 5000 per project.'
    item=GrantExtraction(title='Code Research Grant',amount='EUR 5000',applicants='Students and individuals',ukraine_eligibility='yes',applicant_fit='eligible',relevance='interesting',evidence_excerpt=text,field_evidence=FieldEvidence(amount='EUR 5000 per project.',applicants='Students and individuals may apply.',ukraine_eligibility='Applicants from Ukraine are eligible.'))
    g=verified(item,text,Settings())
    assert g['amount']=='EUR 5000' and g['applicant_fit']=='eligible'
    assert all(g['field_checks'][k]['status']=='supported' for k in ['amount','applicants','ukraine_eligibility'])


def test_news_publication_does_not_prove_deadline_or_closed_status():
    text='Software Innovation Grant announced on 2025-01-01. Funding for software.'
    item=GrantExtraction(title='Software Innovation Grant',status='closed',deadline_date='2025-01-01',evidence_excerpt=text)
    g=verified(item,text)
    assert g['deadline_date'] is None and g['status']=='unknown'


def test_actual_gold_has_24_grounded_annotations_and_scoring_detects_errors():
    gold=json.loads(Path('evaluation/gold.json').read_text())
    assert len(gold['cases'])==24
    docs={d['url']:d['text'] for d in gold['documents']}
    assert all(any(t.casefold() in docs[c['url']].casefold() for t in [c['title'],*c['aliases']]) for c in gold['cases'])
    c=gold['cases'][0]
    prediction={'title':c['title'],'fetched_url':c['url'],**c['expected'],'deadline_date':'2026-11-04'}
    m=score(gold,{'grants':[prediction]})
    assert m['found']==1 and m['missed']==23
    assert m['fields']['deadline_date']['correct']==0
    assert m['rows'][0]['errors']==['deadline_date']


def test_archive_is_sorted_last_even_if_just_checked():
    cards=[{'title':'Archived','status':'closed','deadline_date':'2020-01-01'},{'title':'Later','status':'open','deadline_date':'2027-01-01'},{'title':'Soon','status':'open','deadline_date':'2026-11-03'},{'title':'Upcoming','status':'upcoming'}]
    assert [g['title'] for g in sorted(cards,key=opportunity_key)]==['Soon','Later','Upcoming','Archived']


def test_evaluation_date_never_replaces_application_cutoff():
    text='Research Resilience Call\nПрийом заявок завершено\n01.03.2026, 23:59\nОцінювання проєктів\nдо 15.07.2026\nВизначення переможців\nдо 15.07.2026'
    facts=agent.source_facts(text,'Research Resilience Call')
    assert facts['deadline_date']=='2026-03-01'
    assert facts['deadline_time']=='23:59:00'


def test_adjacent_previous_call_deadline_cannot_leak_into_next_title():
    text='Previous Call\nDeadline: 2026-11-02\nNext Research Call\nDeadline: 2026-12-03'
    assert agent.source_facts(text,'Next Research Call')['deadline_date']=='2026-12-03'


def test_dense_catalogue_is_chunked_without_losing_calls():
    text=''.join(f'{n} Research Call\nПрийом заявок завершено\n01.03.2026\nОцінювання проєктів\n15.07.2026\n' for n in range(10))
    chunks=agent.analysis_chunks(text)
    assert len(chunks)==5
    assert ''.join(chunks)==text
    assert all(c.count('Research Call')==2 for c in chunks)
    assert collector.canonical_url('https://unseen.example/grants/index.html')==collector.canonical_url('https://unseen.example/grants/')


async def test_related_requirements_are_analyzed_with_call_and_keep_field_url(tmp_path,monkeypatch):
    from grant_scout.models import ExtractionBatch
    store=Store(tmp_path);settings=Settings();settings.llm.model='fixture'
    settings.search.applicant.legal_entity='no'
    root={'url':'https://unseen.example/call','text':'Secure Code Call. Deadline: November 3rd 2026.','links':['https://unseen.example/call/eligibility'],'fetched_at':'2026-10-29T00:00:00+00:00'}
    child={'url':root['links'][0],'parent_url':root['url'],'text':'Only registered legal entities may apply. Applicants from Ukraine are eligible.','links':[],'fetched_at':root['fetched_at']}
    ids=[store.save_document({**d,'source':'Unseen Foundation'}) for d in [root,child]]
    store.save_collection({'id':'fixture','document_ids':ids,'errors':[],'status':'completed'})
    calls=[]
    async def complete(*args):
        calls.append(args)
        assert child['text'] in args[3]
        item=GrantExtraction(title='Secure Code Call',applicants='Registered legal entities',applicant_fit='eligible',evidence_excerpt=root['text'],field_evidence=FieldEvidence(applicants='Only registered legal entities may apply.'))
        return ExtractionBatch(items=[item]),{}
    monkeypatch.setattr(agent,'complete_json',complete)
    run=await agent.run_agent(store,settings,'',{'id':'related'},collection_id='fixture')
    assert len(calls)==1 and run['pages_collected']==2 and run['pages_checked']==1
    g=run['grants'][0]
    assert g['deadline_date']=='2026-11-03'
    assert g['applicant_fit']=='ineligible'
    assert g['field_checks']['applicants']['url']==child['url']


def test_day_first_english_cutoffs_and_unrelated_evaluation_dates():
    text='Hardware Call 2026\nDeadline dates\n7 Jan 2026, 00:00 / 4 Mar 2026, 00:00 / 4 Nov 2026, 00:00 (CET)\nFunding programme\nResearch Programme'
    facts=agent.source_facts(text,'Hardware Call 2026')
    assert facts['deadline_date']=='2026-11-04'
    assert facts['deadline_time']=='00:00:00'
    assert facts['deadline_timezone']=='Europe/Brussels'


def test_amount_digits_must_match_whole_numbers():
    text='Small Code Fund. EUR 50000 per project.'
    g=verified(GrantExtraction(title='Small Code Fund',amount='EUR 50',evidence_excerpt=text,field_evidence=FieldEvidence(amount='EUR 50000 per project.')),text)
    assert g['amount'] is None


async def test_ollama_schema_requires_individual_evidence_fields(monkeypatch):
    from grant_scout import llm
    from grant_scout.models import ExtractionBatch,LLMSettings
    payloads=[]
    def handler(request):
        if request.url.path=='/api/show': return httpx.Response(200,json={})
        payloads.append(json.loads(request.content))
        return httpx.Response(200,json={'message':{'content':'{"items":[]}'}})
    monkeypatch.setattr(llm,'client',lambda **kw:httpx.AsyncClient(transport=httpx.MockTransport(handler),**kw))
    await llm.complete_json(LLMSettings(model='fixture'),'','test','test',ExtractionBatch)
    schema=payloads[0]['format']
    assert 'field_evidence' in schema['$defs']['GrantExtraction']['required']
    assert set(schema['$defs']['FieldEvidence']['required'])=={'deadline','amount','applicants','ukraine_eligibility'}


def test_unverified_model_prose_does_not_become_visible_summary():
    text='Secure Code Call. Applications open. Supports research.'
    item=GrantExtraction(title='Secure Code Call',analysis='Guaranteed funding for all Ukrainians. Rolling forever.',evidence_excerpt=text)
    g=verified(item,text,Settings())
    assert 'Guaranteed' not in g['analysis'] and 'Rolling' not in g['analysis']
    assert 'не підтверджено' in g['analysis']
    assert g['model_analysis']==item.analysis


def test_funding_catalogue_sort_label_does_not_supply_a_deadline():
    title = "Strengthening cybersecurity capacities of European SMEs"
    text = (
        f"Grant\n14 January 2027\n{title}\nSupport for SMEs.\n"
        "Filters\nMost recent Deadline Title (A-Z)\nSort\n"
        "Grant\n11 December 2025\nLocal Digital Twins\nFunding for pilots."
    )
    evidence = FieldEvidence(deadline=f"14 January 2027\n{title}")
    item = GrantExtraction(title=title, deadline_date="2027-01-14", field_evidence=evidence)
    assert 'deadline_date' not in agent.source_facts(text, title)
    assert verified(item, text)['deadline_date'] == '2027-01-14'
