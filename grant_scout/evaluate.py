"""Reproducible, opt-in LLM evaluation against hand-labelled source snapshots.

python -m grant_scout.evaluate --run --model qwen3.5:4b
python -m grant_scout.evaluate --predictions path/to/run.json
"""
import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import tempfile
import time
from unittest.mock import patch

from . import agent, models
from .storage import Store, utcnow
from .models import Settings
from .llm import require_key
from .storage import Secrets


def name_key(value):
    return re.sub(r"[^\w]+", "", value.casefold().replace('’', "'")).replace("проекти", "проєкти")


def matches(card, case):
    if card.get("fetched_url") != case["url"]:
        return False
    name = name_key(card["title"])
    return any(name_key(alias) in name for alias in [case["title"], *case["aliases"]])


def score(gold, predictions):
    cards = predictions.get("grants", predictions.get("cards", []))
    used, rows, errors = set(), [], Counter()
    correct, checked = Counter(), Counter()
    for case in gold["cases"]:
        match = next((i for i, card in enumerate(cards) if i not in used and matches(card, case)), None)
        if match is None:
            rows.append({"id":case["id"],"title":case["title"],"found":False,"errors":["missed"]})
            continue
        used.add(match)
        card = cards[match]
        wrong = []
        for field, expected in case["expected"].items():
            checked[field] += 1
            if card.get(field) == expected:
                correct[field] += 1
            else:
                wrong.append(field)
                errors[field] += 1
        rows.append({"id":case["id"],"title":case["title"],"found":True,"errors":wrong})
    exhaustive = {d['url'] for d in gold['documents'] if d['exhaustive']}
    extras = [c['title'] for i,c in enumerate(cards) if i not in used and c.get('fetched_url') in exhaustive]
    unscored = [c['title'] for i,c in enumerate(cards) if i not in used and c.get('fetched_url') not in exhaustive]
    scored_found = sum(any(matches(c, case) for case in gold['cases']) for i,c in enumerate(cards) if i in used and c.get('fetched_url') in exhaustive)
    return {"cases":len(rows),"found":len(used),"missed":len(rows)-len(used),"recall":len(used)/len(rows),
            "precision_on_exhaustive_pages":scored_found/(scored_found+len(extras)) if scored_found+len(extras) else None,
            "extra_on_exhaustive_pages":extras,"unscored_on_partial_pages":unscored,
            "fields":{f:{"correct":correct[f],"checked_on_found_cards":checked[f],"expected_total":sum(f in c['expected'] for c in gold['cases']),"accuracy_on_found_cards":correct[f]/checked[f] if checked[f] else None} for f in checked},
            "rows":rows}


def report(result):
    m=result['metrics']
    lines=['# Контрольна вибірка Grant Scout','',f"Модель: {result.get('model','unknown')}", f"Дата джерел: {result['as_of']}", f"Знайдено розмічених: {m['found']}/{m['cases']}; пропущено: {m['missed']}.", f"Зайві картки на повністю розмічених сторінках: {len(m['extra_on_exhaustive_pages'])}.", '', 'Точність полів рахується лише серед знайдених карток; expected_total показує весь знаменник. Новинна сторінка розмічена частково; її додаткові картки не оголошуються помилками.', '']
    for f,v in m['fields'].items():
        lines.append(f"- {f}: {v['correct']}/{v['checked_on_found_cards']} правильних серед знайдених; {v['expected_total']} очікуваних у вибірці.")
    lines += ['', 'Проблемні випадки:']
    for row in m['rows']:
        if row['errors']: lines.append(f"- {row['title']}: {', '.join(row['errors'])}")
    lines += ['', 'Зайві картки:', *['- '+n for n in m['extra_on_exhaustive_pages']], '', f"Час: {result.get('elapsed_seconds','—')} с. Токени: {result.get('input_tokens',0)} вхідних, {result.get('output_tokens',0)} вихідних.", 'Це мала контрольна вибірка, а не оцінка всього інтернету. API-вартість визначається фактичними тарифами провайдера.']
    return '\n'.join(lines)


async def evaluate(args):
    gold=json.loads(Path(args.gold).read_text())
    started=time.monotonic()
    if args.run:
        from platformdirs import user_data_path
        settings=Store(Path(user_data_path('Grant Scout',appauthor=False))).settings()
        if args.model: settings.llm.model=args.model
        if args.mode: settings.llm.mode=args.mode
        if not settings.llm.model: raise ValueError('Вкажіть --model або виберіть модель у застосунку.')
        settings.search.max_pages=len(gold['documents'])
        settings.llm.ollama_output_auto = False
        settings.llm.max_output_tokens=max(settings.llm.max_output_tokens,6000)
        settings.llm.context_tokens=max(settings.llm.context_tokens,24000)
        key=Secrets().resolve(settings.llm)[0] if settings.llm.mode=='api' else ''
        require_key(settings.llm,key)
        class SnapshotClock(datetime):
            @classmethod
            def now(cls,tz=None):
                return datetime.fromisoformat(gold['as_of']+'T12:00:00+00:00').astimezone(tz)
        async def forbidden(*_,**__):
            raise AssertionError('Evaluation must use saved snapshots, without web fetching')
        with tempfile.TemporaryDirectory() as directory:
            store=Store(Path(directory))
            ids=[store.save_document(d) for d in gold['documents']]
            store.save_collection({'id':'gold','document_ids':ids,'status':'completed','errors':[]})
            with patch.object(agent,'fetch_page',forbidden),patch.object(agent,'datetime',SnapshotClock),patch.object(models,'datetime',SnapshotClock):
                run=await agent.run_agent(store,settings,key,{'id':'evaluation'},collection_id='gold')
    else:
        run=json.loads(Path(args.predictions).read_text())
    result={'model':run.get('model',args.model),'as_of':gold['as_of'],'evaluated_at':utcnow(),'elapsed_seconds':round(time.monotonic()-started,2),'input_tokens':run.get('input_tokens',0),'output_tokens':run.get('output_tokens',0),'run_status':run.get('status'),'run_errors':run.get('errors',[]),'metrics':score(gold,run),'run':run}
    output=Path(args.output)
    output.parent.mkdir(parents=True,exist_ok=True)
    output.write_text(json.dumps(result,ensure_ascii=False,indent=2))
    output.with_suffix('.md').write_text(report(result))
    print(json.dumps({k:v for k,v in result.items() if k not in {'run','metrics'}},ensure_ascii=False),flush=True)
    print('found',result['metrics']['found'],'/',result['metrics']['cases'],'extra',result['metrics']['extra_on_exhaustive_pages'],flush=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--run',action='store_true')
    group.add_argument('--predictions')
    parser.add_argument('--gold',default='evaluation/gold.json')
    parser.add_argument('--output',default='evaluation/results/latest.json')
    parser.add_argument('--model')
    parser.add_argument('--mode',choices=['ollama','api'])
    asyncio.run(evaluate(parser.parse_args()))


if __name__=='__main__': main()
