"""Explicit operator new-software announcements, separate from version snapshots."""
from __future__ import annotations

import hashlib
import zipfile
import zlib
from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import ParseError
from lxml.etree import XMLSyntaxError
from datetime import UTC, datetime, timedelta, timezone
from collections import Counter, defaultdict
from uuid import uuid4

from sqlalchemy import select, text

from app.models import (YingyongbaoImport, YingyongbaoDiscovery, YingyongbaoDiscoveryMapping,
                        StoreListing, DiscoveryEvent, EventType)
from app.algorithms.versions import versions_equal
from app.services.yingyongbao_daily import (DailyWorkbook, open_safe_workbook, _text, _version,
    PACKAGE, latest_mapping_authority, _corrected_summary_rows, _summary_report_day)
from app.services.yingyongbao_page_types import PAGE_TYPES, UNKNOWN_PAGE_TYPE, mapping_pair_valid, page_type_for
from app.services.normalization import normalize_name, stable_fingerprint
from app.timeutil import utcnow, ensure_utc
from app.services.yingyongbao_discovery_report import REPORT_FORMAT, parse_discovery_report

HEADERS=('应用标识(package)','应用宝名称','应用宝最新版本号','应用宝URL','应用宝更新时间','华军id','华军软件名称','页面类型')


def parse_discovery_workbook(content: bytes) -> DailyWorkbook:
    book=open_safe_workbook(content)
    try:
        if '今日新软件' in book.sheetnames:
            if any(n in book.sheetnames for n in ('新软件名单','发现新软件','新软件')):
                raise ValueError('工作簿同时包含两种发现格式，请保留一种明确的发现名单')
            return parse_discovery_report(book,content)
        name=next((n for n in ('新软件名单','发现新软件','新软件') if n in book.sheetnames),None)
        if name is None or '核对汇总' not in book.sheetnames:
            raise ValueError('请使用新软件名单模板，包含“新软件名单”和“核对汇总”，不要上传版本核对表')
        entries=[(r[0] if r else None,r[1] if len(r)>1 else None)
            for r in _corrected_summary_rows(book['核对汇总'])]
        day=_summary_report_day(entries)
        summary={}
        for key,value in entries:
            if isinstance(key,str):key=key.strip()
            if key is None or key=='':continue
            if key in {'原表行数','去重后应用数'} and key in summary and (
                    value!=summary[key] or isinstance(value,bool) or isinstance(summary[key],bool)):
                raise ValueError(f'汇总“{key}”重复指标不一致')
            summary[key]=value
        zone=timezone(timedelta(hours=8));checked_at=datetime.combine(day,datetime.min.time(),zone)
        if checked_at>utcnow().astimezone(zone)+timedelta(minutes=5):raise ValueError('核对时间不能在未来')
        sheet=book[name]
        if (sheet.max_column or 0)>len(HEADERS) or (sheet.max_row or 0)>100001:
            raise ValueError('新软件名单最多八列、100000行')
        sheet.reset_dimensions();iterator=sheet.iter_rows(values_only=True)
        headers=tuple(next(iterator,()))
        if len(headers)!=len(set(headers)) or set(headers)-set(HEADERS) or not set(HEADERS[:2]).issubset(headers):
            raise ValueError('列名不匹配：至少需要应用标识(package)、应用宝名称；其余列请使用模板列名')
        parsed=[];packages={};identities={}
        for number,values in enumerate(iterator,2):
            if number>100001 or len(values)>len(headers):raise ValueError('新软件名单超过列数或100000行限制')
            if not any(v is not None for v in values):continue
            try:
                cells=dict(zip(headers,values));package=_text(cells.get(HEADERS[0]),300,required=True)
                if not PACKAGE.fullmatch(package):raise ValueError('应用标识不是有效包名')
                app_name=_text(cells.get(HEADERS[1]),500,required=True)
                version=_version(cells.get(HEADERS[2]))
                if version and not any(c.isdigit() for c in version):raise ValueError('版本号必须包含数字，未知版本请留空')
                url=_text(cells.get(HEADERS[3]),2000) or f'https://sj.qq.com/appdetail/{package}'
                if url!=f'https://sj.qq.com/appdetail/{package}':raise ValueError('详情URL与包名不一致')
                updated=_text(cells.get(HEADERS[4]),100)
                hid=_text(cells.get(HEADERS[5]),100);hname=_text(cells.get(HEADERS[6]),500);kind=_text(cells.get(HEADERS[7]),32)
                mapping=None
                if any((hid,hname,kind)):
                    if not (hid and hid.isascii() and hid.isdigit() and int(hid)>0 and hname and kind in PAGE_TYPES):
                        raise ValueError('华军映射须同时填写正整数ID、名称和有效页面类型；尚未建档请全部留空')
                    hid=str(int(hid))
                    mapping={'huajun_id':hid,'huajun_name':hname,'page_type':kind}
                    if hid in identities and identities[hid]!=(package,hname,kind):raise ValueError('同一华军ID映射冲突')
                    identities[hid]=(package,hname,kind)
                observation=(app_name,version,url,updated)
                if package in packages and packages[package]!=observation:raise ValueError('同一包名的名称或版本等信息冲突')
                packages[package]=observation
                parsed.append({'package_name':package,'app_name':app_name,'version':version,'detail_url':url,
                    'upstream_updated_on':updated,'mapping':mapping})
            except ValueError as exc:raise ValueError(f'{name}第{number}行：{exc}') from exc
        if not parsed:raise ValueError('新软件名单为空')
        for label,expected in [('原表行数',len(parsed)),('去重后应用数',len(packages))]:
            if label in summary and (isinstance(summary[label],bool) or summary[label]!=expected):raise ValueError(f'汇总“{label}”与名单不一致')
        return DailyWorkbook(hashlib.sha256(content).hexdigest(),checked_at.astimezone(UTC),parsed)
    except (KeyError,TypeError,OverflowError,ParseError,zipfile.BadZipFile,DefusedXmlException,
            XMLSyntaxError,zlib.error,EOFError,NotImplementedError) as exc:
        raise ValueError('新软件名单内容或单元格类型不正确') from exc
    finally:book.close()


