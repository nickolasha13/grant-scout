"""Compare installed Ollama models on one fresh snapshot of every configured source.

python -m grant_scout.compare_models --models qwen3.8:27b qwen3.5:4b qwen2.5:3b
Use --resume to continue the same immutable experiment without repeating completed models.
"""
import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import tempfile
import time
from unittest.mock import patch

from platformdirs import user_data_path

from . import agent, collector, models
from .collector import canonical_url, collect_pages
from .evaluate import score
from .llm import client, ollama_thinking
from .models import Source
from .storage import Store, utcnow


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary=path.with_suffix(path.suffix+'.tmp')
    temporary.write_text(json.dumps(value,ensure_ascii=False,indent=2))
    temporary.replace(path)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def code_fingerprint():
    root=Path(__file__).parent
    return fingerprint({name:hashlib.sha256((root/name).read_bytes()).hexdigest() for name in ('agent.py','collector.py','llm.py','models.py','evidence.py','storage.py','evaluate.py','compare_models.py')})


def slug(name):
    return re.sub(r'[^a-zA-Z0-9._-]+','-',name)


def source_metrics(sources, documents, run, extracted):
    results=[]
    for source in sources:
        document=next((d for d in documents if d['requested_url']==source['url']),None)
        url=document['url'] if document else canonical_url(source['url'])
        units=[p for p in run.get('pages',[]) if p['url']==url]
        cards=[g for g in extracted if g['fetched_url']==url]
        results.append({'name':source['name'],'url':url,'fetched':document is not None,
                        'units_ok':sum(p['status']=='checked' for p in units),'units_failed':sum(p['status']=='error' for p in units),
                        'cards_before_global_dedup':len(cards),'active_grants':sum(g['funding_type']=='grant' and g['status'] in {'open','rolling'} for g in cards),
                        'supported_fields':{f:sum(g.get('field_checks',{}).get(f,{}).get('status')=='supported' for g in cards) for f in ('deadline','amount','applicants','ukraine_eligibility')}})
    return results


def summary(result):
    run=result['run'];gold=result['gold_metrics']
    return {'model':result['model'],'status':run['status'],'sources_fetched':sum(r['fetched'] for r in result['sources']),
            'sources_analyzed':sum(r['units_ok']>0 for r in result['sources']),'units_ok':sum(r['units_ok'] for r in result['sources']),
            'units_failed':sum(r['units_failed'] for r in result['sources']),'unique_cards':run['found'],
            'gold_found':gold['found'],'gold_total':gold['cases'],
            'deadline_correct':gold['fields'].get('deadline_date',{}).get('correct',0),
            'deadline_checked':gold['fields'].get('deadline_date',{}).get('checked_on_found_cards',0),
            'seconds':result['elapsed_seconds'],'warmup_seconds':result['warmup_seconds'],
            'input_tokens':run['input_tokens'],'output_tokens':run['output_tokens']}


def model_report(result):
    row=summary(result)
    lines=[f"# {result['model']}",'',f"Стан: {row['status']}. Джерел проаналізовано: {row['sources_analyzed']}/{len(result['sources'])}.",
           f"Запитів успішно: {row['units_ok']}; помилок: {row['units_failed']}. Унікальних карток: {row['unique_cards']}.",
           f"Контрольні назви: {row['gold_found']}/{row['gold_total']}; правильні дедлайни серед зіставлених: {row['deadline_correct']}/{row['deadline_checked']}.",
           f"Час аналізу: {row['seconds']} с; окремий прогрів: {row['warmup_seconds']} с.",'','## Покриття джерел','']
    for source in result['sources']:
        lines.append(f"- {source['name']}: {source['units_ok']} успішних частин, {source['units_failed']} помилок; {source['cards_before_global_dedup']} карток до загальної дедуплікації.")
    lines+=['','## Помилки якості на контрольній розмітці','']
    for case in result['gold_metrics']['rows']:
        if case['errors']: lines.append(f"- {case['title']}: {', '.join(case['errors'])}")
    lines+=['','## Технічні помилки','']
    for error in result['run']['errors']: lines.append(f"- {error['source']}: {error['message']}")
    lines+=['','Розмітка охоплює 24 можливості на 6 із 8 джерел; два додаткові джерела оцінюються за покриттям і цитатами. Зіставлення назв консервативне й може помилятися на описках. Кількість карток не є оцінкою якості.']
    return '\n'.join(lines)


