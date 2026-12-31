"""calib：标定配置的加载与严格校验（运行时只剩只读 dataclass）。"""

from perception.calib.loader import (
    DEFAULT_CALIB_PATH,
    REPO_ROOT,
    SCHEMA_VERSION,
    Calib,
    CalibError,
    ModalTemplateCfg,
    compute_hash,
    load_calib,
    parse_calib,
    resolve_asset,
)

__all__ = [
    "DEFAULT_CALIB_PATH",
    "REPO_ROOT",
    "SCHEMA_VERSION",
    "Calib",
    "CalibError",
    "ModalTemplateCfg",
    "compute_hash",
    "load_calib",
    "parse_calib",
    "resolve_asset",
]
