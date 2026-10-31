from app.collectors.yingyongbao import YingyongbaoCollector
from app.collectors.qihoo360 import Qihoo360Collector
from app.collectors.tencent import TencentCollector
from app.collectors.lenovo import LenovoCollector
from app.collectors.microsoft import MicrosoftStoreCollector
from app.source_registry import ACTIVE_SOURCE_KEYS, RETIRED_SOURCE_KEYS

# All collector implementations are kept available for direct compatibility
# tests and historical tooling; only active sources enter the runtime map.
_ALL_COLLECTOR_TYPES = {
    "yingyongbao": YingyongbaoCollector,
    "tencent": TencentCollector,
    "qihoo360": Qihoo360Collector,
    "lenovo": LenovoCollector,
    "microsoft": MicrosoftStoreCollector,
}
COLLECTOR_TYPES = {source: _ALL_COLLECTOR_TYPES[source] for source in ACTIVE_SOURCE_KEYS}
RETIRED_COLLECTOR_TYPES = {
    source: _ALL_COLLECTOR_TYPES[source]
    for source in RETIRED_SOURCE_KEYS
    if source in _ALL_COLLECTOR_TYPES
}

__all__ = [
    "COLLECTOR_TYPES",
    "RETIRED_COLLECTOR_TYPES",
    "TencentCollector",
    "Qihoo360Collector",
    "LenovoCollector",
    "MicrosoftStoreCollector",
]
