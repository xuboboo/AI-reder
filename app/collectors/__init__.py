from app.collectors.qihoo360 import Qihoo360Collector
from app.collectors.tencent import TencentCollector

COLLECTOR_TYPES = {
    "tencent": TencentCollector,
    "qihoo360": Qihoo360Collector,
}

__all__ = ["COLLECTOR_TYPES", "TencentCollector", "Qihoo360Collector"]