async def import_discovery_workbook(session,workbook,filename):
    if session.bind.dialect.name=='postgresql':
        await session.execute(text('SELECT pg_advisory_xact_lock(:key)'),{'key':202610300025})
    existing=await session.scalar(select(YingyongbaoImport).where(YingyongbaoImport.sha256==workbook.sha256))
    if existing:
        if existing.kind!='discoveries':raise ValueError('该文件已用于版本核对，请使用独立新软件名单')
        return existing,True
    # Validate all submitted mappings before creating any catalog/event rows.
    authority=await latest_mapping_authority(session)
    reference={}
    if authority:
        from app.models import YingyongbaoCheck
        for row in (await session.scalars(select(YingyongbaoCheck).where(YingyongbaoCheck.import_id==authority.id))).all():
            hid=str(int(row.huajun_id));pair=(row.package_name,row.page_type)
            if hid in reference and reference[hid]!=pair:
                raise ValueError(f'华军ID {hid} 的完整表映射冲突，请先纠正完整表')
            reference[hid]=pair
    # A prior discovery is also confirmed identity evidence. A newer full
    # mapping authority can correct it; another partial discovery cannot.
    requested_ids=sorted({r['mapping']['huajun_id'] for r in workbook.rows
                          if r['mapping'] and r['mapping']['huajun_id'] not in reference})
    historical=defaultdict(set)
    strict_historical=defaultdict(set)
    def remember(hid,package,kind,metadata):
        historical[hid].add((package,kind))
        if (metadata or {}).get('source_format')!=REPORT_FORMAT:
            strict_historical[hid].add((package,kind))
    for start in range(0,len(requested_ids),500):
        prior=await session.execute(select(YingyongbaoDiscoveryMapping.huajun_id,
            YingyongbaoDiscovery.package_name,YingyongbaoDiscoveryMapping.page_type,YingyongbaoDiscovery.source_metadata)
            .join(YingyongbaoDiscovery,YingyongbaoDiscovery.id==YingyongbaoDiscoveryMapping.discovery_id)
            .where(YingyongbaoDiscoveryMapping.huajun_id.in_(requested_ids[start:start+500])))
        for hid,package,kind,metadata in prior:remember(hid,package,kind,metadata)
    # Older releases retained padded IDs verbatim. Preserve their original
    # evidence while considering the canonical ID for identity protection.
    if requested_ids:
        requested_set=set(requested_ids)
        legacy=await session.execute(select(YingyongbaoDiscoveryMapping.huajun_id,
            YingyongbaoDiscovery.package_name,YingyongbaoDiscoveryMapping.page_type,YingyongbaoDiscovery.source_metadata)
            .join(YingyongbaoDiscovery,YingyongbaoDiscovery.id==YingyongbaoDiscoveryMapping.discovery_id)
            .where(YingyongbaoDiscoveryMapping.huajun_id.like('0%')))
        for hid,package,kind,metadata in legacy:
            if hid.isascii() and hid.isdigit() and str(int(hid)) in requested_set:
                remember(str(int(hid)),package,kind,metadata)
    report_format=workbook.source_format==REPORT_FORMAT
    type_overrides={}
    for r in workbook.rows:
        m=r['mapping']
        if m:
            hid=m['huajun_id'];pair=(r['package_name'],m['page_type'])
            expected=reference.get(hid)
            if expected is not None:
                conflict=expected[0]!=pair[0] or (not report_format and expected[1]!=pair[1])
                previous_types={expected[1]}- {pair[1]}
            else:
                known_type=page_type_for(hid)
                previous_types=({known_type} if known_type!=UNKNOWN_PAGE_TYPE else set()) | {p[1] for p in historical[hid]}
                previous_types.discard(pair[1])
                conflict=(mapping_pair_valid(hid,r['package_name']) is False
                    or (not report_format and ((known_type!=UNKNOWN_PAGE_TYPE and known_type!=pair[1])
                        or any(old[1]!=pair[1] for old in strict_historical[hid])))
                    or any(old[0]!=pair[0] for old in historical[hid]))
            if conflict:raise ValueError(f'华军ID {hid} 与已核验映射冲突，请核对名单')
            if report_format and previous_types:type_overrides[hid]=sorted(previous_types)
    grouped=defaultdict(list)
    for r in workbook.rows:grouped[r['package_name']].append(r)
    packages=list(grouped)
    listings={r.store_item_id:r for r in (await session.scalars(select(StoreListing).where(
        StoreListing.source=='yingyongbao')
        .order_by(StoreListing.id).with_for_update().execution_options(populate_existing=True))).all()}
    announced=set((await session.scalars(select(DiscoveryEvent.listing_id).join(StoreListing).where(
        StoreListing.source=='yingyongbao',
        DiscoveryEvent.event_type==EventType.STORE_FIRST_SEEN))).all())
    now=utcnow()
    latest=await session.scalar(select(YingyongbaoImport).where(YingyongbaoImport.kind=='discoveries')
        .order_by(YingyongbaoImport.sequence_at.desc()).limit(1))
    sequence=max(now,ensure_utc(latest.sequence_at or latest.imported_at)+timedelta(microseconds=1)) if latest else now
    batch=YingyongbaoImport(id=str(uuid4()),kind='discoveries',sha256=workbook.sha256,
        filename=filename.replace('\\','/').split('/')[-1][:500],checked_at=workbook.checked_at,
        sequence_at=sequence,imported_at=now,summary={})
    session.add(batch);await session.flush()
    created=0;new_listings=0;checks=[];maps=[]
    for package,records in grouped.items():
        first=records[0];listing=listings.get(package)
        eligible=first.get('announcement_eligible',True)
        mappings={r['mapping']['huajun_id']:r['mapping'] for r in records if r['mapping']}
        if listing is None:
            listing=StoreListing(id=str(uuid4()),source='yingyongbao',store_item_id=package,
                name=first['app_name'],normalized_name=normalize_name(first['app_name']),version_claimed=first['version'],
                detail_url=first['detail_url'],os_claimed='Android',is_active=True,first_seen_at=now,last_seen_at=now,
                content_fingerprint=stable_fingerprint({'package':package}),raw_metadata={
                    'monitor_mode':'manual_import','huajun_mappings':list(mappings.values()),'manual_huajun_mappings':list(mappings.values())})
            session.add(listing);new_listings+=1
        meta=dict(listing.raw_metadata or {})
        if not listing.version_claimed and first['version']:listing.version_claimed=first['version']
        if first['version'] and versions_equal(listing.version_claimed,first['version']) and not meta.get('manual_daily_version_baseline'):
            meta['manual_daily_version_baseline']={'status':'baseline','version':first['version'],
                'import_id':batch.id,'checked_at':workbook.checked_at.isoformat(),'source_sha256':workbook.sha256}
        meta['first_seen_announced']=True
        marker='manual_discovery' if eligible else 'manual_discovery_baseline'
        meta.setdefault(marker,{'import_id':batch.id,'source_sha256':workbook.sha256})
        listing.raw_metadata=meta
        event=None
        if eligible and listing.id not in announced:
            listing.is_active=True;listing.last_seen_at=now
            if not listing.detail_url:listing.detail_url=first['detail_url']
            # An explicit new-software list announces once, even if its catalog
            # baseline was populated earlier without a first-seen announcement.
            event=DiscoveryEvent(id=str(uuid4()),listing_id=listing.id,event_type=EventType.STORE_FIRST_SEEN,
                new_version=first['version'],old_version=None,manual_import_id=batch.id,
                changed_fields=['manual_discovery_import'],created_at=now)
            session.add(event);created+=1;announced.add(listing.id)
        row=YingyongbaoDiscovery(id=str(uuid4()),import_id=batch.id,package_name=package,listing_id=listing.id,
            event_id=event.id if event else None,app_name=first['app_name'],version=first['version'],
            detail_url=first['detail_url'],upstream_updated_on=first['upstream_updated_on'],
            status='new' if event else ('already_announced' if eligible else 'baseline'),
            source_metadata={**first.get('source_metadata',{}),**({'mapping_type_overrides':{
                hid:previous for hid,previous in type_overrides.items() if hid in mappings}} if report_format else {})})
        checks.append(row)
        for m in mappings.values():maps.append(YingyongbaoDiscoveryMapping(id=str(uuid4()),discovery_id=row.id,**m))
    await session.flush();session.add_all(checks);await session.flush();session.add_all(maps)
    batch.summary={'import_kind':'discoveries','rows':len(workbook.rows),'packages':len(packages),
        'events_created':created,'new_software_events_created':created,
        'already_announced':sum(rs[0].get('announcement_eligible',True) for rs in grouped.values())-created,
        'new_listings':new_listings,'mapping_rows':len(maps),'unmapped_packages':sum(not any(r['mapping'] for r in rs) for rs in grouped.values())}
    if report_format:
        eligible_count=sum(rs[0]['announcement_eligible'] for rs in grouped.values())
        batch.summary={**batch.summary,'source_format':REPORT_FORMAT,'announcement_packages':eligible_count,
            'baseline_packages':len(packages)-eligible_count,'mapping_type_overrides':len(type_overrides),
            'source_status_counts':dict(Counter(rs[0]['source_metadata']['source_status'] for rs in grouped.values())),
            'source_summary':workbook.source_summary}
    await session.flush();return batch,False
