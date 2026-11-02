"""Read-only, operator-supplied Huajun ID -> page type reference data.

Page type belongs to a Huajun ID, not to an Android package. Never infer it
from names, IDs, package spelling or another mapping of the same package.
"""
from __future__ import annotations

import gzip
import json
import hashlib
import zlib
from functools import lru_cache
from pathlib import Path

PAGE_TYPES = frozenset({'安卓', 'Android软件', '移动电脑版'})
UNKNOWN_PAGE_TYPE = '未注明'
REGISTRY_PATH = Path(__file__).resolve().parents[1] / 'resources' / 'yingyongbao_huajun_page_types.json.gz'


class PageTypeRegistryError(ValueError):
    pass


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise PageTypeRegistryError('duplicate page type registry key')
        result[key] = value
    return result


@lru_cache(maxsize=1)
def load_reference() -> dict:
    """The shipped reference is immutable until workers are restarted."""
    try:
        payload = json.loads(gzip.decompress(REGISTRY_PATH.read_bytes()), object_pairs_hook=_unique_object)
        mapping = payload['page_types']
        if (type(payload.get('schema_version')) is not int or payload['schema_version'] not in {1,2}
                or not isinstance(mapping, dict) or not mapping
                or type(payload.get('mapping_count')) is not int or payload['mapping_count'] != len(mapping)
                or any(not key.isascii() or not key.isdigit() or int(key) <= 0
                       or value not in PAGE_TYPES for key, value in mapping.items())):
            raise PageTypeRegistryError('invalid page type registry')
        if payload['schema_version']==2:
            packages=payload['package_mappings']
            if not isinstance(packages,dict):raise PageTypeRegistryError('invalid mapping reference')
            identities=[]
            for package,rows in packages.items():
                if not isinstance(package,str) or not package or not isinstance(rows,list) or not rows:
                    raise PageTypeRegistryError('invalid mapping reference')
                for row in rows:
                    if (not isinstance(row,dict) or not isinstance(row.get('huajun_name'),str)
                            or mapping.get(row.get('huajun_id'))!=row.get('page_type')):
                        raise PageTypeRegistryError('mapping reference disagrees with page types')
                    identities.append({**row,'package_name':package})
            if (len(identities)!=len(mapping) or len({r['huajun_id'] for r in identities})!=len(mapping)
                    or mapping_revision_for(identities)!=payload.get('mapping_revision')):
                raise PageTypeRegistryError('mapping revision mismatch')
        return payload
    except (OSError, ValueError, TypeError, KeyError, EOFError, zlib.error) as exc:
        raise PageTypeRegistryError('page type reference is unavailable or invalid') from exc


@lru_cache(maxsize=1)
def load_page_types() -> dict[str,str]:
    return load_reference()['page_types']


def mapping_revision_for(rows) -> str:
    identities=sorted((str(r['huajun_id']),r['package_name'],r['page_type']) for r in rows)
    return 'yybm:'+hashlib.sha256(json.dumps(identities,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()


def mapping_pair_valid(huajun_id,package_name):
    reference=load_reference()
    packages=reference.get('package_mappings',{})
    if package_name in packages:
        return any(m['huajun_id']==huajun_id for m in packages[package_name])
    return False if huajun_id in reference['page_types'] and packages else None


def page_type_for(huajun_id: str) -> str:
    return load_page_types().get(str(huajun_id), UNKNOWN_PAGE_TYPE)


def huajun_mapping(row) -> dict[str, str]:
    hid = row['huajun_id'] if isinstance(row, dict) else row.huajun_id
    name = row['huajun_name'] if isinstance(row, dict) else row.huajun_name
    explicit=row.get('page_type') if isinstance(row,dict) else getattr(row,'page_type',None)
    return {'huajun_id': hid, 'huajun_name': name, 'page_type': explicit or page_type_for(hid)}
