"""Read-only, operator-supplied Huajun ID -> page type reference data.

Page type belongs to a Huajun ID, not to an Android package. Never infer it
from names, IDs, package spelling or another mapping of the same package.
"""
from __future__ import annotations

import gzip
import json
import zlib
from functools import lru_cache
from pathlib import Path

PAGE_TYPES = frozenset({'安卓', '移动电脑版'})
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
def load_page_types() -> dict[str, str]:
    """The shipped reference is immutable until workers are restarted."""
    try:
        payload = json.loads(gzip.decompress(REGISTRY_PATH.read_bytes()), object_pairs_hook=_unique_object)
        mapping = payload['page_types']
        if (type(payload.get('schema_version')) is not int or payload['schema_version'] != 1
                or not isinstance(mapping, dict) or not mapping
                or type(payload.get('mapping_count')) is not int or payload['mapping_count'] != len(mapping)
                or any(not key.isascii() or not key.isdigit() or int(key) <= 0
                       or value not in PAGE_TYPES for key, value in mapping.items())):
            raise PageTypeRegistryError('invalid page type registry')
        return mapping
    except (OSError, ValueError, TypeError, KeyError, EOFError, zlib.error) as exc:
        raise PageTypeRegistryError('page type reference is unavailable or invalid') from exc


def page_type_for(huajun_id: str) -> str:
    return load_page_types().get(str(huajun_id), UNKNOWN_PAGE_TYPE)


def huajun_mapping(row) -> dict[str, str]:
    hid = row['huajun_id'] if isinstance(row, dict) else row.huajun_id
    name = row['huajun_name'] if isinstance(row, dict) else row.huajun_name
    return {'huajun_id': hid, 'huajun_name': name, 'page_type': page_type_for(hid)}
