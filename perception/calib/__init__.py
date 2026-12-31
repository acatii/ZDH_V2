"""calib：标定配置的加载与严格校验（运行时只剩只读 dataclass）。"""

from perception.calib.loader import (
    DEFAULT_CALIB_PATH,
    SCHEMA_VERSION,
    Calib,
    CalibError,
    compute_hash,
    load_calib,
    parse_calib,
)

__all__ = [
    "DEFAULT_CALIB_PATH",
    "SCHEMA_VERSION",
    "Calib",
    "CalibError",
    "compute_hash",
    "load_calib",
    "parse_calib",
]
