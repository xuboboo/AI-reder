from app.collectors.qihoo360 import Qihoo360Collector
from app.collectors.tencent import TencentCollector
from app.collectors.lenovo import LenovoCollector

COLLECTOR_TYPES = {
    "tencent": TencentCollector,
    "qihoo360": Qihoo360Collector,
    "lenovo": LenovoCollector,
}

__all__ = ["COLLECTOR_TYPES", "TencentCollector", "Qihoo360Collector", "LenovoCollector"]
