from grant_scout.compare_models import fingerprint, slug, source_metrics, summary


def test_comparison_fingerprint_is_order_independent_and_detects_input_changes():
    assert fingerprint({'a':1,'b':2})==fingerprint({'b':2,'a':1})
    assert fingerprint({'text':'Deadline A'})!=fingerprint({'text':'Deadline B'})
    assert '/' not in slug('organization/model:27b')


def test_source_coverage_distinguishes_fetch_success_and_inference_errors():
    sources=[{'name':'One','url':'https://example.org/one/'},{'name':'Two','url':'https://example.org/two'}]
    docs=[{'requested_url':sources[0]['url'],'url':'https://example.org/one'}, {'requested_url':sources[1]['url'],'url':'https://example.org/two'}]
    run={'pages':[{'url':docs[0]['url'],'status':'checked'},{'url':docs[0]['url'],'status':'error'},{'url':docs[1]['url'],'status':'checked'}]}
    cards=[{'fetched_url':docs[0]['url'],'funding_type':'grant','status':'open','field_checks':{'deadline':{'status':'supported'}}}]
    rows=source_metrics(sources,docs,run,cards)
    assert rows[0]['fetched'] and rows[0]['units_ok']==1 and rows[0]['units_failed']==1
    assert rows[0]['active_grants']==1 and rows[0]['supported_fields']['deadline']==1
    assert rows[1]['units_ok']==1 and rows[1]['cards_before_global_dedup']==0


def test_comparison_summary_keeps_missing_annotations_in_denominator():
    result={'model':'example:27b','sources':[{'fetched':True,'units_ok':2,'units_failed':1}],
            'run':{'status':'partial','found':5,'input_tokens':100,'output_tokens':20},
            'gold_metrics':{'found':3,'cases':24,'fields':{'deadline_date':{'correct':2,'checked_on_found_cards':3}}},
            'elapsed_seconds':10,'warmup_seconds':2}
    row=summary(result)
    assert row['sources_analyzed']==1 and row['units_ok']==2 and row['units_failed']==1
    assert row['gold_found']==3 and row['gold_total']==24
    assert row['deadline_correct']==2 and row['deadline_checked']==3
