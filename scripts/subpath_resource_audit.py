"""Valid resource lifecycle calls against throwaway, seeded database only."""

def run(client,key,fixtures,item_id):
    results=[]
    headers={'X-API-Key':key}
    def call(method,path,*,body=None,expected=200,template=None):
        r=client.request(method,'/soft/api/v1'+path,headers=headers,json=body)
        assert r.status_code==expected,(method,path,r.status_code,r.text[:500])
        results.append({'method':method,'route':'/api/v1'+(template or path),'status':r.status_code})
        return r.json() if r.content and 'json' in r.headers.get('content-type','') else r.content
    for kind,identifier in [('software',fixtures['entity']),('listings',fixtures['listing'])]:
        call('GET','/open/'+kind+'/'+identifier,template='/open/'+kind+'/{'+('software_id' if kind=='software' else 'listing_id')+'}')
        call('GET','/open/'+kind+'/'+identifier+'/events',template='/open/'+kind+'/{'+('software_id' if kind=='software' else 'listing_id')+'}/events')
    meta=call('GET','/open/evidence/'+fixtures['evidence'],template='/open/evidence/{evidence_id}')
    assert meta['id']==fixtures['evidence']
    content=call('GET','/open/evidence/'+fixtures['evidence']+'/content',template='/open/evidence/{evidence_id}/content')
    assert b'isolated audit evidence' in content
    subscription=call('POST','/open/subscriptions',body={'name':'isolated webhook','url':'https://example.com/hook'})
    subscription_id=subscription['id']
    tested=call('POST','/open/subscriptions/'+subscription_id+'/test',template='/open/subscriptions/{subscription_id}/test')
    assert tested['status']=='sent'  # Delivery is mocked by isolated server.
    call('DELETE','/open/subscriptions/'+subscription_id,template='/open/subscriptions/{subscription_id}')
    for lane in ('','/open/business'):
        workbook=call('GET',lane+'/heat/export.xlsx')
        assert workbook.startswith(b'PK')
        data=fixtures['lanes']['internal' if not lane else 'business']
        for outcome,review in data['reviews'].items():
            r=call('GET',lane+'/quality/reviews/'+review,template=lane+'/quality/reviews/{review_id}')
            assert r['id']==review
            r=call('POST',lane+'/quality/reviews/'+review+'/'+outcome,body={'note':'isolated audit'},template=lane+'/quality/reviews/{review_id}/'+outcome)
            assert r['status'] in ('approved','rejected','ignored')
            call('POST',lane+'/quality/reviews/'+review+'/hide',expected=204,template=lane+'/quality/reviews/{review_id}/hide')
            call('POST',lane+'/quality/reviews/'+review+'/restore',expected=204,template=lane+'/quality/reviews/{review_id}/restore')
        artifact=data['artifact']
        call('POST',lane+'/quality/artifacts/'+artifact+'/hide',expected=204,template=lane+'/quality/artifacts/{artifact_id}/hide')
        call('POST',lane+'/quality/artifacts/'+artifact+'/restore',expected=204,template=lane+'/quality/artifacts/{artifact_id}/restore')
        retry=call('POST',lane+'/quality/artifacts/'+artifact+'/retry',template=lane+'/quality/artifacts/{artifact_id}/retry')
        assert retry['status']=='queued'
        call('POST',lane+'/library/checks/'+data['check']+'/acknowledge',template=lane+'/library/checks/{check_id}/acknowledge')
        call('POST',lane+'/tasks/'+data['task']+'/retry',template=lane+'/tasks/{task_id}/retry')
        for kind,identifier in [('notifications',data['notification']),('email-report/logs',data['email'])]:
            param='notification_id' if kind=='notifications' else 'log_id'
            for action in ('hide','restore'):
                call('POST',lane+'/'+kind+'/'+identifier+'/'+action,expected=204,template=lane+'/'+kind+'/{'+param+'}/'+action)
        call('POST',lane+'/notifications/'+data['notification']+'/retry',template=lane+'/notifications/{notification_id}/retry')
        call('DELETE',lane+'/audit-logs/'+data['audit'],expected=204,template=lane+'/audit-logs/{audit_log_id}')
        call('POST',lane+'/api-governance/log-cleanup',body={'older_than_days':30,'dry_run':True})
        call('POST',lane+'/api-governance/logs/manual-cleanup',body={'dry_run':True,'request_id':'audit-no-matches'})
        call('POST',lane+'/audit-logs/cleanup',body={'older_than_days':30,'dry_run':True})
        name=('internal' if not lane else 'business')+' unmatched fixture'
        call('POST',lane+'/targeted-watch/import',body={'names':[name]})
        entry=next(x for x in call('GET',lane+'/targeted-watch/entries') if x['name']==name)
        match=call('POST',lane+'/targeted-watch/entries/'+entry['id']+'/matches',body={'listing_id':fixtures['listing'],'confirmed_same_product':True},template=lane+'/targeted-watch/entries/{entry_id}/matches')
        assert match['listing_id']==fixtures['listing']
        call('DELETE',lane+'/targeted-watch/entries/'+entry['id']+'/matches/'+fixtures['listing'],template=lane+'/targeted-watch/entries/{entry_id}/matches/{listing_id}')
    return results