async def prepare(output, sources, settings):
    async with client(timeout=15) as http:
        tags=(await http.get(settings.llm.ollama_url+'/api/tags')).json()['models']
    with tempfile.TemporaryDirectory() as directory:
        store=Store(Path(directory))
        for source in store.sources(): store.delete_source(source['id'])
        for source in sources: store.save_source(Source.model_validate(source))
        collection_settings=settings.model_copy(deep=True)
        # Every seed is guaranteed a slot; follow-up URLs are excluded from this comparison.
        collection_settings.search.max_pages=len(sources)
        collection_settings.search.follow_links=False
        collection=await collect_pages(store,collection_settings,{'id':'all-sources'})
        documents=[store.document(did) for did in collection['document_ids']]
        for document in documents:
            source=next(s for s in sources if s['name']==document['source'])
            document['requested_url']=source['url']
    snapshot={'sources':sources,'documents':documents,'collection':collection,'reference_time':utcnow()}
    manifest={'created_at':utcnow(),'code_sha256':code_fingerprint(),'snapshot_sha256':fingerprint(snapshot),
              'settings':settings.model_dump(mode='json'),'installed_models':tags,
              'scope':'All configured source entry pages; no follow-up crawl. Same cached documents and reference timestamp for every model.',
              'parameters':{'context_tokens':16384,'max_output_tokens':6000,'timeout_seconds':900,'ollama_thinking':'off','ollama_output_auto':False,'temperature':0},
              'gold_sha256':hashlib.sha256(Path('evaluation/gold.json').read_bytes()).hexdigest()}
    dump(output/'snapshot.json',snapshot);dump(output/'manifest.json',manifest)
    print(f"SNAPSHOT: {len(documents)}/{len(sources)} sources fetched; {len(collection['errors'])} errors",flush=True)
    return snapshot,manifest


