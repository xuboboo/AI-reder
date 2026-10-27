"""Positive isolated business cases used by audit_subpath; never sends messages."""
import secrets


def run(client, key, run_import):
    results = []
    headers = {'X-API-Key': key}

    def call(method, path, *, body=None, expected=200, template=None):
        response = client.request(method, '/soft/api/v1' + path, headers=headers, json=body)
        if response.status_code != expected:
            raise AssertionError((method, path, response.status_code, response.text[:500]))
        results.append({'method': method, 'route': '/api/v1' + (template or path), 'status': response.status_code})
        return response.json() if response.content else None

    for lane in ('', '/open/business'):
        label = 'internal' if not lane else 'business'
        channel = call('POST', lane+'/channels', body={
            'name': label+' audit channel', 'channel_type':'webhook',
            'is_enabled':False, 'config':{'url':'https://example.com/audit'}
        })
        cid = channel['id']
        tested=call('POST',lane+'/channels/'+cid+'/test',template=lane+'/channels/{channel_id}/test')
        assert tested['status']=='sent'  # Mock transport, no message leaves the test.
        updated=call('PATCH',lane+'/channels/'+cid,body={'name':label+' renamed','is_enabled':False},template=lane+'/channels/{channel_id}')
        assert updated['name']==label+' renamed' and not updated['is_enabled']
        rule=call('POST',lane+'/watch-rules',body={'name':label+' audit rule','channel_ids':[cid]})
        rid=rule['id']
        updated=call('PATCH',lane+'/watch-rules/'+rid,body={'name':label+' revised'},template=lane+'/watch-rules/{rule_id}')
        assert updated['name']==label+' revised'
        call('DELETE',lane+'/watch-rules/'+rid,template=lane+'/watch-rules/{rule_id}')
        call('DELETE',lane+'/channels/'+cid,template=lane+'/channels/{channel_id}')

        member_password='Audit-'+secrets.token_urlsafe(20)
        member=call('POST',lane+'/team',body={'email':label+'@example.com','display_name':label+' audit',
                                               'password':member_password,'role':'viewer'})
        if not lane:
            import httpx
            with httpx.Client(base_url=str(client.base_url),timeout=20) as member_client:
                login=member_client.post('/soft/api/v1/auth/login',json={'email':label+'@example.com','password':member_password})
                assert login.status_code==200,(login.status_code,login.text)
                new_password='AuditNext-'+secrets.token_urlsafe(20)
                changed=member_client.post('/soft/api/v1/auth/change-password',headers={'X-CSRF-Token':login.json()['csrf_token']},json={'current_password':member_password,'new_password':new_password})
                assert changed.status_code==200,(changed.status_code,changed.text)
                results.append({'method':'POST','route':'/api/v1/auth/change-password','status':changed.status_code})
                again=member_client.post('/soft/api/v1/auth/login',json={'email':label+'@example.com','password':new_password})
                assert again.status_code==200,(again.status_code,again.text)
        uid=member['id']
        updated=call('PATCH',lane+'/team/'+uid,body={'display_name':label+' revised'},template=lane+'/team/{target_user_id}')
        assert updated['display_name']==label+' revised'
        call('DELETE',lane+'/team/'+uid,expected=204,template=lane+'/team/{target_user_id}')

        created=call('POST',lane+'/api-keys',body={'name':label+' secondary key','scope':'catalog:read'})
        kid=created['id']
        updated=call('PATCH',lane+'/api-keys/'+kid,body={'name':label+' renamed key'},template=lane+'/api-keys/{key_id}')
        assert updated['name']==label+' renamed key'
        call('POST',lane+'/api-keys/'+kid+'/rotate',template=lane+'/api-keys/{key_id}/rotate')
        call('DELETE',lane+'/api-keys/'+kid,template=lane+'/api-keys/{key_id}')
        call('POST',lane+'/api-keys/'+kid+'/enable',template=lane+'/api-keys/{key_id}/enable')
        call('DELETE',lane+'/api-keys/'+kid,template=lane+'/api-keys/{key_id}')

        item=call('POST',lane+'/library/items',body={'name':label+' task audit item','check_now':False},expected=201)
        item_id=item['id']
        updated=call('PATCH',lane+'/library/items/'+item_id,body={'publisher':'Audit publisher'},template=lane+'/library/items/{item_id}')
        assert updated['publisher']=='Audit publisher'
        queued=call('POST',lane+'/library/items/'+item_id+'/check',template=lane+'/library/items/{item_id}/check')
        task_id=queued['task_id']
        detail=call('GET',lane+'/tasks/'+task_id,template=lane+'/tasks/{task_id}')
        assert detail['id']==task_id
        canceled=call('POST',lane+'/tasks/'+task_id+'/cancel',template=lane+'/tasks/{task_id}/cancel')
        assert canceled['status']=='canceled'
        call('POST',lane+'/tasks/'+task_id+'/hide',expected=204,template=lane+'/tasks/{task_id}/hide')
        call('POST',lane+'/tasks/'+task_id+'/restore',expected=204,template=lane+'/tasks/{task_id}/restore')
        artifact=call('POST',lane+'/quality/artifacts',body={'url':'https://example.com/'+label+'/audit.exe','library_item_id':item_id})
        assert artifact['artifact']['url'].endswith('/audit.exe')
        call('DELETE',lane+'/library/items/'+item_id,template=lane+'/library/items/{item_id}')

        search=call('POST',lane+'/search/resolve',body={'query':label+' audit software'},expected=202)
        search_result=call('GET',lane+'/search/requests/'+search['id'],template=lane+'/search/requests/{request_id}')
        assert search_result['query']==label+' audit software'
        upload=client.post('/soft/api/v1'+lane+'/library/imports?check_after_import=false',headers=headers,
                           files={'file':('audit.csv',b'name\nAudit Item\n','text/csv')})
        assert upload.status_code==202,(lane,upload.status_code,upload.text[:500])
        results.append({'method':'POST','route':'/api/v1'+lane+'/library/imports','status':upload.status_code})
        batch=call('GET',lane+'/library/imports/'+upload.json()['id'],template=lane+'/library/imports/{batch_id}')
        assert batch['id']==upload.json()['id']
        run_import(upload.json()['task_id'])
        batch=call('GET',lane+'/library/imports/'+upload.json()['id'],template=lane+'/library/imports/{batch_id}')
        assert batch['status']=='succeeded' and batch['valid_rows']==1
        call('POST',lane+'/library/imports/'+batch['id']+'/hide',expected=204,template=lane+'/library/imports/{batch_id}/hide')
        call('POST',lane+'/library/imports/'+batch['id']+'/restore',expected=204,template=lane+'/library/imports/{batch_id}/restore')

        probe=call('POST',lane+'/source-health/tencent/probe',template=lane+'/source-health/{source}/probe')
        assert probe['success'] is True  # Probe source mocked.
        crawl=call('POST',lane+'/crawl/tencent',template=lane+'/crawl/{source}')
        assert crawl['source']=='tencent'  # Collector mocked.
        cooldown=call('POST',lane+'/source-health/tencent/cooldown',body={'minutes':5,'reason':'isolated audit'},template=lane+'/source-health/{source}/cooldown')
        assert cooldown['source']=='tencent'
        call('POST',lane+'/source-health/tencent/half-open',template=lane+'/source-health/{source}/half-open')
        mode=call('POST',lane+'/source-health/tencent/mode/maintenance',body={'reason':'isolated audit'},template=lane+'/source-health/{source}/mode/{mode}')
        assert mode['health_status']=='maintenance'
        policy=call('PATCH',lane+'/source-health/tencent/policy',body={'base_rpm_limit':20},template=lane+'/source-health/{source}/policy')
        assert policy['base_rpm_limit']==20
        call('POST',lane+'/source-states/tencent/reset-baseline',template=lane+'/source-states/{source}/reset-baseline')

        call('PATCH',lane+'/heat/settings',body={'is_enabled':True,'interval_hours':8,'cookie':'synthetic-cookie','user_id':'synthetic-user'})
        heat=call('POST',lane+'/heat/run')
        assert heat['status']=='started'  # Background external query is mocked.
        import time
        for _ in range(30):
            status=call('GET',lane+'/heat/settings')
            if not status['running']: break
            time.sleep(.1)
        assert not status['running']
        call('PATCH',lane+'/heat/settings',body={'is_enabled':False})
        call('PATCH',lane+'/email-report/settings',body={'is_enabled':True,'interval_hours':12})
        sent=call('POST',lane+'/email-report/send-now',body={'window_hours':24})
        assert sent['status']=='sent'  # Mock SMTP, no email is sent.
        call('PATCH',lane+'/email-report/settings',body={'is_enabled':False})
        call('PUT',lane+'/api-governance/log-policy',body={'retention_days':30})
        imported=call('POST',lane+'/targeted-watch/import',body={'names':[label+' audit software']})
        assert imported['imported']==1
        entries=call('GET',lane+'/targeted-watch/entries')
        entry=next(x for x in entries if x['name']==label+' audit software')
        call('DELETE',lane+'/targeted-watch/entries/'+entry['id'],template=lane+'/targeted-watch/entries/{entry_id}')
    return results
