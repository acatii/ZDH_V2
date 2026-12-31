# 采集与硬件层设计（capture / hardware_shell / firmware / interrupts）

| 项目 | 内容 |
| --- | --- |
| 文档状态 | M0 草案（draft，待 M1 评审冻结） |
| 对齐架构 | V2.1（core / perception / capture / hardware_shell / firmware / ui / consolidator） |
| 撰写角色 | Windows 系统与硬件工程师 |
| 目标平台 | Windows 10 1809+ / Windows 11，含无独显的集显笔记本 |
| 硬件基线 | Leonardo HID 开发板，固件 1.3.1（400ms 看门狗、`ENABLE_HW_ESTOP=0`、`DIAG?` 健康查询） |
| 代码落地 | 本文档只定义契约与策略，M0 不写业务代码 |

---

## 0. 目的、范围与不做的事

### 0.1 目的

本文档冻结四件事的**契约与策略**，作为 M1（骨架实现）与 M3（实机联调）的验收依据：

1. 抓屏插件接口 `FrameSource` 与自动降级链（DXGI → BitBlt → PrintWindow/mss）。
2. 输入让权与安全策略（失焦/真人干预/黑屏/分辨率突变下的"立刻全松键软暂停"）。
3. 硬件安全壳与固件演进（看门狗、幂等去重、统一释放、节流与最长按住保护）。
4. 外置测谎桥接器 `interrupts/` 的抽象接口与两类工作模式。

### 0.2 不做的事

- 不做图像识别算法（属 `perception`）。
- 不做决策逻辑（属 `core/decision`、`core/skills`）。
- 不定义 UI 交互细节（属 `ui`），只定义需要 UI 展示的健康状态字段。
- 不在本文档确定具体键盘映射表（属 `core/contracts` 键位契约）。

### 0.3 全局设计原则

| 原则 | 落地要求 |
| --- | --- |
| 安全优先于产能 | 任何异常一律先进"松键暂停"，再谈恢复；恢复需要满足明确条件 |
| 不抢焦点 | 默认永不调用 `SetForegroundWindow` / `SetFocus` / `AttachThreadInput` |
| 物理真值在固件 | 固件是"键当前是否真的按下"的唯一权威，host 维护的影子状态只做对账 |
| 面向弱机 | 集显笔记本 1080p 下采集开销预算 ≤ 3ms/帧，全程不做整屏深拷贝的重复分配 |
| 幂等可重发 | 所有下行指令携带 `cmd_id`，重发不放大副作用 |
| 分档降级 | 采集、输入、硬件、外部源四条链路各自独立降级，互不阻塞，降级必须有可见报警 |

---

## 1. 采集层：`FrameSource` 契约

### 1.1 线程与缓冲模型（先定骨架）

```
┌──────────────────┐        ┌─────────────────────┐        ┌──────────────────┐
│ 采集线程 (每源 1) │  写 →  │ FrameSlot (容量 = 1) │  读 →  │ core.step() 消费  │
│ grab() 阻塞等待   │ 覆盖   │ 最新帧 + 世代号       │ 非阻塞 │ frame_age 校验    │
└──────────────────┘        └─────────────────────┘        └──────────────────┘
          ↑                                                          │
          └──────────── CaptureSupervisor（健康/降级/重建）←───────────┘
```

硬性约束：

- **采集线程独立**，与 `core.step()` 线程完全解耦；`step()` 永远不等待采集（无帧可用的那一轮直接跳过决策，不发任何指令）。
- **单槽 = 容量 1 = 永远覆盖**。写入方不因消费方慢而阻塞，读取方永远拿到最新帧，绝不排队（避免"积压 5 帧旧画面"导致的决策滞后）。
- 单槽由一把互斥锁保护引用赋值 + 一个 `Condition` 用于可选等待；写路径临界区只做指针交换，不做拷贝。
- 帧缓冲**池化复用**（DXGI staging 纹理池 2~3 张），不在每帧 `malloc`，避免 GC 与内存抖动。
- 帧年龄门限分两档：**精确动作门限** `max_frame_age_ms`（默认 **200ms**）——超过即 `step()` 拒绝基于该帧做出精确坐标类按键决策；**暂停门限** `pause_frame_age_ms`（默认 200ms，降级到兜底后端时放宽到 400ms，见 §1.4）——超过即上报 `L1 软暂停`（见 §2）。

### 1.2 数据结构契约

```python
@dataclass(frozen=True, slots=True)
class Frame:
    """一帧统一格式（BGRA8）的画面快照，只读。"""
    seq: int                 # 每次成功发布 +1（含复用帧），用于观察采集活性
    content_seq: int         # 仅当底层确认"确有新画面"时 +1；复用帧不递增
    ts_qpc: int              # 画面产生的时刻（优先 DXGI LastPresentTime，退化取 grab 前 QPC）
    ts_ready: int            # 写入单槽的时刻
    width: int               # 物理像素
    height: int
    stride: int
    fmt: str                 # 固定 "BGRA8"，多后端统一在此归一
    buf: memoryview          # 池化缓冲，消费方只读，禁止持有跨帧引用
    stale: bool              # True = 底层无新帧，本帧为上一帧复用
    black_suspect: bool      # 稀疏采样判定的疑似黑屏（见 §1.6）
    dpi_scale: float         # 采集时窗口所在显示器 DPI 缩放（1.0 / 1.25 / 1.5 / 2.0）
    client_rect: tuple[int, int, int, int]  # 目标窗口客户区在 output 中的物理像素矩形
    backend: str             # "dxgi" / "bitblt" / "printwindow" / "mss" / "external"
    generation: int          # 后端重建代数；变化即意味着坐标映射可能失效


@dataclass(frozen=True, slots=True)
class SourceHealth:
    """采集源健康，供 supervisor 与 ui 健康面板消费。"""
    state: str               # "ok" / "degraded" / "recovering" / "lost"
    last_error: str | None   # 例："DXGI_ERROR_ACCESS_LOST(0x887A002A)"
    consecutive_failures: int
    rebuild_count: int
    new_frame_age_ms: int    # 距上一次 content_seq 递增的时长（区分"无新帧"与"链路死"）
    grab_ms_avg: float
    grab_ms_p99: float
```

### 1.3 接口定义

```python
class FrameSource(Protocol):
    """抓屏插件契约。实现方只管"拿一帧给我"，降级/重建由 supervisor 决策。"""

    backend: ClassVar[str]   # 唯一名
    priority: ClassVar[int]  # 越小越优先，supervisor 依此排序（dxgi < bitblt < printwindow = mss）

    def probe(self, cfg: "CaptureConfig") -> "ProbeResult":
        """静态可用性探测：不建长连接、不启动线程，用于启动期与回切前的试算。"""

    def open(self, cfg: "CaptureConfig") -> None:
        """建立资源（D3D 设备 / HDC / 句柄）。失败必须抛 CaptureOpenError 并携带错误码。"""

    def grab(self, deadline_ms: int) -> Frame | None:
        """阻塞至多 deadline_ms，返回一帧；失败返回 None 并用 health() 暴露原因。
        实现内部禁止重试整链；一次 grab 只尝试一次，重试交给 supervisor。"""

    def close(self) -> None:
        """幂等释放。必须能在异常路径被重复调用。"""

    def health(self) -> SourceHealth: ...
```

`ProbeResult` 至少包含：`available: bool`、`reason: str`、`hint: dict`（如 `{"output": 0, "hdr": False, "adapter": "Intel UHD 620"}`）。

`CaptureConfig` 至少包含：目标窗口标题/类名匹配规则、`prefer_backend`、`allow_backends`（降级链白名单）、`max_frame_age_ms`、`allow_stale_reuse`、黑屏判定参数、日志级别。**配置文件与运行期都不得在 `allow_backends` 里包含未实现的项**。

### 1.4 各后端实现要点

| 后端 | 原理 | 优点 | 已知失败模式 | 采集开销（1080p，参考） |
| --- | --- | --- | --- | --- |
| `dxgi` | `IDXGIOutput1::DuplicateOutput` 复制**整个 output**，再按 `client_rect` 裁剪 | 不需要窗口可见/前台，失焦可用，GPU 路径 | `ACCESS_LOST`（UAC、全屏独占、模式切换）、最小化后裁剪区变成别的内容、HDR/10bit 格式需转 BGRA8 | 复制+裁剪约 1~3ms（集显取上界）；**M1 实机 1920×1080：avg 6.7ms / p99 13.8ms**（见 §9.3） |
| `bitblt` | `GetDC(hwnd)` + `CreateCompatibleDC` + `BitBlt` | 简单、快 | 窗口被遮挡/最小化/硬件加速窗口常得到黑图或残影；需要窗口在可见区域 | 约 4ms |
| `printwindow` | `PrintWindow(hwnd, hdc, PW_RENDERFULLCONTENT)` | 部分场景可拿到被遮挡内容 | 对 D3D 加速渲染的客户端经常白屏/黑屏；偶发卡在窗口线程（需超时保护） | 5~20ms，抖动大 |
| `mss` | 底层仍是屏幕 `BitBlt` | 依赖成熟、跨版本稳 | 同 `bitblt`：窗口必须在前台可见 | 约 3~6ms |

关键判断：

- **首选 DXGI 的真正理由不是速度，而是"窗口可见性无关"**：复制的是显示器内容，玩家把游戏窗口失焦或部分遮挡时仍可采集。这是"输入让权"策略能成立的前提。
- `bitblt` / `printwindow` / `mss` 三者属于"依赖窗口可见"的兜底路径，**但降级到它们本身不改变安全等级**（M0 拍板，原"强制锁 `L1`"的建议作废）。进入兜底后端时只做三件事，全部属"降级运行"而非"暂停"：
  1. **告警**：`SourceHealth.state=degraded`，UI 常驻显示当前后端名与原因，日志留痕；
  2. **降频**：采集节流到 `degraded_fps`（默认 30fps），把 CPU 预算留给 `perception`；
  3. **放宽新鲜度**：暂停判定用 `pause_frame_age_ms` 由 200ms 放宽到 400ms（仅放宽"是否暂停"，不放宽"精确动作门限" `max_frame_age_ms=200ms`，见 §1.1）。
- 只有在**可观测指标真的不合格**时才升级处置（判据可测，不做主观推断）：
  - 滑动窗口 `fps_window_s`（默认 2s）实测 fps < `min_fps`（默认 15）→ 继续降级到下一后端；全链皆低 → `L1`；
  - 连续黑屏 / 目标窗口失焦 / 最小化 → 本就是 §2.2 的独立触发器，按 §2.2 落级，与"当前用的是哪个后端"无关。
- `printwindow` 必须跑在带超时的独立调用里（必要时用一次性线程 + `abandon` 语义），绝不允许卡住采集线程。
- 统一输出 BGRA8；遇到 10bit/HDR、`DXGI_FORMAT_R10G10B10A2`、`B8G8R8A8_SRGB` 一律在 source 内部转换，不把格式差异泄漏给 `perception`。

### 1.5 单槽缓冲实现约定

- 写侧：`slot.publish(frame)` → 覆盖旧帧、`seq` 自增、`notify_all()`。
- 读侧：
  - `slot.latest(max_age_ms=0)`：非阻塞取最新帧（`max_age_ms=0` 表示不看年龄）。
  - `slot.wait_new(content_seq=last, timeout_ms)`：可选，用于需要"等下一新帧"的调试场景；**生产路径禁止使用**（会让 `step()` 变成被动等待）。
- `latest()` 返回的 `buf` 仅在下一帧发布前有效；消费方若不拷贝就必须在当轮 `step()` 内用完。此约束写进 `perception` 的接口注释。