async def compare(args):
    output=Path(args.output)
    app_store=Store(Path(user_data_path('Grant Scout',appauthor=False)))
    settings=app_store.settings()
    if args.resume:
        snapshot=json.loads((output/'snapshot.json').read_text());manifest=json.loads((output/'manifest.json').read_text())
        if fingerprint(snapshot)!=manifest['snapshot_sha256'] or code_fingerprint()!=manifest['code_sha256']:
            raise ValueError('Snapshot or code changed: choose a new output directory for a new experiment.')
        settings=models.Settings.model_validate(manifest['settings'])
    else:
        if (output/'manifest.json').exists(): raise ValueError('Output already exists; use --resume or choose another --output.')
        sources=[{**s,'enabled':True} for s in app_store.sources()]
        if not sources: raise ValueError('No sources configured.')
        snapshot,manifest=await prepare(output,sources,settings)
    installed={m['name']:m for m in manifest['installed_models']}
    unknown=set(args.models)-installed.keys()
    if unknown: raise ValueError('Models not installed: '+', '.join(sorted(unknown)))
    stamp=datetime.fromisoformat(snapshot['reference_time'])
    class ReferenceClock(datetime):
        @classmethod
        def now(cls,tz=None): return stamp.astimezone(tz)
    async def forbidden(*_,**__): raise AssertionError('Model comparison must not fetch websites again')
    previous=None
    for name in args.models:
        result_path=output/'models'/(slug(name)+'.json')
        if args.resume and result_path.exists():
            print('SKIP completed:',name,flush=True);continue
        config=settings.model_copy(deep=True)
        config.llm.mode='ollama';config.llm.model=name
        for key,value in manifest['parameters'].items():
            if hasattr(config.llm,key): setattr(config.llm,key,value)
        config.search.max_pages=len(snapshot['documents'])
        warm_started=time.monotonic()
        async with client(timeout=900) as http:
            # Release the previous model before loading the next one; models remain installed.
            if previous:
                response=await http.post(config.llm.ollama_url+'/api/generate',json={'model':previous,'keep_alive':0})
                response.raise_for_status()
            response=await http.post(config.llm.ollama_url+'/api/show',json={'model':name});response.raise_for_status()
            metadata=response.json()
            think=await ollama_thinking(http,config.llm)
            payload={'model':name,'messages':[{'role':'user','content':'Reply OK.'}],'stream':False,'keep_alive':'10m','options':{'num_ctx':config.llm.context_tokens,'num_predict':1,'temperature':0}}
            if think is not None: payload['think']=think
            response=await http.post(config.llm.ollama_url+'/api/chat',json=payload);response.raise_for_status()
        warmup=round(time.monotonic()-warm_started,2)
        print(f'MODEL {name}: ready, thinking={think}, warmup={warmup}s',flush=True)
        calls=[];extracted=[]
        original_complete=agent.complete_json;original_verify=agent.verify_extraction
        async def traced_complete(*params,**kwargs):
            started=time.monotonic()
            call={'model':name,'index':len(calls)+1,'started_at':utcnow(),'prompt_sha256':hashlib.sha256(params[3].encode()).hexdigest()}
            try:
                batch,usage=await original_complete(*params,**kwargs)
                call.update(status='completed',usage=usage,items=batch.model_dump(mode='json')['items'])
                return batch,usage
            except Exception as exc:
                call.update(status='error',error=str(exc),usage=getattr(exc,'usage',{}));raise
            finally:
                call['elapsed_seconds']=round(time.monotonic()-started,2);calls.append(call)
                with (output/'requests.jsonl').open('a') as stream: stream.write(json.dumps(call,ensure_ascii=False)+'\n')
                print(f"  {name} unit {call['index']}: {call['status']}, {call['elapsed_seconds']}s, {len(call.get('items',[]))} items",flush=True)
        def traced_verify(*params,**kwargs):
            card=original_verify(*params,**kwargs);extracted.append(card);return card
        class Progress(dict):
            def update(self,*params,**kwargs):
                super().update(*params,**kwargs)
                if self.get('stage')=='analyze':
                    dump(output/'progress.json',{'model':name,'message':self.get('message'),'units_finished':len(calls),'updated_at':utcnow()})
                    print(self.get('message'),flush=True)
        started=time.monotonic()
        with tempfile.TemporaryDirectory() as directory:
            store=Store(Path(directory));ids=[store.save_document(d) for d in snapshot['documents']]
            store.save_collection({**snapshot['collection'],'id':'all-sources','document_ids':ids})
            with patch.object(agent,'datetime',ReferenceClock),patch.object(models,'datetime',ReferenceClock),patch.object(agent,'fetch_page',forbidden),patch.object(collector,'fetch_page',forbidden),patch.object(agent,'complete_json',traced_complete),patch.object(agent,'verify_extraction',traced_verify):
                try:
                    run=await agent.run_agent(store,config,'',Progress(id='compare-'+slug(name)),collection_id='all-sources')
                except Exception as exc:
                    run=store.run('compare-'+slug(name)) or {'status':'failed','found':0,'grants':[],'pages':[],'errors':[],'input_tokens':0,'output_tokens':0}
                    run['errors'].append({'source':name,'url':'','message':str(exc)})
        gold=json.loads(Path('evaluation/gold.json').read_text())
        result={'model':name,'model_digest':installed[name]['digest'],'details':metadata.get('details'),
                'effective_thinking':think,'settings':config.model_dump(mode='json'),'code_sha256':manifest['code_sha256'],
                'snapshot_sha256':manifest['snapshot_sha256'],'reference_time':snapshot['reference_time'],'evaluated_at':utcnow(),
                'warmup_seconds':warmup,'elapsed_seconds':round(time.monotonic()-started,2),'run':run,
                'sources':source_metrics(snapshot['sources'],snapshot['documents'],run,extracted),
                'gold_metrics':score(gold,run),'checked_extractions':extracted,'requests':calls}
        dump(result_path,result);result_path.with_suffix('.md').write_text(model_report(result))
        previous=name
        print('FINISHED '+json.dumps(summary(result),ensure_ascii=False),flush=True)
    results=[json.loads((output/'models'/(slug(name)+'.json')).read_text()) for name in args.models]
    dump(output/'summary.json',[summary(result) for result in results])
    dump(output/'progress.json',{'status':'completed','models':args.models,'finished_at':utcnow()})


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--models',nargs='+',required=True)
    parser.add_argument('--output',default='evaluation/latest')
    parser.add_argument('--resume',action='store_true')
    asyncio.run(compare(parser.parse_args()))


if __name__=='__main__': main()
