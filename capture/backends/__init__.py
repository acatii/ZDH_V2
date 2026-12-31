"""采集后端实现集合。

- ``dxgi``：首选（窗口可见性无关）；
- ``gdi``：``BitBltSource`` / ``PrintWindowSource`` 兜底（依赖窗口可见）；
- ``mss``：可选依赖的屏幕抓取兜底；
- ``fake``：脚本化假源，供单测与无硬件环境使用。

导入本包**不会**加载任何原生库：DLL/COM 只在 ``probe`` / ``open`` 时触碰。
"""

from __future__ import annotations

__all__ = ["fake", "gdi", "mss", "dxgi"]