### 1.6 "无新帧 ≠ 黑屏"判定规则

`AcquireNextFrame` 返回 `DXGI_ERROR_WAIT_TIMEOUT`（0x887A0027）只意味着**桌面画面没有变化**（例如地图静止、人物站立不动），这是正常状态，绝不等同于采集失败，也绝不能据此判定为黑屏。

| 现象 | 判定 | 处理 |
| --- | --- | --- |
| `WAIT_TIMEOUT` | 桌面无变化 | 复用上一帧，`stale=True`、`content_seq` 不变、`seq+1`；继续正常决策（画面确实没变） |
| `last_present_time` 长期不变（如 > 3s）且 `new_frame_age_ms` 持续增长，但目标窗口有 `WM_PAINT`/尺寸变化 | 可疑：可能窗口在被遮挡区或渲染停止 | `degraded`；超过 `stale_suspect_ms`（默认 5s）→ 触发一次 `probe` 重建 |
| `ACCESS_LOST` | UAC 安全桌面 / 全屏独占切换 / 显示模式变更 | 立即 `recovering` 重建（见 §1.7） |
| 稀疏采样判定为黑（16×16 网格下采样，平均亮度 < 阈值 8/255，且方差极低） | 疑似黑屏 | `black_suspect=True`；连续 `black_consecutive`（默认 3）帧仍黑 → `L1` 软暂停 + 报警（不是直接退出） |
| 采集成功但目标窗口尺寸为 0 / `IsIconic` | 最小化 | `Frame` 标记 `client_rect` 无效，直接进 `L1`（见 §2） |
| 目标窗口句柄失效（`IsWindow(hwnd)==0`：窗口被销毁、客户端退出、崩溃） | **目标消失** | `TARGET_GONE` → `L1` 软暂停 + 全松键；**不重建、不降级**（见 §1.7） |
| 目标进程已退出（`OpenProcess` + `GetExitCodeProcess` 判死） | **目标消失** | 同上；这是防御性判定，覆盖句柄复用 / 销毁未完成的极短窗口期 |

**"目标消失"与"链路丢失"必须分开**（本私服掉线就是进程直接消失）：

- `LOST`（`ACCESS_LOST` 等）是"我的链路坏了"，重建/降级有意义，因此走 §1.7 的降级链；
- `TARGET_GONE` 是"要采的东西没了"，换哪个后端都采不到同一个目标，重建/降级纯属浪费。
  若把它当 `LOST` 处理，3 次重建失败后整条链被打死并落 `L2`（一次掉线要人工复位），
  且目标回来后还要等 `min_dwell_s`(10s) + `upgrade_confirm_count`(3 次) 才可能回切；
- 因此 `TARGET_GONE` 的处置固定为三步：**抬触发源（`L1`）→ 作废旧帧与旧几何 → 目标回来后
  强制重建一次（`generation+1`）**。

检出路径有三层，任何一层命中都算检出（全部只读，无抢焦点/无提权）：

| 层 | 位置 | 手段 | 检出延迟 |
| --- | --- | --- | --- |
| 1 | 各后端 `grab` 前 | `IsWindow` + `OpenProcess`（pid 在 `open` 时缓存） | ≈ 1 帧（16ms） |
| 2 | `CaptureCore.poll_target` | 同上 + `find_window` 重新定位，周期 `target_poll_ms`（默认 100ms） | ≤ 100ms |
| 3 | `CaptureCore._seed_target` | `open`/降级/回切成功后记录句柄与 pid，供前两层比对 | 事件驱动 |

亮度的稀疏采样必须复用同一张池化降采样缓冲，成本目标 < 0.2ms。

### 1.7 降级链、重建与回切

**降级顺序**：`dxgi → bitblt → printwindow → mss`。`printwindow` 与 `mss` 同优先级（`priority=30`），由 `capture.prefer_backend` 决定先后。

**重建触发条件（任一命中）**：

1. `DXGI_ERROR_ACCESS_LOST`、`DXGI_ERROR_INVALID_CALL`、`E_DEVICE_REMOVED` 等致命错误码。
2. 目标窗口尺寸变化、`WM_DISPLAYCHANGE`、显示器插拔、DPI 变化（`GetDpiForWindow` 返回值变化）。
3. 输出编号变化（窗口被拖到另一台显示器）。
4. 连续 `grab` 失败 `N=3` 次。

**不属于重建触发条件**：`TARGET_GONE`（窗口/进程消失）。它既不重建也不降级，只抬 `L1`
（见 §1.6）；目标回来后由监督器**强制重建一次**（`generation+1`），把后端缓存的旧句柄、
旧几何、旧像素缓冲一次性作废。

**重建流程**：

```
close() → 等待 0/50/150/400ms 退避 → 尝试 probe+open 同一后端（最多 3 次）
  └─ 成功：generation += 1，清空单槽旧帧，health.state=ok
  └─ 全败：降级到下一后端（仅告警 + 降频，不落 `L1`）→ 若全链失败 → `L2` 硬暂停 + 报警
```

**回切（升级）策略**：每 `upgrade_probe_interval_s`（默认 10s）探测一次更高优先级后端；**连续 3 次探测成功且当前后端已稳定运行 ≥ 10s** 才回切，防止"频繁抖动式来回切"。回切时 `generation += 1`，并强制丢弃上一帧（避免新旧坐标混用）。

**抖动抑制与降级运行参数**：

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `retry_backoff_ms` | `[0, 50, 150, 400]` | 单后端重建退避序列，上限 400ms |
| `rebuild_max_attempts` | 3 | 超过即降级 |
| `upgrade_probe_interval_s` | 10 | 回切探测周期 |
| `upgrade_confirm_count` | 3 | 连续成功次数门槛 |
| `min_dwell_s` | 10 | 最短停留时间 |
| `degraded_fps` | 30 | 兜底后端的采集节流上限 |
| `pause_frame_age_ms` | 200（兜底后端 400） | 触发 `L1` 的帧年龄阈值；与精确动作门限 `max_frame_age_ms` 分开 |
| `min_fps` | 15 | 低于此值继续降级；全链皆低才 `L1` |
| `fps_window_s` | 2 | 帧率滑动窗口 |

### 1.8 为双机采集卡 / 共享内存预留的扩展口

不新增接口方法，只要求两点即可兼容未来扩展：

1. **后端注册表**：`CaptureRegistry.register(source_cls)` + 配置里按名启用。新后端只要实现 `FrameSource` 并声明 `priority`，即可插入降级链任意位置，`supervisor` 无需修改。
2. **外部帧注入源**：预留 `backend="external"` 的实现占位，语义是"从共享内存 / 采集卡读一帧"。其 `ProbeResult.hint` 需含 `{"ipc": "shm", "name": "...", "format": "BGRA8", "fps": 60}`。共享内存帧头约定（草案）：

```
magic(4) | version(2) | width(2) | height(2) | stride(2) | fmt(2)
| content_seq(8) | ts_qpc(8) | ready_flag(4) | crc32(4) | 像素数据(BGRA8)
```

`ready_flag` 用双缓冲交替写入 + 序号奇偶校验，读侧只读"已完成"的那一半，天然无锁。此约定在 M4 前不实现，仅保证 `FrameSource` 不假设帧来自本机 GPU。

---

## 2. 输入让权与安全策略

### 2.1 分级状态机

| 等级 | 名称 | 松键 | 采集 | 允许发指令 | 恢复条件 |
| --- | --- | --- | --- | --- | --- |
| `L0` | 正常 | — | 正常 | 是 | — |
| `L1` | 软暂停 | **是（立即 `release_all`）** | 继续（观察/诊断） | 否 | 触发器消失 + 稳定窗口（默认 500ms）+ 可选自动恢复 |
| `L2` | 硬暂停 | 是（重发 3 次） | 降频（1fps 诊断帧） | 否 | **必须人工确认**（UI 点击或热键），禁止自动恢复 |
| `L3` | 熔断 | 是（重发 3 次 + 关闭串口前最后一发） | 停止 | 否 | 只能重启程序；同时写崩溃日志与现场快照 |

**不变式**：任何进入 `L1/L2/L3` 的动作序列都是"先发 `release_all`，再改状态，再报警"——顺序不可颠倒（先改状态会导致松键指令被自己的状态机过滤掉）。

### 2.2 触发器矩阵

| 触发器 | 检测方式 | 周期 | 落级 | 说明 |
| --- | --- | --- | --- | --- |
| 目标窗口失焦 | `GetForegroundWindow() != target_hwnd` | 每帧（或 100ms） | `L1` | 最常见，必须快；只读焦点，绝不抢回 |
| 真人动键鼠 | `GetLastInputInfo()` 时间戳距今 < `human_input_window_ms`（默认 800ms），且不处于本机 HID 的"自注入豁免窗" | 100ms | `L1` | 见 §2.3 设备来源区分 |
| 真人按 Esc / 暂停热键 | `GetAsyncKeyState` 高频采样 | 50ms | `L2` | `Esc` 一旦按下即硬暂停，需人工恢复 |
| 窗口最小化 | `IsIconic(target_hwnd)` | 100ms | `L1` | 最小化时 DXGI 裁剪区会变成桌面其它内容，禁止采信 |
| **目标窗口/进程消失** | 每帧 `IsWindow(hwnd)` + `OpenProcess`/`GetExitCodeProcess` 存活判定；100ms `find_window` 兜底重新定位 | 每帧 + 100ms | `L1` | 私服掉线/客户端崩溃/玩家关窗：**立刻全松键**；不进降级链，目标回来后强制重建（§1.6）；普通键不会被一直按着 |
| 黑屏/冻结 | §1.6 规则 | 每帧 | `L1` → 持续则 `L2` | 连续 3s 仍黑屏升 `L2` |
| 分辨率/DPI 突变 | `WM_DISPLAYCHANGE` + `GetDpiForWindow` + `client_rect` 比对 | 事件 + 100ms 兜底轮询 | `L1` | 需等画面连续 K=3 帧尺寸一致后才允许恢复 |
| 采集降级到"可见性依赖"后端 | `supervisor` 通知 | 事件 | **不落级**（仅告警 + 降频至 `degraded_fps` + `pause_frame_age_ms` 放宽到 400ms） | M0 拍板：降级本身不暂停；见 §1.4 |
| 采集帧率跌破阈值 | 滑动窗口 `fps_window_s` 实测 fps < `min_fps` | 1s | 继续降级；全链皆低 → `L1` | 兜底后端"跑得慢"才是暂停理由，而非"用了兜底后端" |
| 串口写失败/断连 | `hardware_shell` 上报 | 事件 | `L1` → 2 次内不解则 `L2` | 硬件心跳超 400ms 视为已自动松键 |
| 外部测谎源断连/超时 | §4.4 | 事件 / 1500ms | 依赖程度决定 `L1`/`L2` | 见 §4.4 矩阵 |
| 帧年龄超限 | `frame_age_ms > pause_frame_age_ms` | 每轮 `step()` | `L1` | 不给旧帧做决策 |

### 2.3 真人输入与"自注入"的区分

`GetLastInputInfo()` 是**会话级**最后输入时间，无法区分是键盘、鼠标还是本机注入的 HID 报文。因此：

- host 在每次下发按键指令时记录 `inject_ts`，并维护 `self_inject_grace_ms`（默认 = 指令预期时长 + 80ms）窗口。
- 判定规则：`last_input_ts > inject_ts - 30ms` 且 `now - inject_ts < self_inject_grace_ms` → 视为自注入，不触发让权。
- 窗口外的任何输入（含本机 HID 因时序漂移导致的越界）一律**按真人处理**（宁可误暂停，不可误动作）——这是明确的偏向性取舍。

补充手段（M3 实机验证是否必需）：

