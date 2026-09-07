from app.collectors.qihoo360 import Qihoo360Collector
from app.collectors.tencent import TencentCollector
from app.collectors.lenovo import LenovoCollector
from app.collectors.microsoft import MicrosoftStoreCollector

COLLECTOR_TYPES = {
    "tencent": TencentCollector,
    "qihoo360": Qihoo360Collector,
    "lenovo": LenovoCollector,
    "microsoft": MicrosoftStoreCollector,
}

__all__ = [
    "COLLECTOR_TYPES",
    "TencentCollector",
    "Qihoo360Collector",
    "LenovoCollector",
    "MicrosoftStoreCollector",
]
