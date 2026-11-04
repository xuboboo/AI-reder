"""Real HTTP discovery scenarios called by the isolated PostgreSQL runtime gate."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json

import httpx
from openpyxl import load_workbook


def verify_discoveries(*,owner,base,prefix,output,csrf,read_headers,viewer_password,tenant_password,expect,sql):
    path='/soft/api/v1/yingyongbao/discoveries/imports'
    endpoint='/soft/api/v1/open/yingyongbao/discoveries'
    old=owner.get('/soft/api/v1/open/yingyongbao',headers=read_headers).json().get('snapshot')
    old_id=old['id'] if old else None
    template=owner.get('/soft/api/v1/yingyongbao/discoveries/template')
    expect('discovery_template_download',template.status_code==200)
    (output/'new-software-template.xlsx').write_bytes(template.content)
    def workbook(rows,*,salt=''):
        book=load_workbook(io.BytesIO(template.content));book['核对汇总'].append(['测试标记',salt])
        for row in rows:book['新软件名单'].append(row)
        stream=io.BytesIO();book.save(stream);book.close();return stream.getvalue()
    def upload(data,*,headers=csrf,client=owner,name='new-software.xlsx'):
        return client.post(path,headers=headers,files={'file':(name,data,'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')})
    def feed(params=None):
        response=owner.get(endpoint,params=params,headers=read_headers);response.raise_for_status();return response.json()
    empty=feed({'cursor':'start'})
    expect('discovery_empty_start_can_resume',empty['total']==0 and empty['resume_cursor']=='start')
    first_rows=[('com.audit.discovered.a','首次发现A','1.0',None,None,'900000001','A安卓','Android软件'),
                ('com.audit.discovered.a','首次发现A','1.0',None,None,'900000002','A电脑版','移动电脑版'),
                ('com.audit.discovered.b','未知版本B',None,None,None,None,None,None),
                ('com.audit.first','已有目录首次公告','0.1',None,None,None,None,None)]
    data=workbook(first_rows);(output/'browser-discoveries.xlsx').write_bytes(data)
    expect('discovery_csrf_required',upload(data,headers={}).status_code==403)
    expect('discovery_read_key_cannot_write',upload(data,headers=read_headers).status_code==403)
    for email,password,name in [('viewer@runtime.example.com',viewer_password,'viewer'),('tenant@runtime.example.com',tenant_password,'other_workspace_owner')]:
        with httpx.Client(base_url=base,timeout=60,trust_env=False) as client:
            login=client.post('/soft/api/v1/auth/login',json={'email':email,'password':password});login.raise_for_status()
            expect('discovery_'+name+'_cannot_write',upload(data,client=client,headers={'X-CSRF-Token':login.json()['csrf_token']}).status_code==403)
    existing=sql("select version_claimed from store_listings where source='yingyongbao' and store_item_id='com.audit.first';")
    with ThreadPoolExecutor(max_workers=2) as pool:responses=list(pool.map(lambda _:upload(data),range(2)))
    for response in responses:response.raise_for_status()
    expect('discovery_concurrent_duplicate_commits_once',sorted(r.json()['duplicate'] for r in responses)==[False,True])
    first=responses[0].json()['snapshot']
    expect('discovery_aliases_grouped_and_unknown_version_allowed',first['summary']['rows']==4 and first['summary']['packages']==3 and first['summary']['events_created']==3)
    expect('discovery_existing_catalog_version_not_downgraded',sql("select version_claimed from store_listings where source='yingyongbao' and store_item_id='com.audit.first';")==existing)
    page=feed({'cursor':empty['resume_cursor'],'limit':1})
    expect('discovery_page_has_signed_continuation',len(page['items'])==1 and page['has_more'] and page['next_cursor'].startswith('yybdp:'))
    expect('discovery_page_mapping_fields',len(page['items'][0]['huajun_mappings'])==2 and page['items'][0]['listing']['huajun_mappings']==page['items'][0]['huajun_mappings'])
    changed=upload(workbook(first_rows,salt='different file same packages'));changed.raise_for_status()
    expect('discovery_different_file_does_not_reannounce',changed.json()['snapshot']['summary']['events_created']==0 and changed.json()['snapshot']['summary']['already_announced']==3)
    third_data=workbook([('com.audit.discovered.c','首次发现C','3.0')],salt='third')
    third=upload(third_data);third.raise_for_status()
    expect('discovery_followup_new_package_announced',third.json()['snapshot']['summary']['events_created']==1)
    all_items=list(page['items']);next_cursor=page['next_cursor'];empty_batch=False
    for n in range(20):
        current=feed({'cursor':next_cursor,'limit':1})
        (output/f'discovery-replay-{n:02}.json').write_text(json.dumps(current,ensure_ascii=False,indent=2),encoding='utf-8')
        if current['snapshot']['id']==changed.json()['snapshot']['id']:empty_batch=current['total']==0 and current['has_more']
        all_items.extend(current['items'])
        if not current['has_more']:break
        next_cursor=current['next_cursor']
    else:raise AssertionError('Discovery replay failed to finish')
    expect('discovery_intermediate_empty_batch_not_skipped',empty_batch)
    expect('discovery_all_batches_no_duplicates',len(all_items)==4 and len({i['id'] for i in all_items})==4
        and all(i['event_type']=='store_first_seen' and i['old_version'] is None for i in all_items))
    caught=feed({'cursor':current['resume_cursor']})
    expect('discovery_caught_up_checkpoint_stable',not caught['items'] and not caught['has_more'] and caught['resume_cursor']==current['resume_cursor'])
    for params in [{'cursor':page['next_cursor']+'bad'},{'cursor':page['next_cursor'],'package_name':'com.audit.discovered.a'},
                   {'cursor':page['next_cursor'],'format':'checks'}]:
        expect('discovery_cursor_rejects_tamper_or_filter_change',owner.get(endpoint,params=params,headers=read_headers).status_code==400)
    expect('discovery_import_id_rejects_version_snapshot',owner.get(endpoint,params={'import_id':old_id or '00000000-0000-0000-0000-000000000000'},headers=read_headers).status_code==404)
    mapped=feed({'import_id':first['id'],'huajun_id':'900000002'})
    expect('discovery_huajun_filter_selects_requested_alias',mapped['total']==1 and mapped['items'][0]['huajun_id']=='900000002' and mapped['items'][0]['page_type']=='移动电脑版')
    pinned_params={'import_id':first['id'],'limit':1}
    pinned=feed(pinned_params)
    pinned_token=pinned['next_cursor']
    expect('discovery_pinned_cursor_cannot_expand_to_global',owner.get(endpoint,
        params={'cursor':pinned_token},headers=read_headers).status_code==400)
    expect('discovery_global_cursor_cannot_change_to_pinned',owner.get(endpoint,
        params={'cursor':page['next_cursor'],'import_id':first['id']},headers=read_headers).status_code==400)
    for _ in range(10):
        if not pinned['has_more']:break
        pinned=feed({**pinned_params,'cursor':pinned['next_cursor']})
    else:raise AssertionError('Pinned replay did not finish')
    terminal=feed({'import_id':first['id'],'cursor':pinned['resume_cursor']})
    expect('discovery_pinned_terminal_checkpoint_stable',not terminal['items'] and not terminal['has_more']
        and terminal['snapshot']['id']==first['id'] and terminal['resume_cursor']==pinned['resume_cursor'])
    for hid,package,kind in [('900000001','com.audit.reassigned','Android软件'),
                             ('00900000001','com.audit.reassigned','Android软件'),
                             ('900000001','com.audit.discovered.a','移动电脑版')]:
        conflicting=workbook([(package,'Conflict','1.0',None,None,hid,'Conflict',kind)],salt='conflict')
        rejected=upload(conflicting)
        expect('discovery_cross_batch_identity_conflict_rejected',rejected.status_code==400)
    evidence=owner.get(mapped['evidence']['content_url'],headers=read_headers)
    expect('discovery_original_evidence_exact',evidence.status_code==200 and evidence.content==data
        and evidence.headers['x-checksum-sha256']==hashlib.sha256(data).hexdigest())
    # Catalog edits cannot rewrite the historical name/version in the API.
    sql("update store_listings set name='catalog renamed',version_claimed='99.0' where source='yingyongbao' and store_item_id='com.audit.discovered.a';")
    frozen=feed({'import_id':first['id'],'package_name':'com.audit.discovered.a'})
    expect('discovery_immutable_observation_after_catalog_edit',frozen['items'][0]['app_name']=='首次发现A' and frozen['items'][0]['new_version']=='1.0')
    counts_sql="select json_build_object('imports',(select count(*) from yingyongbao_imports),'discoveries',(select count(*) from yingyongbao_discoveries),'events',(select count(*) from discovery_events),'listings',(select count(*) from store_listings));"
    before=sql(counts_sql)
    sql("CREATE FUNCTION audit_reject_discovery() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'injected discovery transaction failure'; END; $$; CREATE TRIGGER audit_reject_discovery BEFORE INSERT ON yingyongbao_discoveries FOR EACH ROW EXECUTE FUNCTION audit_reject_discovery();")
    fail_data=workbook([('com.audit.discovered.failure','故障恢复','1.0')],salt='failure')
    try:
        failed=upload(fail_data)
        expect('discovery_database_fault_rolls_back_all_records',failed.status_code==500 and sql(counts_sql)==before)
    finally:sql('DROP TRIGGER audit_reject_discovery ON yingyongbao_discoveries; DROP FUNCTION audit_reject_discovery();')
    recovery=upload(fail_data);recovery.raise_for_status()
    expect('discovery_database_fault_retry_once',not recovery.json()['duplicate'] and upload(fail_data).json()['duplicate'])
    after=owner.get('/soft/api/v1/open/yingyongbao',headers=read_headers).json().get('snapshot')
    expect('discovery_imports_do_not_replace_version_snapshot',(after['id'] if after else None)==old_id)
    status=owner.get('/soft/api/v1/discovery/status');status.raise_for_status()
    source=next(r for r in status.json()['sources'] if r['source']=='yingyongbao')
    expect('discovery_status_shows_manual_import_and_actual_count',source.get('manual_discoveries') is True
        and source.get('last_discovery_import_at') is not None and source['new_24h']==5)
    return {'first_import':first['id'],'created_across_first_three_batches':4,'original_sha256':hashlib.sha256(data).hexdigest(),
            'source_file':str(output/'browser-discoveries.xlsx')}