- 鼠标移动也纳入判定，但阈值放宽：单次位移 < 3px 且间隔 < 50ms 视为噪声（避免高 DPI 抖动误报）。

### 2.4 焦点策略

- **默认绝不强抢焦点**：全链路禁止 `SetForegroundWindow`、`SetFocus`、`AttachThreadInput`、`BringWindowToTop`。失焦即 `L1`，等用户自己切回来。
- 可选开关 `allow_refocus_foreground`（**默认 False**，仅"无人值守"场景由用户显式开启并二次确认）：
  - 受 Windows 前台锁约束，`SetForegroundWindow` 常被拒；实现需 `IsIconic → ShowWindow(SW_RESTORE)` 后重试，最多 3 次，间隔 200ms；
  - 只允许在 `L1` 且**连续失焦 ≥ `refocus_after_ms`（默认 3000ms）** 时尝试；
  - 每 60s 最多尝试 1 次，失败即放弃并保持 `L1`；
  - 开启时必须写入日志与 UI 常驻提示（"已允许程序拉回前台"），关闭时立即生效。
- 该开关**永不**用于绕过 `L2`（硬暂停必须人工恢复）。

### 2.5 坐标映射与 DPI

- 进程入口（`ui/main` 或启动器）**必须**声明 DPI 感知：`SetProcessDpiAwarenessContext(PER_MONITOR_AWARE_V2)`，且仅在此处做一次；`capture` 只读取结果。漏掉会导致 `client_rect` 是逻辑坐标，鼠标落点系统性偏移——这是最隐蔽的致命缺陷。
- 坐标统一在 `Frame.client_rect`（物理像素）内归一化为 `0.0~1.0`，再由 `hardware_shell` 转 HID 绝对坐标；`generation` 或 `client_rect` 变化时，所有缓存坐标立即失效（必须重算）。
- 多显示器：记录 `monitor_id` + `output_index`，窗口跨屏时按主屏 output 计算并 `L1`（跨屏操作先暂停，等稳定）。

### 2.6 与 UI 运行态 / 让权态 / 测谎态的映射

对齐 [UI_AND_OVERLAY_SPEC.md](./UI_AND_OVERLAY_SPEC.md) §3.4，两套状态不是两套真相，而是**同一事实的两层视图**（安全层定级，UI 层呈现）：

| 本层等级 | UI 运行态 | 说明 |
| --- | --- | --- |
| `L0` | `RUNNING` | 正常 |
| `L1` | `PAUSED`（可自动恢复） | 触发源消失 + 稳定窗口后可回 `L0`；UI 上"让权"徽标亮起 |
| `L2` | `PAUSED` / `ESTOP_LATCHED` | 必须人工点「启动」；`estop.trigger` 直接映射 `ESTOP_LATCHED` |
| `L3` | `ESTOP_LATCHED` + 引擎退出 | 熔断后只能重启程序 |

协同约束：

- UI 的 `lease_lost`（2.5s 无续租）在安全层落 `L1`，并复用同一 `safe_release` 收口（§3.4），不新增一条松键路径。
- UI 的 `estop.trigger` 要求"命令到达后 ≤1 个 step 周期（16.7ms）内生效"，与本层"先 `release_all` 再改状态"的不变式一致：`release_all` 必须是该周期内的第一条下行指令。
- 控制面 `cmd_id`（UI 侧生成，单调自增）与硬件层 `cmd_id`（§3.3）**是两套独立空间**，不得复用同一计数器，否则幂等判定会跨层串味。

---

## 3. 硬件安全壳与固件演进

### 3.1 现状基线（固件 1.3.1）

| 项 | 现状 | 本设计处置 |
| --- | --- | --- |
| 看门狗 | 400ms 内无合法帧则自动全松键 | **保留**，host 心跳 100ms，形成 4 倍余量 |
| `ENABLE_HW_ESTOP` | `0`（无物理急停按钮输入） | **保持 0**；保留常量与代码路径，接线方案见 §3.8 |
| `DIAG?` | 健康查询 | **保留并扩展字段**，1Hz 异步轮询 |
| 幂等 | 无 `cmd_id` | M3 引入，见 §3.3 |
| 统一释放 | 仅依赖看门狗 | M1 起 host 侧统一收口，见 §3.4 |
| 节流 / 最长按住 | 无 | M1 起 host 侧实现，见 §3.5 |

### 3.2 串口链路语义（固件 1.3.1 = ASCII 行协议，已实现）

**基线与实现对齐**：Leonardo 1.3.1 用的是 **ASCII 文本行**，每条以 `\n` 结尾（`\r` 被忽略），
`SERIAL_BAUD=115200`、`LINE_MAX=32`（单行最多 31 个可见字符，超长整行丢弃并回 `E:overflow`）。
实现见 `hardware_shell/ascii_protocol.py`（编码/解析）、`transport.py`（端口 + 固件仿真）、`shell.py`（安全壳）。

| 命令 | 语义 | 回包 |
| --- | --- | --- |
| `D:<key>` | 按下 | 无 |
| `U:<key>` | 松开 | 无 |
| `P:<key>:<ms>` | 定长脉冲（钳 10~1500ms，同键续期不占槽；槽满 8 → 立即释放该键 + `E:pulse_full`） | 无 |
| `R` | 全释放（键盘 + 所有脉冲） | `OK:R`（**唯一**会 ack 的命令） |
| `H` | 心跳保活（刷新固件 400ms 主机静默看门狗） | 无 |
| `V` | 版本查询 | `V:<major>.<minor>.<patch>` |
| `DIAG?` | 只读诊断 | `DIAG fw=.. hw_estop=.. d2_raw=.. fw_wd=.. up_ms=.. pulses=..` |

错误回包：`E:key`（键名无法解析）、`E:proto`、`E:unknown`、`E:overflow`、`E:pulse_full`、`E:physical_estop`。
键名三种写法：单字符（`0x20~0x7E`，大小写有语义）、具名键（`left`/`space`/`f1`/`kp5`/`jump`…）、`#HH`（HID usage，
`0x04~0x77` 或 `0xE0~0xE7`）。**host 必须在编码期拒绝非法键名**：固件对未知键回 `E:key` 且什么也不做，
若 host 已把它记进影子态，就会出现"以为按住了、其实没按"的静默失步。

- **单向串行化**：所有下行指令进入 `hardware_shell` 的**单写线程 + 有界队列（容量 32）**，队列满时**优先保留 `release_all`**，
  其余丢最旧；串口 IO 只在该线程内发生，`send()` 只入队（绝不阻塞 60Hz 闭环）。
- **无魔数、无 CRC**：1.3.1 没有帧头与校验，"行尾即边界"。丢字节只能靠**业务幂等**（`R`/`H`/`DIAG?` 天然幂等）
  与"心跳空窗后影子态作废"收敛，不能靠重发求确认（`P:` 重发只会延长脉冲）。
- **连接**：Leonardo 的 COM 口在打开时可能因 DTR 复位而短暂消失（bootloader 重枚举）。连接逻辑必须容忍
  "打开后 500ms 内读到 EOF"，按 3 次、间隔 1s 重连；重连期间 `L1`。**M2 未实现重连**（见 §12 未验证项）。
- **二进制帧（`MAGIC`/`LEN`/`TYPE`/`CMD_ID`/`CRC16`）= 固件 1.4 提案，已暂缓**：需重新烧录 + 整轮回归，
  且 1.3.1 现网可用。§3.3 / §3.5.1 / §3.5.2 中依赖 `cmd_id` / `renew_hold` 的描述一律视为 **1.4 计划**，
  不得当作现状实现（逐条差异见 §11）。

### 3.3 `cmd_id` 幂等去重

> **现状（1.3.1）**：线上**没有** `cmd_id`、没有逐条 ACK、没有 8 位去重位图（见 §11.2）。
> host 侧 `cmd_id` 只用于审计、回执对齐与日志；其中**降级指令**的 `cmd_id` 由
> `hardware_shell.dispatch.CommandIdAllocator` 单调独立发号，**绝不复用原指令 id**（详情见 §12.2）。
> 以下为 1.4 计划。

- host 生成 `cmd_id`：`uint16` 单调递增，到 65535 回绕到 0。
- 重发规则：ACK 超时（默认 `ack_timeout_ms = 50`）→ **原 `cmd_id` 原样重发**，最多 2 次；仍失败 → `L1` 并上报。
- 固件侧去重：维护 `last_acked_id` + 8 位位图（覆盖最近 8 个 id，处理乱序/回绕）。命中已执行 id → **只回 ACK，不重复执行**，状态码 `duplicate`。
- 语义：`key_tap` / `mouse_click` 等**非幂等**动作只能依赖 `cmd_id` 保证"不放大"；`release_all`、`ping`、`diag` 天然幂等，但仍需携带 `cmd_id` 以便 ACK 对齐与耗时统计。

### 3.4 统一 `release_all` 收口

四条路径必须走同一个函数 `safe_release(reason)`，禁止各处自行拼报文：

| 路径 | 触发 | 保证手段 |
| --- | --- | --- |
| 正常退出 | UI 关闭 / `atexit` / `SIGINT` | `atexit` + try/finally；退出前 `release_all` → 等待 ACK ≤ 100ms → 关串口 |
| 未捕获异常 | 顶层 `except BaseException` | 捕获 → `safe_release("uncaught")` → 写崩溃日志 → 退出码非 0 |
| 主线程卡死 | 心跳线程发现 `step()` 心跳缺失 > 500ms | 心跳线程直接 `safe_release("hang")` + `L3` |
| 进程被强杀 / 崩溃无法执行 Python | **固件 400ms 看门狗** | 唯一兜底，因此 400ms 不可放宽 |

`safe_release` 的实现要求：

- **不看 ACK 直写**，连续发送 3 次 `R`、间隔 20ms（串口乱序/丢字节的容错），随后异步等 `OK:R`，不等结果。
- 重复调用幂等（内部 `_released` 标志 + 500ms 内去重）。
- 不得在锁内做串口 IO（避免死锁）。

**已实现（`hardware_shell/shell.py::AsciiShell.release_all / close`）**：连发 3 次 `R`（间隔 20ms）→
尝试读 `OK:R` → 影子态立刻清空；`close()` 的**最后一步之前**必定先走这条路径，然后才关端口；
`release_all` 500ms 内重复请求直接返回。上下文管理器与 `install_atexit()` 都能触发同一收口。
- 可选 supervisor：若后续引入独立守护进程，则守护进程通过命名事件（Named Event / 心跳文件 `mtime`）监控主进程，发现心跳停止 500ms 后**自行打开串口**发 `release_all`。此方案与固件看门狗双保险，M3 评估是否需要（成本：串口独占会导致主进程重连）。

### 3.5 发键节流与 Longest-Hold 保护

**节流参数（建议默认值，需 M3 实机标定）**：

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `min_cmd_gap_ms` | 15 | 任意两条下行指令最小间隔 |
| `key_hold_min_ms` | 35 | 短于此的按下可能被游戏轮询漏掉 |
| `key_hold_max_ms` | 1200 | 仅约束**普通键**；可续租键（移动/蓄力）走 `renew_gap_ms` |
| `renew_gap_ms` | 500 | `renew_hold` 续租周期（= 固件 3000ms 窗口 / 6） |
| `charge_grace_ms` | 800 | 蓄力声明时长之外的宽限，计入固件 `hold_deadline` |
| `cmd_rate_limit` | 20 次/s，滑动窗口 1s | 超限告警 + `L1` |
| `action_rate_limit` | 6 次/s（技能类） | 防止 FSM 抖动刷技能 |
| `queue_capacity` | 32 | 满则丢最旧（`release_all` 例外） |

**Longest-Hold 保护（M0 拍板：三层计时 + 续租续命）**

三层计时互相独立，谁先到期谁生效，**不合并、不互相信任**：

| 层 | 位置 | 计时对象 | 超时行为 | 是否可配 |
| --- | --- | --- | --- | --- |
| 链路级 | 固件 | 400ms 内无任何合法帧 | 全键强松 + 进 safe 态，`watchdog_trips += 1` | **不可放宽**（§3.6） |
| 单键级 | 固件 | 每个已按下键的 `hold_deadline` | 只松该键，上报 `watchdog_reason=hard_max` | **不可下调、不可关闭**（`FW_KEY_HARD_MAX_MS = 3000`） |
| 业务级 | host | 影子态 `held[key]` | 普通键超 `key_hold_max_ms`（1200ms）→ `key_up` | 可配 |

具体规则：

- **普通键**：host 维护 `held: dict[key, HoldState]`，每 50ms 巡检，`now - press_ts > key_hold_max_ms` 且未登记为可续租 → 立即 `key_up`，记 `longest_hold_trip`。
- **可续租键**（移动键、蓄力键）：host 不用固定时长判死，改为检查"最近一次续租时刻"：`now - last_renew_ts > renew_gap_ms * 2`（默认 1000ms）→ 立即 `key_up`。即 host 自己先认输，**不把兜底责任推给固件的 3000ms**。
- **固件单键 `hold_deadline` 的赋值**：按下时置 `now + min(expect_hold_ms + charge_grace_ms, FW_KEY_HARD_MAX_MS)`；此后每收到一次该键的 `renew_hold`，重置为 `now + FW_KEY_HARD_MAX_MS`。这样**超过 3s 的蓄力不需要放宽固件硬上限**，而是靠续租把窗口一段段推到未来。
- 两条释放路径必须可从日志区分：`reason=host_expire`（host 主动到期）与 `reason=hard_max`（固件兜底触发）——后者出现即代表 host 续租链断了，属需要复盘的安全事件。

### 3.5.1 续租（`renew_hold`）机制

- **语义**：仅延长"已按下键"的合法按住窗口，**不产生新的按下动作**，因此天然幂等（同 `cmd_id` 重发安全）。
- **驱动者**：`hardware_shell` 内部的独立 tick（默认 **500ms**），扫描 `renewable` 集合（由 `movement=True` 或 `expect_hold_ms > 0` 登记时加入），逐个发 `renew_hold`。**不依赖 FSM 心跳**：FSM 只声明"要按多久"，续命由 `hardware_shell` 负责——这样 FSM 卡顿不会导致蓄力中断，也避免 FSM 高频写串口。
- **预算**：500ms 周期 / 3000ms 窗口 = 6 次机会，连续丢 2 次仍不触发强松；与 400ms 链路看门狗不冲突——100ms `ping` 保链路存活，500ms `renew_hold` 保单键窗口。
- **正常收口**：`expect_hold_ms`（或移动意图）用尽后由 `hardware_shell` 主动 `key_up`；固件 3000ms 只作兜底。
- **容错**：对未按下或已松开的键收到 `renew_hold` → `rejected_stale`，不报错、不重试、不重复续租。
- **与节流的关系**：续租走同一写队列，但优先级低于 `release_all`、高于普通动作；队列满时**先丢普通动作、保续租**（丢续租会直接把键送进 `hard_max`）。

### 3.5.2 N3：`charge_keys` ↔ `movement` / `expect_hold_ms` 的映射（ASCII 等价表达）

**结论：1.3.1 上不通新增 wire 字段；`FLAGS` / `HOLD_MS` / `renew_hold` 全部暂缓到固件 1.4。**
三类键在 ASCII 协议下的等价实现如下（实现见 `hardware_shell/shell.py`）：

| # | 键类别（配置来源） | `ShellCommand` 字段取值 | 线上表达（1.3.1） | host 侧兜底 |
| --- | --- | --- | --- | --- |
| 1 | 普通键（不在 `movement_keys`，也不在 `charge_keys`） | `desired_holds` 含该键、`max_hold_guard_ms=0` | `D:<key>` / `U:<key>` 差分下发 | `key_hold_max_ms`（默认 1200ms）到期即 `U:`，记 `host_guard_trips` |
| 2 | 移动键（`keymap.movement_keys`） | `desired_holds` 持续含该键（FSM 每帧重申） | 同上，**线上无区别** | 同上；影子态保证不重复 `D:`，因此"持续移动"只是一条长期 hold |
| 3 | 蓄力键（`skills[].charge_keys` 命中） | `hold_exempt_keys ⊆ charge_keys ⊆ desired_holds` + `max_hold_guard_ms ∈ (0, 3000]` | 同上，**线上无区别** | guard 值即 host 侧按住上限（`_effective_guard_ms`）；**豁免不免上限**——固件没有单键计时，host 上限是唯一兜底（§11.5 风险 1） |

关键约束：

- **豁免必须由指令显式声明**（`hold_exempt_keys` 非空且 `max_hold_guard_ms > 0`，构造期强校验）；
  安全壳不接受"隐式白名单"，且**不因豁免而取消上限**——1.3.1 没有固件侧 `hold_deadline`，
  一旦按豁免放行就等于把"卡键无上限"装回来。
- **重申即续命（1.3.1 没有 `renew_hold` 的等价物）**：上层每帧重申同一 `desired_holds`，
  安全壳就把该键的 host 侧上限**往后推**（`_plan` 里对所有仍被持有且被重申的键重置 deadline）；
  只有"没人再重申"的孤儿 hold 才会到期强松。若做成"按下那一刻起算死"，持续移动会每 1.2s
  被松一次再按回来，游戏里表现为角色一顿一顿地走。
- **>1500ms 的蓄力不能用单条 `P:`**（固件钳到 1500ms），且 `D:` 长按无固件兜底。正确做法是**拆段**：
  由 skills 侧把长蓄力拆成若干 `D:`/`U:` 段（或 ≤1500ms 的 `P:` 序列），而不是上调任何上限。
- **版本协商**：`V` 是 1.3.1 上唯一可用的能力探测；若未来固件支持 `FLAGS`/`renew_hold`，由
  `ShellConfig.expected_fw_version` + `health().fw_mismatch` 触发能力分支，**不支持时绝不发未知命令**
  （1.3.1 会回 `E:unknown`，等于静默丢失一条指令）。

### 3.6 心跳与看门狗（1.3.1 现实版）

- host → 固件：`H` 每 **100ms**（`ShellConfig.heartbeat_ms`，= 400ms / 4），由**独立写线程**发送，
  不依赖 `step()` 是否在动作，因此 `step()` 卡死也不会导致看门狗误触发（反而正是我们要它保命的场景）。
- 固件：400ms 内无**任意合法行** → 全释放一次；**没有 safe 锁定态**（下一条合法行立即恢复执行），
  也**不主动上报**（源码刻意不打印，避免主机疑似已死时写串口阻塞）。
- host 侧等价物（固件不给 `pong`、不给 `watchdog_trips`，只能自算）：
  - "链路是否活着" = 写成功 + 心跳空窗：`now - last_write_at > 400ms` 即判定"固件必然已全松"，
    `heartbeat_gap_trips += 1`、**作废影子态**并补发 `R`（`shell.py::_check_heartbeat_gap`）。
    不这么做的后果是致命失步：host 以为键还按着、不再发 `D:`，而游戏里角色早停了。
  - `DIAG?` 的 `fw_wd` 是**当前锁存位**，绝不参与计数（固件没有计数器，见 §11.4）。
- 心跳必须与动作走**同一写队列/同一把锁**，保证"最后一条心跳即最后一条动作"的顺序；串口写失败只记
  `health().link_down`，绝不抛回 60Hz 安全路径。
- 1.4 计划：`ping` / `PONG(uptime_ms)`、`watchdog_trips` 计数器、主动上报（见 §3.8）。

### 3.7 `DIAG?` 健康查询

- 频率 1Hz，**异步**：发出后不等待，响应到达后更新 `ShellHealth` 快照，供 UI 与自动化测试读取。
- 禁止在动作路径上同步等待 `DIAG?`。
- 建议响应字段（对上），并新增（标注 * 为本次新增）：

| 字段 | 说明 |
| --- | --- |
| `fw_version` | "1.3.1" |
| `uptime_ms` | 上电时长 |
| `watchdog_trips` | 看门狗触发次数（累计） |
| `last_cmd_id` | 最后执行的 `cmd_id` * |
| `key_mask` | 当前按住位图（物理真值） |
| `queue_depth` | 固件侧缓冲占用（如有）* |
| `uart_error_count` | CRC 错/溢出计数 * |
| `estop_engaged` | 恒 `False`（`ENABLE_HW_ESTOP=0`），字段保留 * |
| `reject_reason` | 最近一次被拒原因（节流/过期/未知命令）* |

**对账机制**：host 每 500ms 将 `key_mask` 与影子 `held` 对比，不一致 → **以固件为准**重建影子状态；若差异持续 2 个周期 → `L1` + `safe_release` 重建。

### 3.8 固件演进路线（1.3.1 → 1.4 建议）

| 项 | 优先级 | 说明 | 兼容性 |
| --- | --- | --- | --- |
| 扩展 `DIAG?` 字段 | 高 | 见 §3.7，只增字段不改既有位置 | 向后兼容 |
| `cmd_id` 去重（含 8 位位图） | 高 | 需与 host 同时升级 | **协议变更**，需版本协商 |
| `FW_KEY_HARD_MAX_MS` 硬上限 | 高 | 单键 3000ms 兜底；**不下调、不关闭**，>3s 蓄力靠 host 500ms `renew_hold` 续命（§3.5.1） | host 无感 |
| `renew_hold` 命令 + `FLAGS` / `HOLD_MS` 字段 | 高 | N3 结论：必须新增，见 §3.5.2；帧结构不变（`LEN` 已够） | **协议变更**，与 `cmd_id` 同批次 |
| 主动上报异常（看门狗/溢出） | 中 | 减少轮询依赖 | 需 host 支持未知帧忽略 |
| `ENABLE_HW_ESTOP=1` 可选支持 | 低 | 需硬件接线：按钮一端接 GND、一端接指定引脚，内部上拉、低电平有效；按下后固件立即全松键并锁定至重新上电 | 默认关闭，需显式编译开关 |
| 相对/绝对鼠标模式切换 | 中 | 绝对模式受 Windows 指针精度影响（见 §5 风险），需实机标定 | 描述符变更需重新烧录 |

固件升级的强制要求：**同一时间段只允许一个 host 占用串口**；升级前必须 `release_all`；`hw_version` 上报用于 host 做能力协商（不支持 `cmd_id` 的固件走兼容分支，但仅允许 `L1` 跑观察模式）。

---

## 4. 外置测谎桥接器：`interrupts/` 抽象

### 4.1 定位

`interrupts` 是**外部决策源**的接入层：外部设备（测谎/校准/外部控制器）可以"给出目标坐标"或"仅要求本机停手"。它不是新的事实来源，只是**一个可插拔、可降权的输入通道**。

### 4.2 抽象接口

```python
class InterruptSource(Protocol):
    """外部中断源。传输无关（串口/TCP/共享内存/UDP 均可实现）。"""

    name: ClassVar[str]
    mode: ClassVar[Literal["pointer_provider", "observe_only"]]

    def probe(self) -> "ProbeResult": ...
    def open(self, cfg: "InterruptConfig") -> None: ...
    def poll(self, timeout_ms: int) -> "InterruptEvent | None": ...   # 非阻塞优先
    def capabilities(self) -> "InterruptCapabilities": ...
    def health(self) -> "InterruptHealth": ...
    def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class InterruptEvent:
    kind: str          # "point" / "stop" / "pause" / "resume_req" / "heartbeat"
    ts_qpc: int
    seq: int           # 外部源单调序号，用于丢包/乱序判定
    x_norm: float | None = None   # 0..1，相对 client_rect
    y_norm: float | None = None
    click: str | None = None      # None / "left" / "right"
    confidence: float | None = None
    generation: int | None = None # 外部源记录的画面世代，不匹配即丢弃坐标


@dataclass(frozen=True, slots=True)
class InterruptCapabilities:
    emits_pointer: bool       # 是否会吐坐标
    owns_pointer: bool        # 是否自己控鼠（True 则本机必须禁用鼠标通道）
    can_request_resume: bool  # 是否允许请求解除暂停（默认 False）
    max_rate_hz: int          # 坐标最大频率，host 据此限速
```

事件语义：

- `point`：一个目标点（+可选点击意图）。host 负责节流、限幅、去重（同一 `(x,y)` 在 `dedup_ms=50` 内重复 → 丢弃）。
- `stop`：请求 `L2`（硬暂停）。**单向**：外部源可以停，不能解除。
- `pause`：请求 `L1`（软暂停，可自动恢复）。
- `resume_req`：仅在 `capabilities.can_request_resume=True` 且配置允许时，降级为"提示 UI，等待人工确认"，**不得自动解除 `L2`**。
- `heartbeat`：保活，超时判定依据。

### 4.3 两种模式

| 维度 | Mode A `pointer_provider`（只吐坐标，本机控鼠） | Mode B `observe_only`（外部自控鼠，仅监听退出） |
| --- | --- | --- |
| 鼠标由谁动 | 本机 HID | 外部设备 |
| 本机 HID 鼠标通道 | 启用 | **禁用**（固件侧不响应鼠标命令，`capabilities.owns_pointer=True` 时强制） |
| 键盘 | 本机可发 | 本机可发（按配置；最保守可全禁） |
| 坐标来源 | 外部源唯一权威 | 不使用 |
| 断连影响 | 无法继续操作 → `L2` | 仅失去"停止信号"能力 → `L1` + 报警（见 §4.4） |
| 安全边界 | 外部坐标必须经范围校验 + 限幅 + 节流 + `generation` 校验 | 外部 `stop` 最高优先级；`owns_pointer` 时本机不得发送任何鼠标报文 |

**单一坐标源仲裁**：同一时刻只允许一个坐标权威。若 `core` 的 FSM 与 Mode A 外部源同时要控鼠，按配置的 `pointer_authority`（`"fsm"` / `"interrupt"`）二选一，切换需要 `L1` 过渡 + 500ms 稳定窗口；**不允许两者同时下发**（否则必然产生对抗性抖动）。

### 4.4 降级与报警矩阵

| 情形 | Mode A | Mode B |
| --- | --- | --- |
| 未配置/未接入 | 不启用，正常运行 | 同左 |
| 断开连接（EOF/RST） | 立即 `L2` + 报警（无法控鼠） | `L1` + 报警 |
| 心跳超时（> 1500ms） | `L2` | `L1` |
| 事件乱序/`seq` 回退 | 丢弃 + 计数；连续 10 次 → `L1` | 丢弃 + 计数 |
| 坐标越界/`generation` 不匹配 | 丢弃该点，累计 3 次 → `L1` | 不适用 |
| 频率超 `max_rate_hz` | 丢弃超出部分（不报警） | 不适用 |

**不对称降级的理由**：Mode A 下外部源是操作的必要条件，失去它等于失去手脚；Mode B 下外部源只是"刹车"，失去刹车不等于必须停车，但必须让人知道刹车没了——因此 `L1` + 醒目报警。

### 4.5 安全边界（硬性）

1. 外部输入一律视为**不可信**：范围校验、`NaN/inf` 拒绝、超频丢弃、必要时限幅；**绝不把外部坐标直接拼进 HID 报文**。
2. 外部源**只能加严，不能放宽**：可触发 `stop/pause`，不可触发 `resume`（除非双重显式配置 + 人工确认）。
3. `interrupts` 不得持有串口句柄；它通过 `hardware_shell` 的接口间接动作，保证节流/幂等/影子状态制服统一。
4. 所有外部事件必须落盘（环形缓冲 200 条），用于事故复盘。

---

## 5. 对 `core/contracts.py` 中 `ShellCommand` / `ShellFeedback` 的补充建议

> 说明：当前仓库为空工程，`core/contracts.py` 尚未创建。以下为**建议草案**，供 M1 与 core 负责人对齐后定稿；字段命名以 core 最终定稿为准，但**语义要求不变**。

### 5.1 `ShellCommand` 建议字段

| 字段 | 类型 | 必填 | 作用（为什么必须有） |
| --- | --- | --- | --- |
| `cmd_id` | `int` (uint16) | 是 | 幂等键 + ACK 对齐；重发不放大副作用 |
| `kind` | `Literal[...]` | 是 | 建议值：`key_down` / `key_up` / `key_tap` / `renew_hold` / `mouse_move` / `mouse_down` / `mouse_up` / `mouse_click` / `wheel` / `release_all` / `ping` / `diag`。把 `renew_hold`（§3.5.1）、`release_all`、`ping`、`diag` 升为一等公民，避免"伪按键"表达 |
| `payload` | `dict` | 否 | 参数（键名、坐标 `x_norm/y_norm`、按钮、滚轮量） |
| `ts_ms` | `int` | 是 | host 单调时钟；用于时延统计与"过期丢弃" |
| `deadline_ms` | `int \| None` | 否 | **过期即丢弃**；防止暂停恢复后把 3 秒前的按键补偿性打出去 |
| `expect_hold_ms` | `int` | 否 | `charge` 蓄力声明时长（`skills[].charge_keys` 命中时必填）；登记进 `renewable`，由 `hardware_shell` 500ms 续租至用尽，见 §3.5.2 |
| `movement` | `bool` | 否（默认 False） | 是否为合法移动键（`keymap.movement_keys`），登记进 `renewable` 走续租而非固定 `hold_max`；**必须显式声明** |
| `priority` | `int` | 否 | `release_all` 最高（建议 0），普通动作 100；队列满时按优先级驱逐 |
| `expect_ack` | `bool` | 否 | `release_all`/`ping` 可为 False（best-effort） |
| `generation` | `int` | 否 | 采集世代；坐标类指令与该帧 `generation` 不一致即拒绝（防 DPI/分辨率变化后错位） |
| `source` | `str` | 否 | `"fsm"` / `"interrupt"` / `"safety"`，用于单一坐标源仲裁与审计 |

### 5.2 `ShellFeedback` 建议字段

| 字段 | 类型 | 作用 |
| --- | --- | --- |
| `cmd_id` | `int` | 回显匹配（**没有它就谈不上幂等**） |
| `status` | `Literal[...]` | 建议值：`ok` / `duplicate` / `rejected_throttle` / `rejected_stale` / `rejected_unsafe` / `uart_error` / `unknown_cmd` / `timeout` |
| `key_mask` | `int` | 固件实际按住位图（物理真值），用于影子状态对账 |
| `fw_version` | `str` | 能力协商（是否支持 `cmd_id`） |
| `uptime_ms` | `int` | 判断是否发生意外复位（重启后 uptime 变小） |
| `watchdog_trips` | `int` | 安全事件计数 |
| `uart_error_count` | `int` | 链路质量趋势 |
| `estop_engaged` | `bool` | 恒 False（基线），字段保留以便未来开启 |
| `reject_reason` | `str \| None` | 便于定位"为什么这个键没生效" |
| `latency_ms` | `int` | host 侧计算（发送→ACK），不要求固件返回 |

### 5.3 建议同时增补的类型（如 core 认可）

- `ShellHealth`：`connected`、`port`、`last_pong_age_ms`、`reconnect_count`、`queue_depth`、`shadow_mismatch`（影子状态与 `key_mask` 是否一致）。
- `SafetyLevel` 枚举：`L0/L1/L2/L3`，由 `core` 持有、`capture` / `hardware_shell` / `interrupts` 均可**上报触发器**但只有安全模块能改等级。
- `HeldKeyShadow`：`{key: HoldState(press_ts, hold_deadline, renewable, last_renew_ts)}` + `renew(key)` + `expire_scan()`，供 §3.5 / §3.5.1 复用。

### 5.4 不建议放进 contracts 的东西

- 串口帧的字节格式（CRC/魔数）——属 `hardware_shell` 私有实现细节，contracts 只描述语义。
- 具体键位映射表内容——建议独立成 `core/keymap.py`，contracts 只引用 `KeyName` 类型。

---

## 6. M1 / M3 需负责人提供的旧固件参考文件清单

> 以下清单只用于**参考与回归对比**，不复制旧代码结构。未能提供的项需在 M1 评审时明确替代方案，否则对应验收项无法闭环。

| # | 文件/资料 | 用途 | 缺失后果 | 优先级 |
| --- | --- | --- | --- | --- |
| 1 | 固件 1.3.1 主 sketch（`.ino`）与全部依赖文件 | 确认看门狗实现、键位编码、safe 状态机细节 | 无法确认 400ms 语义与恢复条件，只能按文档推断 | P0 |
| 2 | 编译/烧录配置（`platformio.ini` 或 Arduino 板卡配置、库版本清单） | 保证可复现编译出同一基线 | 无法复现基线固件，M3 回归失去参照 | P0 |
| 3 | 串口协议定义（旧 host 侧协议常量与解析代码） | 对齐帧格式、键编码、既有命令集 | 需重定义协议，固件与 host 可能对不上 | P0 |
| 4 | 1.3.1 编译产物（`.hex` / `.bin`） | 灰度回滚与行为对比 | 出问题时无法快速回退到已知可用版本 | P0 |
| 5 | `DIAG?` 实际响应样例（串口抓包文本） | 校验字段顺序、单位、分隔符 | 解析器只能靠猜，易出隐性错位 | P1 |
| 6 | 键位映射表（VK ↔ HID usage，含鼠标按钮/滚轮编码） | 与 `core/keymap` 对齐；避免"按错键"类致命缺陷 | 需重新标定，耗时且有误配风险 | P1 |
| 7 | 看门狗与 `ENABLE_HW_ESTOP` 相关代码分支 + 接线说明/原理图 | 确认当前硬件是否有急停输入、引脚占用 | 无法评估未来开启 `ESTOP=1` 的可行性 | P1 |
| 8 | 旧的安全壳参数（节流阈值、最长按住、重发策略） | 复用已被实机验证的经验值 | 本文默认值需全部重新标定 | P1 |
| 9 | 实机串口日志样本（正常/丢包/重连/看门狗触发场景） | 构造仿真器与断连测试用例 | 无法做离线回归，只能靠实机试错 | P2 |
| 10 | 旧坐标映射与 DPI 处理代码（如存在） | 复用踩坑结论（指针加速、绝对模式精度） | 可能重犯已知偏移问题 | P2 |
| 11 | 已知问题清单 / 踩坑记录（issue、注释、聊天结论） | 避免重复踩坑 | 会重走弯路 | P2 |
| 12 | 烧录与驱动说明（COM 口识别、bootloader 复位窗口、驱动包） | 面向"完全不懂电脑"的用户做一键部署 | 安装体验不可控 | P2 |
| 13 | 固件 CHANGELOG（1.0 → 1.3.1） | 理解每项防护的由来与取舍 | 演进路线可能误删必要防护 | P3 |

M1 只要 #1 ~ #4 即可开工（写仿真器 + 协议层骨架）；#5 ~ #8 在 M3 实机联调前必须到位。

---

## 7. 风险、失败表现与回滚

| 改动 | 风险 | 失败表现 | 回滚方式 |
| --- | --- | --- | --- |
| 首选 DXGI 复制 | 独占/抢占模式下 `ACCESS_LOST` 频繁 | 采集断续、`degraded` 告警 | 配置 `prefer_backend="bitblt"`（告警 + 降频，**不锁安全等级**），或 `allow_backends=["bitblt","mss"]` |
| 单槽覆盖策略 | 消费慢时丢帧（设计如此，非缺陷） | `step()` 看到帧间隔变大 | 无需回滚；调高 `max_frame_age_ms` 会牺牲实时性，不建议 |
| 失焦即软暂停 | 频繁切窗导致"总是暂停" | 用户感觉程序不工作 | 可调 `human_input_window_ms` / 关闭 `refocus`；**不建议关闭失焦让权** |
| DPI 感知声明 | 声明后所有窗口尺寸变物理像素，旧逻辑坐标失效 | 鼠标落点系统性偏移 | 移除 `SetProcessDpiAwarenessContext`（并接受模糊），同时 `L1` |
| 固件 1.4（`cmd_id`） | 协议不兼容，新旧错配 | 指令全被 `unknown_cmd` | 保留 1.3.1 分支：`fw_version` 不匹配则走兼容模式（仅 `L1` 观察）；可烧回 #4 的 1.3.1 产物 |
| `FW_KEY_HARD_MAX_MS` | 续租链断导致长按被固件兜底释放 | `reason=hard_max` 日志、蓄力被截断 | 排查 `renew_hold` 队列与串口丢包；调 `renew_gap_ms`（不调固件上限）。**上限不下调、不关闭** |
| 蓄力续租开销 | 500ms 周期占用写队列带宽 | 高动作密度时挤占普通指令 | 续租优先级低于 `release_all`、高于普通动作；必要时把 `renew_gap_ms` 提到 700ms（仍 < 3000/2） |
| 鼠标绝对模式 | Windows 指针精度/缩放导致非线性 | 点击偏移随屏幕位置变化 | 切换到相对模式（相对位移闭环校正）；或结合 `generation` 校验丢弃过期坐标 |
| 外部测谎源接入 | 外部设备失控/误报 | 误暂停、误移动 | 断开即降级（§4.4）；`pointer_authority="fsm"` 强制本机唯一权威 |

所有涉及固件的改动必须满足：**先备份当前 hex、再烧录、再跑 10 分钟看门狗与 `DIAG?` 回归**；烧录失败时通过 bootloader 复位窗口重新烧录回 1.3.1。

---

## 8. 待确认问题（M0 评审时逐条拍板）

1. `allow_refocus_foreground` 是否进入首个可用版本？（建议：进配置但不进 UI 首屏，默认关闭）
2. `charge` 分层标定（M3）：哪些技能需要 > 3s 蓄力、`expect_hold_ms` 上限定多少、`renew_gap_ms=500` 在实机丢包下是否够（见 §3.5.2）。
3. 固件 1.4 是否允许一次性做协议不兼容升级？（建议：允许，但 host 必须支持 1.3.1 兼容分支；N3 已确认 `FLAGS`/`HOLD_MS`/`renew_hold` 必须新增）
4. `interrupts` 的传输方式首选串口还是 TCP 共享内存？（取决于外部设备形态，需负责人确认）
5. `pointer_authority` 默认值：`"fsm"` 还是 `"interrupt"`？（建议 `"fsm"`，外部源需显式夺权）
6. 是否需要独立 supervisor 进程做"进程崩溃后释放硬件"双保险？（成本：串口独占引发重连逻辑）
7. 键位映射是否允许用户自定义？若允许，`movement` 白名单如何保证不被滥用（建议：移动键白名单不可由用户自由添加）。

---

## 9. M1 实现附注与实机记录（capture/）

> 本节记录**代码落地后的实际情况**，与前面的设计条目不冲突时以本节实测为准；冲突处已在对应章节标注。

### 9.1 落地文件与职责

| 文件 | 职责 | 状态 |
| --- | --- | --- |
| `capture/frame.py` | `FrameSource` 协议、`RawFrame`/`CapturedFrame`/`FrameSurface`/`BufferPool`、`GrabResult` 三态、`ProbeResult`/`SourceHealth` | 完成 |
| `capture/config.py` | `CaptureConfig` / `SafetyConfig` 全参数与构造期校验（双阈值、fps 判据、退避、回切） | 完成 |
| `capture/registry.py` | 后端注册表、按 `(priority, 白名单序)` 排序、探测隔离、`build_default_registry()` | 完成 |
| `capture/supervisor.py` | `measure_luma`/`is_black_surface`、`CaptureCore`（纯逻辑）、`CaptureService`（线程壳 + `core.slots.LatestSlot`） | 完成 |
| `capture/safety.py` | L0~L3 状态机、`Trigger` 固定分级、动作编排（升档首动作必为 `RELEASE_ALL`）、拉回前台闸门 | 完成 |
| `capture/win32.py` | 窗口定位、客户区物理矩形、DPI、前台/最小化、`GetLastInputInfo`、**目标存活探测（`check_target`/`process_alive`/`window_pid`）**、GDI/DC 声明 | 完成（只读，无抢焦点调用） |
| `capture/backends/dxgi.py` | ctypes 直调 D3D11 + Desktop Duplication（无第三方依赖） | 完成，实机验证（见 9.3） |
| `capture/backends/gdi.py` | `BitBltSource`（次选）、`PrintWindowSource`（兜底，带 120ms 放弃超时） | 完成，BitBlt 实机验证 |
| `capture/backends/mss.py` | 可选依赖兜底 | 完成，探测验证 |
| `capture/backends/fake.py` | 脚本化假源（黑屏/失焦/掉帧/分辨率/DPI/失败/丢失/**目标消失**/抛异常） | 完成 |
| `tests/test_m1_capture_*.py` | 帧与判据、状态机、监督器、服务线程、Windows 实机冒烟（不可用即 skip） | 完成，全绿 |

### 9.2 与本文档的对应关系（实现取舍）

| 文档条目 | 实现方式 |
| --- | --- |
| §1.1 单槽容量 1 | 直接复用 `core.slots.LatestSlot`，未另造队列；`CaptureService.slot` 即该单槽 |
| §1.2 元信息严格对齐 `FramePacket` | `CapturedFrame.packet` 逐字段构造 `FramePacket`；`content_seq`/`stale`/`generation`/`client_rect`/`dpi_scale` 留在 `CapturedFrame`，**不进契约** |
| §1.4 降级不锁 L1 | `_degrade` 只做告警 + 降频（`degraded_fps`）+ `pause_frame_age_ms` 放宽；不触碰安全等级 |
| §1.6 无新帧≠黑屏 | `GrabStatus.NO_NEW_FRAME` → 复用上一帧：`captured_at` 不变、`content_seq` 不变、`stale=True`、`frame_seq+1` |
| §1.7 重建/回退 | `_recover`（原地重建，`generation+1`，作废旧帧）→ 3 次失败 `_degrade`；回切需 `min_dwell_s` + 连续 3 次探测成功 |
| §1.6 目标消失 | `GrabStatus.TARGET_GONE`（窗口句柄失效 / 进程退出）→ `_mark_target_missing`：抬 `TARGET_GONE`、作废旧帧与旧几何、**不动** `generation`/`rebuild_attempts`/降级链；目标回来 `poll_target` 重新定位后 `_recover(force=True)` |
| §2 让权分级 | `SafetyStateMachine` 纯逻辑；`CaptureService` 每轮把 `core.triggers` 对齐进状态机，动作进队列由上层执行 |
| §3 硬件安全壳 | 不在 capture 内实现（属 `hardware_shell`）；capture 只产出 `RELEASE_ALL` 动作 |

### 9.3 实机实测（首次有据可查的数据）

环境：Windows 11 Pro for Workstations，NVIDIA GeForce GT 710（驱动 27.21.14.5671），1920×1080。

| 项 | 实测值 | 备注 |
| --- | --- | --- |
| DXGI 桌面复制 | 可用 | `DuplicateOutput` 成功，输出 `\\.\DISPLAY1`，rect `0,0,1920,1080` |
| DXGI 单帧耗时 | avg **6.7ms**，p99 **13.8ms** | 含 `CopyResource` + `Map` + 裁剪拷贝；比文档估计（1~3ms）高，主因是整帧 staging 回读 |
| DXGI 出帧 | 连续 8 次均 `new_frame` | 桌面有变化（鼠标/时钟） |
| BitBlt 整屏 | 1920×1080，stride 7680，可用 | 亮度 246（桌面非黑） |
| mss | 探测可用 | 未做逐帧抓取验证 |
| 亮度判据 | 桌面 ~246 / 纯黑 0 | 阈值 8 有效 |

**目标消失检出实测**（同一台机器，2026-12-31，`tests/test_m1_capture_target_gone.py` 实机用例）：

方法与边界：真实游戏客户端不在本机，且**不允许拿用户的客户端做销毁实验**，因此实机用例改为
"真子进程 + 真窗口 + 真 BitBlt 后端"：子进程用 `CreateWindowExW` 建一个可见窗口并泵消息，
父进程用 `BitBltSource(window_title_keyword=<该窗口标题>)` 正常采帧，然后 `TerminateProcess`
杀掉子进程（= 游戏进程直接消失），观察检出与安全动作。被销毁的是测试自己创建的子进程。

| 项 | 实测值 | 备注 |
| --- | --- | --- |
| 采到目标窗口帧 | 成功 | BitBlt 窗口模式，`NEW_FRAME` |
| 杀进程后检出所需帧数 | **1 帧** | 下一帧即 `GrabStatus.TARGET_GONE`（`bitblt: 目标窗口已销毁（句柄失效）`） |
| DXGI 同一场景 | **1 帧** | `dxgi: 目标窗口已销毁（句柄失效）`；这是最关键的回归点——DXGI 复制的是显示器，缺这条检查会**一直产出桌面帧且不报任何触发源** |
| 监督器轮询兜底检出 | **1 轮**（`target_poll_ms=50ms`） | 后端不上报时由 `poll_target` 独立检出 |
| 降级链 | 未降级 | `backend` 仍为 `bitblt`，`generation` 不变，无 `SOURCE_LOST` |
| 安全动作 | `L1` 软暂停 | 动作序列首个为 `RELEASE_ALL`，`trigger=target_gone` |
| `WINDOW_GONE` / `PROCESS_GONE` 分支 | 均命中 | 前者由 `IsWindow` 判、后者由"有效窗口 + 已退出 pid"构造验证 |

实测踩坑（已修正，留档避免复发）：
1. **`DXGI_OUTPUT_DESC` 字段顺序**：SDK 中 `DeviceName[32]` 在**最前**，RECT 在其后。按直觉把 RECT 放首位会读到位移 32 字节的垃圾坐标（当时读到 `6029404,...`），窗口裁剪偏移会全错。以 `dxgi.h` 原文为准，不靠记忆。
2. **void 返回的 COM 方法不能判返回值**：`ID3D11Texture2D::GetDesc`、`CopyResource`、`Unmap`、`ReleaseFrame` 均返回 void，用 `HRESULT` 比较会把成功当失败（当时全是 `Texture2D::GetDesc 失败`）。只能靠"结构体是否被填"判定。
3. `D3D11_CPU_ACCESS_READ = 0x20000`（不是 0x10000）；vtable 索引以 SDK 头文件 `DECLSPEC_XFGVIRT` 顺序逐条核对（`DuplicateOutput` 实为索引 22）。

### 9.4 尚未验证项（不伪造结论）

| 项 | 原因 | 验证条件 |
| --- | --- | --- |
| **目标窗口裁剪路径**（DXGI `_crop_rect` + 客户区物理矩形） | 本机无游戏窗口，只跑过整屏路径 | M1/M3 用真实目标窗口跑一次，核对裁剪尺寸与 DPI |
| **`ACCESS_LOST` 重建时序**（UAC 弹窗、全屏独占切换） | 需要人工触发安全桌面 | 手动切 UAC/Ctrl+Alt+Del 观察 `generation` 自增与恢复耗时 |
| **PrintWindow 真实窗口** | 无窗口可打；仅验证了"无窗口退化为整屏 BitBlt"与超时放弃代码路径 | 用 D3D 客户端与普通 GDI 窗口各测一次，记录白屏率 |
| **最小化 / 失焦触发链路** | 假源覆盖了逻辑，真机未跑 | 切窗/最小化各一次，确认 L1 + `RELEASE_ALL` 首动作 |
| **真实客户端"掉线即进程消失"** | 本机无游戏客户端；实机实验用的是自建子进程窗口，未对真实客户端做销毁实验 | 用真实客户端跑一次掉线：确认 `TARGET_GONE`、`L1`、全松键，并核对目标回来后的重建与 `generation` 自增 |
| **多显示器 / 负坐标 / 2.0 DPI** | 单屏 100% 缩放 | 接第二屏、切 150%/200% 各跑一次 |
| **HDR / 10bit 输出** | 本机未开 HDR；代码显式拒绝非 `B8G8R8A8` | 开 HDR 后应得到 `CaptureOpenError`（明确失败而非花屏） |
| **双机采集卡 / 共享内存源** | M4 才落地 | 按 §1.8 注册 `backend="external"` 即可插入 |
| **DXGI 在集显笔记本上的耗时** | 本机为独显 GT 710 | 需在集显机型复测 6.7ms 基线是否劣化 |

### 9.5 契约缺口（建议 `SCHEMA_VERSION = 2` 时处理，本轮不动 `core/`）

`FramePacket` 目前只有 `frame_seq/captured_at/width/height/is_black/window_focused/source_name`，缺
`content_seq`、`stale`、`generation`、`client_rect`（物理像素）、`dpi_scale`。当前这些只存在于
`CapturedFrame`，上层若要判"画面没变/坐标已失效"必须拿 `CapturedFrame` 而不能只拿 `FramePacket`。

过渡约定（已实现，向下游说明即可）：`packet.captured_at` **在复用帧时不变**，因此
"`captured_at` 未前进"即为可观测的"无新帧"信号；`generation` 变化则意味着坐标/尺寸映射失效。

### 9.6 `FakeFrameSource` 与测试诉求的映射

| 测试诉求 | 注入方式 |
| --- | --- |
| M1-3 黑屏保护 | `step(FakeOp.BLACK, times=N)`（真像素全黑，走亮度判据） |
| M1-7 让权/失焦 | `step(FakeOp.FOCUS_LOST)` / `step(FakeOp.FOCUS_BACK)` |
| M1-9 掉帧与重建 | `step(FakeOp.DROP)`（`NO_NEW_FRAME`）、`step(FakeOp.FAIL)`、`step(FakeOp.LOST)`、`step(FakeOp.RAISE)` |
| 目标消失（窗口销毁/句柄失效） | `step(FakeOp.WINDOW_GONE)` → `GrabResult.target_gone` |
| 目标消失（进程退出） | `step(FakeOp.PROCESS_GONE)` → `GrabResult.target_gone`（与真实后端同一条 `TARGET_GONE` 路径） |
| 分辨率/DPI 突变 | `step(FakeOp.RESIZE, width=…, height=…)`、`step(FakeOp.DPI_CHANGE, dpi=1.5)` |

---

## 10. 变更记录

| 版本 | 日期 | 说明 |
| --- | --- | --- |
| v0.1-draft | 2026-12-31 | M0 初稿：FrameSource 契约与降级链、输入让权、硬件安全壳、interrupts 抽象、contracts 补充建议、旧固件资料清单 |
| v0.2-draft | 2026-12-31 | M0 拍板落地：①兜底后端降级不再强制锁 `L1`，改告警 + 降频 + 放宽 `pause_frame_age_ms`，判据为实测帧率/黑屏/失焦（§1.4/§1.7/§2.2/§7）；②保留固件 3000ms 硬上限，>3s 蓄力由 host 500ms `renew_hold` 续命（§3.5/§3.5.1）；③新增 N3 `charge_keys` ↔ `movement/expect_hold_ms` 协议映射表与 wire 字段结论（§3.5.2） |
| v0.3-draft | 2026-12-31 | M1 落地记录：新增 §9 实现附注（文件清单、实现取舍、实机实测 6.7ms/13.8ms、两个实机踩坑、未验证项、`FramePacket` 契约缺口、fake 注入映射）；采集代码见 `capture/`，测试见 `tests/test_m1_capture_*.py` |
| v0.4-draft | 2026-12-31 | ①新增"目标消失"处置：`GrabStatus.TARGET_GONE` / `Trigger.TARGET_GONE`(L1) / `win32.check_target`，目标消失**不进降级链**、旧帧作废、回来后强制重建（§1.6/§1.7/§2.2/§9）；②新增 §11 固件参考实现差异清单（只读对照 `docs/reference/firmware/leonardo_hid.ino`，未改固件参考文件） |
| v0.5-draft | 2026-12-31 | M2 落地：①固件路线拍板"保留 Leonardo 1.3.1 ASCII 行协议"，二进制 1.4（`FLAGS`/`HOLD_MS`/`renew_hold`/CRC）标为暂缓，§3.2/§3.3/§3.4/§3.5.2/§3.6 按 ASCII 现状重写；②新增 `hardware_shell/{ascii_protocol,transport,shell}.py`（差分下发、100ms 心跳、host 侧 Longest-Hold、退出必发 `R`、Mock 固件闭环）；③修 `dispatch`：降级 `cmd_id` 单调独立发号、时间戳取当前、补归因 `EmitCause`；④`capture` 新增标定守卫（启动拒绝 + 运行期锁存 `RESOLUTION_CHANGED` + `recalibrate()` 唯一解锁）；⑤新增 §12 实现附注（文件清单、修正前后对比、风险/回滚、未验证项） |

---

## 11. 附录 A：固件参考实现与本文档的差异清单（只读对照）

对照对象：`docs/reference/firmware/leonardo_hid.ino`（**只读，未做任何修改**），`FW_VERSION = "1.3.1"`（第 24 行）。
方法：逐条比对本文档 §3（硬件安全壳与固件演进）与 §4（`ShellCommand` 指令种类）的描述与该文件的实际行为。
性质说明：**一致** = 文档与固件相符；**缺失** = 文档描述的能力固件没有（属计划/演进）；**冲突** = 文档把它当作"现状"但固件不是这样。

### 11.1 版本与链路基线

| 文档条目 | 文档描述 | 固件 1.3.1 实际 | 性质 |
| --- | --- | --- | --- |
| §3.1 版本号 | 固件 1.3.1 | `const char FW_VERSION[] = "1.3.1"` | 一致 |
| §3.1 看门狗 | 400ms 无合法帧则全松键 | `HOST_TIMEOUT_MS = 400`，超时 `releaseEverything()` | 一致 |
| §3.1 `ENABLE_HW_ESTOP` | 0（无物理急停） | `#ifndef ENABLE_HW_ESTOP / #define 0` | 一致 |
| §3.1 `DIAG?` | 健康查询存在 | 存在（第 285 行分派、`reportDiag()`） | 一致（**字段不符**，见 11.3） |
| §3.2 波特率 | 文档未写 | `SERIAL_BAUD = 115200` | 缺失（文档未记录） |
| §3.2 单行长度 | 文档未写 | `LINE_MAX = 32`（超长整行丢弃并回 `E:overflow`） | 缺失（文档未记录硬限制） |

### 11.2 下行命令（host → 固件）

| 文档写的命令 | 固件实际命令 | 性质 |
| --- | --- | --- |
| 二进制帧 `MAGIC(1)`+`LEN(1)`+`TYPE(1)`+`CMD_ID(2)`+`PAYLOAD(n)`+`CRC16(2)` | **ASCII 文本行，`\n` 结尾**：`D:<key>` / `U:<key>` / `P:<key>:<ms>` / `R` / `H` / `V` / `DIAG?`；无魔数、无 `LEN`（行尾即边界）、无 `CRC` | **冲突**（文档 §3.2 写"建议格式"，但 §3.3/§3.4 又按已有 `cmd_id` 展开） |
| `key_down` / `key_up` | `D:<key>` / `U:<key>` | 语义一致，**格式不同** |
| `key_tap` | `P:<key>:<ms>`（固件侧非阻塞脉冲，到期自释放，`10~1500ms` 钳制） | 语义近似，**无 ACK** |
| `release_all` | `R`（回 `OK:R`，并清空全部脉冲） | 一致 |
| `ping` | `H`（**不回包**，仅刷新 `lastHostMsgMs`） | **冲突**：文档 §3.2/§3.6 要求 `PONG(uptime_ms)`，固件无任何 pong |
| `hello` | **不存在**（§3.6"收 `ping`/`hello` 方可恢复"无从实现） | **缺失** |
| `renew_hold` | **不存在**（§3.5.1 整节无对应实现） | 缺失（文档已声明属 1.4） |
| `diag` | `DIAG?` | 一致（字段不同） |
| `mouse_move` / `mouse_down` / `mouse_up` / `mouse_click` / `wheel` | **完全不存在**：`Mouse` 只在 `releaseEverything()` 里 `Mouse.release(LEFT/RIGHT/MIDDLE)`，没有任何移动/点击命令 | **缺失（P0 级）**：§2.5 "由 `hardware_shell` 转 HID 绝对坐标"在 1.3.1 上无法实现 |
| 版本协商 `hw_version` / `fw_version` | 固件支持 `V` → 回 `V:<major>.<minor>.<patch>` | 一致（文档 §3.8 提到 `hw_version`，但未记录 `V` 命令本身） |
| `cmd_id`（§0.3 全局原则、§3.3 去重位图） | **不存在**：无 `cmd_id` 字段、无 `last_acked_id`、无 8 位位图、无 `duplicate` 状态 | 缺失（§3.1 已承认"无 `cmd_id`"，但 §0.3 与 §3.3 写成了通用原则，易误读为已具备） |

### 11.3 上行与字段（固件 → host）

| 文档写的上行 | 固件实际 | 性质 |
| --- | --- | --- |
| `ACK(cmd_id, status, key_mask)` | **不存在**；只有 `OK:R`（仅 `R` 命令回）、`E:key`、`E:proto`、`E:unknown`、`E:overflow`、`E:pulse_full`、`E:physical_estop` | **冲突**：文档的"重发 + ACK 超时 50ms"整条链路无回包可依 |
| `PONG(uptime_ms)` | 不存在（`H` 静默） | **冲突** |
| `DIAG` 响应字段：`fw_version` / `uptime_ms` / `watchdog_trips` / `last_cmd_id` / `key_mask` / `queue_depth` / `uart_error_count` / `estop_engaged` / `reject_reason` | 实际一行：`DIAG fw=… hw_estop=… d2_raw=… fw_wd=… up_ms=… pulses=…` | **冲突**：9 个字段里只有 `fw_version`↔`fw`、`uptime_ms`↔`up_ms` 语义对应（名字也不同）；`watchdog_trips`/`last_cmd_id`/`key_mask`/`queue_depth`/`uart_error_count`/`estop_engaged`/`reject_reason` **全部没有**；反过来固件多出 `d2_raw`、`fw_wd`、`pulses` 三个文档未列字段 |
| 主动上报"看门狗触发" | **刻意不上报**：看门狗分支源码注释明确"此处不打印任何调试信息：主机疑似已死时写串口可能阻塞" | **冲突**（文档 §3.2/§3.6 要求主动上报 + 计数） |
| 主动上报"串口溢出/未知命令" | `E:overflow`、`E:unknown` 有 | 一致 |

### 11.4 看门狗与计时（最关键的一组差异）

| 文档描述 | 固件实际 | 性质 |
| --- | --- | --- |
| 固件 400ms 无合法帧 → 全松键 + **进入 safe 状态（收 `ping`/`hello` 方可恢复）** | 400ms 静默 → `releaseEverything()` 一次；**没有 safe 锁定态**：下一条任意合法行（含 `D:`/`P:`）立即照常执行 | **冲突**：恢复条件被写严了，实际是"任何合法帧即恢复" |
| `watchdog_trips += 1` 记录在 `DIAG?` | 无计数器；`DIAG` 的 `fw_wd` 只是**当前锁存位**（0/1），触发次数无法累计 | **冲突** |
| 单键级 `hold_deadline` + `FW_KEY_HARD_MAX_MS = 3000`（"不可下调、不可关闭"） | **不存在单键计时**。只有脉冲 `P:` 的 `[PULSE_MIN_MS=10, PULSE_MAX_MS=1500]` 钳制；`D:` 按下的键由 host 负责松开 | **冲突（高风险）**：见 11.5 |
| `renew_hold` 500ms / "3000ms 窗口 / 6 次机会" | 无单键窗口，续租概念不成立 | 缺失（1.4 计划） |
| 最多并行脉冲数 | `MAX_PULSES = 8`；队列满 → **立即释放该键**并回 `E:pulse_full`（绝不排队、不允许卡键） | 缺失（文档未记录） |
| `FLAGS(MOVEMENT/CHARGE)` + `HOLD_MS(2B,LE)`（§3.5.2） | 不存在 | 缺失（文档已声明属 1.4） |

### 11.5 由差异直接推出的风险（需 M3 决策，本轮不改固件）

1. **"卡键无上限"**：文档 §3.5 的最后一层兜底（固件单键 3000ms 强松）在 1.3.1 里**不存在**。
   只要 host 还在发 `H`（保住 400ms 链路看门狗）、但续租/收口逻辑自身出问题，被 `D:` 按下的键
   可以**无限期按着**。当前唯一可靠的兜底是 host 侧的 `key_hold_max_ms`（1200ms）与 `safe_release`。
   → 结论：在固件补 `FW_KEY_HARD_MAX_MS` 之前，**host 侧业务级长按保护必须视为不可关闭**。
2. **鼠标能力缺口**：1.3.1 无鼠标移动/点击命令，凡依赖鼠标落点的技能在真机上无法落地；
   若 M3 的实机联调走鼠标路径，必须先升固件（新增命令，属协议变更）。
3. **无 `cmd_id` / 无 ACK**：重发只能靠"业务幂等"（`R`/`H`/`DIAG?` 天然幂等），`P:` 重发会
   延长脉冲（同键续期而非重复占用槽位），但**无法判定"是否已执行"**。文档 §3.3 的
   `duplicate`/`last_acked_id` 语义在 1.3.1 上不可实现。
4. **`P:` 上限 1500ms**：>1.5s 的蓄力无法用单条 `P:` 表达；1.3.1 上只能"host 侧定时补发"或
   改用 `D:`/`U:` 组合——后者没有固件兜底（见风险 1）。
5. **`DIAG?` 字段名不同**：host 解析必须按 `fw=` / `up_ms=` / `fw_wd=` / `pulses=` 实现，
   不能按文档 §3.7 的 `key=value` 列表名实现，否则会全部解析失败（且 `fw_wd` **不是**触发次数）。

### 11.6 与"契约"层面的差异（不改 `core/`，仅登记）

- 文档 §3.7/§4 的 `DIAG` 字段与 `ShellHealth` 字段（`last_cmd_id`/`watchdog_trips`/`uart_error_count`…）
  在 1.3.1 上**全部取不到真值**，只能由 host 侧自算（例如 `watchdog_trips` 用"400ms 内无 pong 的次数"近似）。
- 固件现有的 `V:` 回包是**唯一**可用的版本协商手段，`hw_version` 之名不存在。

---

## 12. 附录 B：M2 实现附注（ASCII 安全壳 + 降级归因 + 标定守卫）

### 12.1 文件清单

| 文件 | 职责 |
| --- | --- |
| `hardware_shell/ascii_protocol.py` | 线上命令编码（`D:`/`U:`/`P:`/`R`/`H`/`V`/`DIAG?`）、键名规范化（单字符 / 具名键 / `#HH`）、行宽守卫（≤31 字符）、脉冲钳位（10~1500ms）、回包解析（`OK:R` / `V:` / `DIAG` / `E:*`） |
| `hardware_shell/transport.py` | `SerialTransport` 端口协议；`MockFirmwareTransport`（按固件源码逐条对齐的行为仿真：键名解析、脉冲槽满即释放、400ms 看门狗、`E:*` 回包）；`StreamSerialTransport`（pyserial 鸭子类型包装，不新增硬依赖） |
| `hardware_shell/shell.py` | `AsciiShell`：影子态差分下发、100ms `H` 心跳、1Hz `DIAG?`、host 侧 Longest-Hold、全松收口、失步自愈、健康快照 |
| `hardware_shell/dispatch.py` | 唯一出口：守卫上限校验；降级指令 `cmd_id` 单调独立发号 + 当前时间戳 + 归因（`EmitCause`） |
| `capture/calibration.py` | `ExpectedGeometry` / `CalibrationMismatch`：标定几何比对的唯一实现 |
| `capture/config.py` | 新增 `expected_client_width/height`、`expected_dpi_scale`、`dpi_tolerance`（未声明 = 守卫不生效） |
| `capture/supervisor.py` | 启动期 `verify_calibration()` 拒绝；运行期标定不符**锁存** `RESOLUTION_CHANGED`；`recalibrate()` 唯一解锁路径 |
| `tests/test_m2_hardware_ascii.py` | 21 例：差分/脉冲/键名/心跳/空窗自愈/退出必发 `R`/host 守卫/`DIAG` 字段 |
| `tests/test_m2_hardware_dispatch.py` | 7 例：降级 `cmd_id` 发号、时间戳、归因、合法指令透传 |
| `tests/test_m2_capture_calibration.py` | 13 例：启动拒绝、服务启动拒绝并关后端、运行期锁存、唯一解锁路径、L1 首动作 `RELEASE_ALL` |

### 12.2 `dispatch` 两处修正（原失败表现 → 现行为）

| 项 | 原实现 | 失败表现 | 现实现 |
| --- | --- | --- | --- |
| 降级 `cmd_id` | `command.cmd_id + 1` | 与上一条真实指令撞号 → 安全壳按幂等去重把**降级指令本身丢弃**，即"该松手时什么也没发生" | `CommandIdAllocator`（进程级独立单调空间，起点 `1e9`；调用方 id 涨过起点时自动抬到其 +1 之上）；可注入自定义分配器 |
| 降级时间戳 | 抄原指令的 `issued_at` | 降级动作被排到它本该覆盖的指令之前，排障看不出真实顺序 | 取 `clock()` 当前时间（可注入假时钟） |
| 归因 | 只有 `FailCode.SKILL_TIMEOUT` | 与普通 `SW_CMD` 无法区分 | `EmitResult.cause = HOLD_GUARD_REJECTED` + `fallback_of=<原 cmd_id>`；契约字段不变（`trigger_source` 仍为 `SW_CMD`，因 `core` 枚举冻结） |

### 12.3 标定守卫（尺寸 / DPI）

规则（`capture/calibration.py` + `supervisor.py`）：

1. **未声明标定**（`expected_client_width/height = 0`）→ 整条守卫不生效（向后兼容，整屏自检不受影响）；
2. **启动期**：第一帧与标定不符 → `CaptureService.start()` 抛 `CalibrationMismatch` 并**关掉刚打开的后端**，
   异常文案包含标定值、实际值以及"请重新标定"的可执行提示；抓不到帧**不算**标定不符（链路问题走降级链）；
3. **运行期**：帧几何与标定不符 → 抬 `RESOLUTION_CHANGED`（`L1`，首个安全动作必为 `RELEASE_ALL`）并**锁存**：
   只要画面没回到标定几何、且没人调用 `recalibrate()`，稳定窗口过后也**不会**自动回 `L0`；
4. **解锁唯一路径**：`CaptureCore.recalibrate(w, h, dpi)` / `CaptureService.recalibrate(...)`（人工确认新标定后调用；
   调用方必须同步更新感知层标定文件，否则"采集放行、ROI 还指着老位置"）；
5. DPI 校验可单独关闭（`expected_dpi_scale = 0` 表示只校验尺寸），比较带 `dpi_tolerance`（默认 0.01）。

### 12.4 风险 / 失败表现 / 回滚

| 改动 | 风险 | 失败表现 | 回滚方式 |
| --- | --- | --- | --- |
| ASCII 安全壳接管发键 | 与真机行为差异（仿真 ≠ 硬件） | 键发不出去 / 该松不松 | 不装配 `AsciiShell`，回退到直接调 `sender.send()` 的旧路径；固件未动，**无需烧录回滚** |
| host 侧 Longest-Hold 兜底 | 上限设太短会截断合法长按 | 蓄力/移动被提前松开（日志 `host_guard_trip:<key>`） | 调大指令的 `max_hold_guard_ms`（≤3000）或拆段；**不要**关掉这一层（1.3.1 无固件兜底，§11.5 风险 1）。注意语义是"重申即续命"：孤儿 hold 才会被强松 |
| 心跳频率 100ms | 串口繁忙时挤占带宽 | 动作延迟抖动、`write_count` 偏高 | 调整 `ShellConfig.heartbeat_ms`，但必须满足 `heartbeat_ms * 2 <= watchdog_ms` |
| 降级 `cmd_id` 独立空间 | 与调用方 id 空间不一致导致日志对不上 | 审计时看到两个号段 | 注入调用方自己的 `CommandIdAllocator`，共用同一计数器 |
| 标定守卫 | 标定未同步时会拒绝启动（表现为"打不开"） | `CalibrationMismatch`，UI 提示重新标定 | 把 `expected_client_*` 置 0 可关闭守卫（仅限调试）；或按提示重新标定后启动 |

### 12.5 未验证项（本轮未做，勿当成已完成）

1. **真机串口**：`StreamSerialTransport` 未接真 Leonardo 跑过；DTR 复位重枚举、`E:overflow` 实际触发、
   长时间（≥30min）心跳稳定性均未实测。`MockFirmwareTransport` 只是行为仿真。
2. **重连**：串口掉线目前只记 `link_down`，**没有**自动重连（文档 §3.2 的"3 次/1s"未实现）。
3. **`P:` 与 `D:` 的实机时延**：脉冲实际保持时长、`D:`→`U:` 的最小可识别间隔需实机标定；
   `min_cmd_gap_ms=15`、`key_hold_max_ms=1200` 仍是文档建议值。
4. **鼠标能力**：1.3.1 无任何鼠标命令，依赖鼠标落点的技能在真机上仍无法落地（§11.2 已登记）。
5. **标定守卫与感知层的联动**：`recalibrate()` 只更新采集侧期望值；感知层 `perception.calib` 的
   重新加载/ROI 重建由上层装配负责，本轮未接线。
6. **`DIAG?` 实机样例**：解析器按固件源码字段名实现，但（按 §10 清单）尚无真实抓包样本校验。

