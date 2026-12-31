# 感知模块设计说明书（perception / V2.1 · M0 设计稿）

| 项目 | 内容 |
| --- | --- |
| 文档编号 | `PERCEPTION_DESIGN` |
| 版本 | v0.2（M0 并行设计稿；已对齐仓库现有 `core` 契约，待核心架构评审） |
| 阶段 | M0：只出设计与契约建议，**不写业务代码** |
| 目标运行环境 | Win10 x64，**无独显的集显笔记本**（4C8T + Intel Iris Xe 级核显，16GB 内存） |
| 上游 | `capture`（采集）→ 本模块 → `world_model` → `core`（纯 `step()` / 决策） |
| 下游 | `core/contracts.py`、`decision` 行为树、`replay_v2` 离线回放、`ui` 诊断面板 |
| 对齐基线（已读） | [contracts.py](../core/contracts.py)（`SCHEMA_VERSION = 1`）、[slots.py](../core/slots.py)、[failcodes.py](../core/failcodes.py)、[CAPTURE_AND_HARDWARE.md](./CAPTURE_AND_HARDWARE.md)、[UI_AND_OVERLAY_SPEC.md](./UI_AND_OVERLAY_SPEC.md) |
| 撰写语言 | 中文 |

---

## 0. 术语与约定

| 术语 | 含义 |
| --- | --- |
| 快线（fast lane） | 与 `core.step()` 同线程同步执行的低延迟轻量感知，只处理小 ROI |
| 慢线（slow lane） | 独立后台线程 10~20Hz 的视觉推理，结果写入容量为 1 的 `LatestSlot` |
| 拆解台（bench） | 本模块的总体组织形态：把一个帧"拆"成若干条互不阻塞的识别流水线，各自有独立预算与失效语义 |
| ROI | Region Of Interest，标定得到的小矩形区域，单位：游戏客户区像素，原点在客户区左上角 |
| 新鲜度（age） | 从"帧被采集到的瞬间"到"消费者读取瞬间"的单调时钟差，单位 ms |
| 判空 | 无法可靠读取时返回 `None`（并附 reason），**不做任何插值/沿用/猜测** |
| 标定（calib） | 针对某一分辨率/UI 皮肤生成 ROI、HSV 阈值、模板、地形底板等参数的离线过程 |

单位与坐标统一约定（**建议写入 `core/contracts.py` 的模块级注释**）：

- **时间戳**：单调时钟**秒（float）**，与 `core/contracts.py` 的 `FramePacket.captured_at: float`、`MobEntity.detected_at: float` 一致；字段名用 `*_at`。禁止墙上时钟（`time.time()`）参与任何逻辑判断。
- **时长**：一律毫秒 float，字段名带 `_ms`（如 `WorldSnapshot.mobs_age_ms: float | None`，`None` = 感知本轮从未产出）。**时间戳与时长不得混用同名单位**。
- **时钟源现状（须统一）**：仓库当前存在三种表示——contracts 的 float 秒、`capture.Frame.ts_qpc` 的 int tick、UI `Notice.ts_mono_ns` 的 int 纳秒。本模块内部**只认 QPC tick**（与采集同源），在快照边界统一换算为 float 秒；统一方案见 §8.0 表决项 T1。
- 坐标：客户区像素（`Frame.client_rect` 内的物理像素），**浮点**，原点客户区左上角，bbox 采用 `(x1, y1, x2, y2)` 且 `x1 < x2, y1 < y2`。
- 比例：`0.0 ~ 1.0` 浮点；未知一律 `None`，**禁止用 `0.0` 表达未知**（血量为 0 与读不到是两件事，见 §5.1）。
- 置信度：`0.0 ~ 1.0` 浮点；每个带置信度的字段必须能容忍 `conf` 为 `None`（模板法可能没有可靠置信度）。

---

## 1. 设计目标与非目标

### 1.1 目标

1. **解耦**：感知只产出结构化事实（`PerceptionSnapshot`），不向上游泄漏任何图像/帧/ROI 细节；`core` 不做任何像素运算。
2. **不阻塞**：`core.step()` 读取快照必须是 O(1)、无锁竞争、无等待；最坏情况退化成本轮 `None`。
3. **可判空**：任何"读不到"的情形必须能被表达为 `None` + reason，让决策层能区分"怪没看到"和"没看清"。
4. **可复现**：同一段录制的帧 + 同一份标定配置 + 同一份模型，离线回放必须得到逐帧一致的 `PerceptionSnapshot`（供 `replay_v2` / `consolidator` 回归）。
5. **可在集显笔记本上跑满**：稳定 60Hz 快线 + 15Hz 慢线，整体 CPU 占用 ≤ 35%（4C8T），且游戏本身帧率下降 ≤ 5%。
6. **不重复拷贝整帧**：整帧在采集缓冲上以零拷贝视图流转，快线只对几 KB 的 ROI 做一次拷贝；唯一的整帧运算只有慢线的下采样（15Hz）。

### 1.2 非目标

- 不做行为决策：感知只回答"现在看到什么"，不回答"现在该做什么"（含"该补 buff 了"这类结论）。
- 不做跨帧预测/轨迹外推：`MobEntity` 只描述**该帧**的检测事实；预测与 hold-last-value 由 `core`/`decision` 负责（见 §8.4 评审问题 4）。
- 不做 OCR 文本理解（M1）；掉线/测谎优先用视觉模板与 UI 结构判定，OCR 作为 M3 之后的可选钩子。
- 不在运行期读取游戏客户端文件：解包得到的静态地形数据是**离线一次**产物，随项目入库到 `assets/terrain/`。
- 本阶段不实现代码、不引入依赖、不改动 `docs/` 以外任何文件。

---

## 2. 总体架构：感知拆解台

### 2.1 数据流

```
┌──────────────────── capture 线程（每个后端 1 个） ────────────────────┐
│ 池化缓冲 + 容量 1 单槽（复用 core/slots.LatestSlot）                   │
│ Frame{seq, content_seq, ts_qpc, generation, buf(memoryview),           │
│       fmt="BGRA8", stride, dpi_scale, client_rect, stale,              │
│       black_suspect, backend}                                          │
└───────────────┬─────────────────────────────────┬─────────────────────┘
                │ 只读视图（零拷贝）                │ 只读视图（零拷贝）
                ▼                                 ▼
   ┌─────────────────────────────┐   ┌──────────────────────────────────┐
   │ 快线 FastLane（core 线程）   │   │ 慢线 SlowLane（独立线程 10~20Hz） │
   │ 预算 ≤ 6ms/帧 @60Hz         │   │ 预算 ≤ 25ms/次（槽位 66.7ms）     │
   │ ① 血蓝条 HSV 占比            │   │ ① YOLO 怪物检测 + UI 干扰掩膜     │
   │ ② 小地图 白框/黄点/滚动掩膜   │   │ ② Buff 图标检测 + 连续缺失防抖    │
   │ ③ 玩家名字标签（中心优先）    │   │                                  │
   │ ④ 静态地形配准 → cam         │   │                                  │
   │ ⑤ 异常哨兵（1~2Hz 均摊）      │   │                                  │
   └───────────────┬─────────────┘   └───────────────┬──────────────────┘
                   │ 同帧返回                          │ LatestSlot[MobView] 覆盖写
                   ▼                                  ▼
   ┌─────────────────────────────────────────────────────────────────────┐
   │ PerceptionHub.tick(now: float) → PerceptionSnapshot（frozen）        │
   │ freshness / validity 归一、None+reason、降级状态、诊断计数            │
   └────────────────────────────────┬────────────────────────────────────┘
                                    ▼
     world_model（填 WorldState / LocSource）→ core.contracts.WorldSnapshot
                                    ▼
                    core.step() / decision / replay_v2 / ui 诊断面板
```

> 边界说明：perception **不构造** `WorldSnapshot`，也不填 `WorldState`（`cam` → `LocSource` 的映射、平台归属、死推算都在 `world_model`）。perception 的交付物是 `PerceptionSnapshot`，`world_model` 把它合成为 `WorldSnapshot` 的 `hp_ratio / mp_ratio / mobs / mobs_age_ms` 等字段。

### 2.2 线程与所有权模型

| 线程 | 归属 | 职责 | 关键约束 |
| --- | --- | --- | --- |
| capture 线程 | capture 模块 | `grab()` → 发布到单槽 → `seq` / `content_seq` / `generation` 递增 | 只写不等待；`buf` 仅到下一次发布前有效 |
| core 线程 | core 模块 | `step()` 内调用 `PerceptionHub.tick(now)` 取快照 | **严禁** 在 `step()` 内做像素运算、IO、等锁 |
| slow 线程 | perception 模块 | 取最新帧 → YOLO / Buff → 写 `LatestSlot` | 只取最新帧（旧帧直接丢弃）；自己计时、自己降频 |
| （可选）诊断线程 | ui 模块 | 读计时直方图与降级状态 | 只读，不得反压 |

**帧所有权规则（关键）**

1. `Frame` 由 capture 释放；perception 只在"当前 tick 内"持有视图，**不得**把整帧 ndarray 存进 `LatestSlot`，也不得跨帧持有 `Frame.buf`。
2. 慢线若需要跨线程持有帧内容，只允许持有 **下采样后的预分配 buffer（640×352×3 ≈ 675KB）**，并且必须带 `source_seq` + `source_captured_at`；不得持有原始整帧引用。
3. **复用帧（`stale=True`，`content_seq` 未变）不得被当成新画面**：相机静止时 DXGI 会持续 `WAIT_TIMEOUT` 复用上一帧，这是正常状态（见 CAPTURE §1.6）。此时快线可以复用上一轮结论，但 `age` 必须如实增长；哨兵**不得**据"画面不变"判定卡死。
4. **`generation` 变化 = 坐标可能失效**：后端重建 / 分辨率 / DPI 变化时立刻清空全部缓存（白框位置、背景参考图 `B`、跟踪表、`LatestSlot`），本轮快线字段置 `None`，避免用旧坐标系解释新画面。

### 2.3 零拷贝与"不重复拷贝整帧"的具体做法

| 场景 | 做法 | 拷贝量 |
| --- | --- | --- |
| 整帧传递 | capture 的 `Frame.buf` 已是 `memoryview`（BGRA8）；`np.frombuffer(buf, np.uint8).reshape(h, w, 4)` | 0 |
| ROI 取用 | `arr[y0:y1, x0:x1]` 是**切片视图**，不拷贝 | 0 |
| 需要连续内存的 cv2 调用 | 每个 ROI 消费者持有**预分配** scratch（如 `(h, w, 3)`），`np.copyto(scratch, roi_view[..., :3])` 后调用（OpenCV 无 `BGRA2HSV`，丢 A 通道必须发生在这一步） | 单 ROI，≤ 30KB |
| 整帧颜色空间转换 | **禁止**。只对 ROI 做 `cv2.cvtColor` | 0（仅 ROI） |
| 慢线模型输入 | 唯一允许的整帧运算：`cv2.resize(src, dst=letterbox_buf, ...)`（BGRA→BGR 同步完成），写入预分配 buffer | 640×352×3 ≈ 675KB @15Hz |
| 小地图差分/配准 | 只在小地图 ROI（≈ 168×128）内做，灰度 buffer 预分配 | ≤ 21KB |

其他要点：

- **stride 陷阱**：DXGI 的 `stride` 通常大于 `width*4`（对齐到 256B）。构造视图必须显式给 strides，否则 ROI 会整幅斜切错位——这是最隐蔽也最常见的"识别全错但不报错"缺陷。若 capture 已保证紧致拷贝则忽略此项，但需在 `Frame` 注释中写明。
- `cv2.setNumThreads(2)`（慢线线程内显式设定），避免 OpenCV 内部线程与 ONNX Runtime 线程池互相抢占；`core`/快线线程内设 `cv2.setNumThreads(1)`。
- 慢线线程内不要用 `cv2.UMat`（Windows 上因驱动/上下文切换常出现隐性同步，收益不稳定）。
- 全部掩膜/直方图运算用 numpy 向量化，**禁止** Python 级逐像素循环。
- 避免每帧 `np.zeros`：所有工作 buffer 在初始化时按标定分辨率一次性分配，运行期只 `copyto`/`fill`。

### 2.4 `LatestSlot`（容量 1）规范

**直接复用** [slots.py](../core/slots.py) 的 `LatestSlot`（`put` / `get` / `invalidate` / `version`，覆盖写、永不阻塞），不另造一套。该实现**不携带时间戳**，因此时间信息必须内嵌在值里：

```text
LatestSlot[MobView]
  put(MobView(source_seq=..., source_captured_at=..., produced_at=..., ...))  # 覆盖写
  get() -> MobView | None        # O(1)，无等待
  invalidate()                   # 采集失焦/窗口最小化/后端重建/generation 变化时作废
  version -> int                 # 本帧是否读过（可选优化）
```

语义约定：

1. **只保留最新值**：写者无条件覆盖，读走旧值不算错误；生产者不需要关心消费者速度。
2. 临界区只做指针交换（现有实现已如此），**不引入 `queue.Queue`**（会阻塞生产者）。
3. `source_captured_at` 存**源帧采集时刻**（float 秒），不是写入时刻；写入时刻单独记 `produced_at`，两者都要能取到（用于区分"采集慢"与"推理慢"）。
4. 读出的 `MobView` 及其 `mobs` 元组必须是不可变对象，读者不做深拷贝。
5. `invalidate()` 后 `get()` 返回 `None`，快照据此给出 `mobs=None`（**不是** `()`）。

---

## 3. 快线设计（FastLane）

### 3.1 调度与预算

- 由 `core.step()` 驱动，跟随核心 tick（目标 60Hz；若游戏/采集只有 30Hz，则每个 tick 仍执行一次，但按 `seq` 去重，不重复处理同一帧）。
- 每帧总预算 **≤ 6.0ms**（p99，iGPU 笔记本，1280×720 客户区）；分项预算见 §6.2。
- 快线内部按"**上帧结果是否需要**"做**条件执行**：
  - 小地图白框：定位结果缓存，仅在 `N=5s` 超时、分辨率/DPI 变化、连续 30 帧黄点数为 0 时重定位；
  - 地形配准：仅在小地图不可用（关闭 / 未识别出白框 / `cam` 置信度低于阈值）时启用，且降频到 30Hz；
  - 异常哨兵：1~2Hz（用 `tick_counter % 30 == 0` 类似的确定性节流，保证离线回放可复现）。
- 快线**任何阶段超预算不得拖垮整帧**：单阶段用 QPC（`time.perf_counter_ns()`，与 `Frame.ts_qpc` 同一单调源）计时，超过其预算 3 倍则本次跳过并把该字段置 `None` + `reason=BUDGET_EXCEEDED`，同时累计降级计数。

### 3.2 血蓝条（HP/MP）

目标：读 HP/MP 的**填充比例**（不做数字 OCR）。

算法（单条血条）：

1. 取标定 ROI `hp_bar`（含 `inset` 内缩，默认 2px），在 `Frame.buf` 的 BGRA 视图上切片 → `np.copyto(hp_scratch, roi[..., :3])`（丢 A 通道并保证连续，只拷这一小块）。
2. `cv2.cvtColor(hp_scratch, cv2.COLOR_BGR2HSV)`（OpenCV 无 `COLOR_BGRA2HSV`，A 通道必须在拷贝时丢弃）。
3. `cv2.inRange(hsv, lo, hi)` 得到二值 mask（可双区间，红色跨 0/180 边界需两段）。
4. 列投影：`col_ratio = mask.mean(axis=0)`（高度方向均值）。
5. 有效列：`col_ratio >= min_col_ratio`（默认 0.5，抗技能特效/半透明覆盖）。
6. `fill_ratio = (最后一个有效列下标 + 1) / w_interior`，其中 `w_interior` 为内缩后的宽度。
7. 有效性判定（**任一不满足 → `None` + reason**）：
   - 有效列数 `< max(3, 0.02 * w)` → `reason=TOO_FEW_PIXELS`（多为血条被遮挡/UI 隐藏/分辨率不匹配）；
   - 单帧内有效列出现 `>2` 段断裂（线段不连续）→ `reason=BROKEN_FILL`（多为技能特效覆盖），除非标定显式允许（如"分段血条"皮肤）；
   - 有效列最右端紧贴 ROI 右边界且 `fill_ratio ≥ 0.995` 持续 → 视为满血（合法值，非异常）。
8. **0 值歧义处理**：`fill_ratio == 0` 与"读不到"在视觉上可能同构，因此：
   - `fill_ratio < 0.01` 时**不直接返回 0.0**，而是要求**连续 3 帧**（≈50ms）均为 0，**且**异常哨兵的死亡证据（§3.6）成立，才输出 `0.0`；
   - 否则返回 `None` + `reason=AMBIGUOUS_EMPTY`。这条规则是"绝不猜值"的直接体现。
9. 输出：`Ratio(value=fill_ratio, conf=None, roi_clipped=False)`；血条被窗口边缘裁切时置 `roi_clipped=True` 并降级为 `None`（因为比例基准失效）。

默认 HSV 区间（OpenCV `H∈[0,180]`，**已用真机截图标定确认，见 §15.3**）：

| 目标 | 区间（`h_min,h_max,s_min,s_max,v_min,v_max`） |
| --- | --- |
| HP（红） | `(0,8,120,255,90,255)` 与 `(172,180,120,255,90,255)` 双段 |
| MP（蓝） | `(100,130,110,255,90,255)` |
| 备用（绿色血条皮肤） | `(40,85,90,255,80,255)` |

### 3.3 小地图（白框 + 黄点 + 背景滚动掩膜）

小地图是本模块**最重要的定位来源**（比地形配准便宜且稳定），因此设计成三层：

**L1 白框定位（低频，带缓存）**

- 在粗 ROI（`minimap` 外扩 8px）内，近白像素 `S < 40 && V ≥ 200` 做行/列投影。
- 取投影峰值的连续区间作为四条边（上/下/左/右），得到内区 `inner_rect`。
- 合法性：宽高比落在 `[0.8, 2.5]`、边长在标定容差 ±20% 内、四边闭合率 > 0.9；不合法 → 退化到缓存值；缓存也没有 → 小地图整体 `None`。
- 与标定 ROI 偏差 > 8px 时发诊断事件（UI 分辨率/皮肤变化预警）。
- **`border.mode="manual"` 分支**（私服真机标定采用）：面板位置固定，ROI 直接就是**内容区**，
  不做上面的白框搜索。原因：该面板的白色边框属于"窗口外框"，整面板搜索会把顶部标题栏
  （`mini map` / 缩放 / `WORLD` 按钮）并进内区，静态标题栏占 18% 高度，滚动估计被系统性拉小
  （§15.2 有实测）。代价：面板被拖动/缩放后必须重新标定，`MinimapState.inner_rect` 会等于 ROI 本身。

**L2 黄色标记提取（每帧）**

- 内区 → HSV → `inRange` 黄色（默认 `(18,38,140,255,150,255)`）。
- `connectedComponentsWithStats`，按面积 `[a_min, a_max]`（默认 4 ~ 400 px²）过滤；质心作为标记点。
- 按颜色/形状/尺寸把标记分类（**映射表可配**，不同版本 UI 不一致）：

| 标记类型 | 视觉特征（可配） | 用途 |
| --- | --- | --- |
| 怪物点 | 黄/橙，尺寸中等 | 与 YOLO 交叉校验（§4.2） |
| 玩家自身 | 通常为白/蓝箭头或更大的黄点，且与名字标签位置一致 | 提供 `self` 锚点 |
| 其他玩家 | 与自身同类但位置不一致 | 干扰，标为 `other_player` |
| 传送门/入口 | 特定图标色（常为蓝/青/紫） | 供 roadbook 对齐 |

- 输出：`MinimapState{dots: tuple[Dot,...], inner_rect, loc_conf}`，`Dot{px, py, kind, area}`。

**L3 背景滚动掩膜 + 滚动量估计**

- 维护背景参考图 `B`（内区尺寸的灰度图，EMA 更新，`alpha=0.05`，仅在"该像素近 2s 内非黄点"时更新）。
- 每帧计算 `diff = |cur_gray - B|`，`dynamic_mask = diff > T`（默认 `T=18`）；`yellow_dots & ~dynamic_mask` 中残留的稳定黄点视为**静态图标**（如地图上的固定标记），不参与"动态标记"统计。
- 滚动量：对 `cur_gray` 与 `B` 做 `cv2.phaseCorrelate`（输入先降采样到 ≤ 96×72，加 `Hanning` 窗），得到 `(dx, dy)`，搜索半径约束 `±24px`，峰值响应需大于次峰（PSR ≥ 5）。
  - 判定成立 → `cam_est = cam_prev + (dx, dy) / scale`（小地图像素 → 世界单位）
  - 判定不成立（小地图整体静止、被关闭、或 PSR 不足）→ **不更新**，本帧 `cam_conf` 下降；连续 15 帧失败 → `MinimapState = None`
- 另有一条**廉价的独立校验**：若小地图被玩家设置为"不滚动"，`phaseCorrelate` 会稳定返回 `(0,0)` 且 PSR 很高 —— 此时把小地图标记当作"地图坐标"，`cam` 改为由名字标签/地形提供，并在 `MinimapState.source` 标记 `static_map`。这个分支必须在标定里显式声明，否则不要把"看起来没动"当成"相机没动"。

### 3.4 玩家名字标签（屏幕中心优先）

目的：提供**玩家自身在屏幕上的锚点**，并作为"死亡/被控制"的辅助证据；不用于识别他人。

- ROI：标定的 `name_tag` 区域，真机标定为 `240×220`（x 520~760、y 380~600）：名字标签跟着角色走，私服两帧实测在 y=442~544 之间浮动，只卡屏幕中线（y=360）会漏掉"角色在低平台"的场景。`center_priority=true` 表示先搜 ROI 中心 1/3 区域，未命中再外扩。
- 检测：名字为"固定字体的浅色文字 + 深色描边"，用**笔画密度法**而非 OCR：
  1. ROI → 灰度 → `V ≥ 200 && S ≤ 60` 取亮字 mask；
  2. 水平方向做闭运算（`kernel=(3,1)`）把字符连成行；
  3. 取连通域中"宽高比 ≥ 2.5、高度落在 `[8, 20]`、行内字间距均匀"的行作为候选；
  4. 若标定提供了字符模板集（M1 可选产物），用 `matchTemplate` 做二次确认，得 `conf`；否则 `conf=None`。
- 多候选时的优先级：距屏幕中心更近 > 行宽更接近期望 > `conf` 更高。
- 输出：`NameTagState{bbox, center, conf, found_by}`；未找到 → `None`（不返回"上次位置"）。
- 用途：① 与自身小地图标记互校（两者应有稳定偏移）；② 死亡判定（名字消失 + 画面变灰）；③ 地形配准的搜索先验。

### 3.5 静态地形配准（无小地图时反推 `cam_x/cam_y`）

前提：**解包产物离线入库**（`assets/terrain/<map_id>/*.png` 边缘底图 + 元数据），运行期只做图像配准，不读游戏文件。

- 预烘焙内容（`consolidator`/离线脚本产出，perception 只消费）：
  - `plate.png`：该地图在固定缩放下的**梯度幅值图**（Sobel magnitude，8bit，抗明暗与小动画）；
  - `meta.json`：`map_id`、`px_per_unit`、`origin`、`plate_size`、`valid_rects`（可搜索区域，剔除天空/纯色区）。
- 运行期流程（30Hz 上限，且仅在小地图不可用时）：
  1. 取以"上一帧 `cam_est` + 速度先验（来自路书/按键）"为中心的搜索窗；
  2. 当前帧 ROI（搜索窗）转灰度 → 梯度；
  3. `phaseCorrelate`（首选，浮点亚像素）或多尺度 `matchTemplate TM_CCOEFF_NORMED`（次选，抗尺度差）；
  4. 峰值 PSR ≥ `min_psr`（默认 6.0）→ `cam = plate_origin + peak_offset / px_per_unit`，`conf` 由 PSR 映射；
  5. PSR 不足 / 底图缺失 / 当前地图在 `assets/terrain` 中不存在 → **返回 `None`**，并在 `reason=MISSING_TERRAIN` / `LOW_PSR` 中说明。
- 冷却策略：连续 60 帧失败后停止尝试（每 5s 重试一次），避免在"地图无底图"时白烧 CPU。
- 输出：`CameraState{x, y, conf, source: "minimap" | "terrain" | None}`；两者都不可用时为 `None`，**下游不得用上一次的值冒充当前值**。

### 3.6 异常哨兵（低频繁，1~2Hz 均摊）

设计成**独立于识别管线的最外层保险**：一旦命中，快线可以立即放弃其它字段并让 `core` 中断动作。

| 异常 | 判据（廉价特征） | 去抖 | 优先级 |
| --- | --- | --- | --- |
| 黑屏/画面冻结 | 全帧降采样到 64×36 的均值亮度 `< 8` 持续 `≥ 1500ms` | 时基 | P0 |
| 采集卡死 | `frame_age_ms = (now - frame.captured_at) * 1000` 超过 `max_frame_age_ms`（采集侧默认 200ms 报警、本模块 500ms 判死；与黑屏区分：黑屏是帧新但暗） | 时基 | P0 |
| 死亡 | **两条并联通路**（任一连续确认即报）：① 灰屏（低饱和像素占比 `> 0.85`）+ 名字标签消失；② 死亡弹窗模板 NCC ≥ `roi.anomaly.death_template.match_min`。**私服真机实测 ① 恒不成立**（死亡画面完全不灰、名字标签仍在），只能靠 ②，见 §15.5 | 连续 2 次 | P0 |
| 掉线 | 掉线弹窗 ROI 的结构特征（居中大矩形 + 两枚按钮 + 深色遮罩），模板相似度 ≥ 0.75 | 连续 2 次 | P0 |
| 测谎/验证弹窗 | 弹窗 ROI 出现"居中白底矩形 + 顶部条 + 输入/按钮行"，且与掉线模板可区分 | 连续 2 次 | P0 |
| 卡地形/无位移 | `cam` 连续 90 帧变化 < 1px 且决策层在发移动指令 | 时基（需 core 反馈，见 §8.0 表决项 T6） | P1 |

- 输出：`AnomalyFlags`（位掩码 + 每项 `conf` + `first_seen_at`）。**只报告"看到什么"**，不报告"该怎么办"（`decision` 决定暂停/重登/报警）。
- **对外报障必须用 `core/failcodes.py` 的 `FailCode`，禁止自造字符串**（failcodes 模块的硬约束）。建议映射：死亡 → `HP_EMPTY_ALERT`、测谎/验证弹窗 → `LIE_DETECT`、掉线 → `SERIAL_DISCONNECT`、采集卡死 → `SENSOR_LOST`、窗口失焦/最小化 → `INPUT_UNFOCUSED`、相机长时间不变且 core 在发移动键 → `STUCK`、传送/换图 → `MAP_CHANGED`。`AnomalyFlags` 是内部位图细节，进 UI 的 `Notice{source="perception"}` 时翻译为 FailCode + `payload`。
- 哨兵本身必须极为廉价：全帧只做一次 64×36 的 `cv2.resize`（INTER_AREA）+ `mean`，约 0.1ms；弹窗检测在 2Hz 下均摊可忽略。`Frame.black_suspect` / `Frame.stale`（采集侧已算）可直接复用，避免重复计算。

---

## 4. 慢线设计（SlowLane）

### 4.1 线程与节流

- 独立 `threading.Thread`（`daemon=True`，名字 `perception-slow`），启动/停止由 `PerceptionHub` 统一管理；`stop()` 用 `Event` + `join(timeout)`，不无限等待。
- 默认 **15Hz**（周期 66.7ms），可配 10~20Hz。调度策略：
  - 每次循环取 `LatestSlot`/`FramePacket` 的**最新帧**；若 `seq` 未变则 `Event.wait(1~2ms)` 或 `sleep(0.001)`（不用忙等）；
  - 单次迭代耗时超过周期的 80% 时自动降频一档（§6.5），恢复需连续 30 次低于 50%；
  - **不排队**：慢线落后时丢帧，不补算历史帧（历史帧对实时决策无价值，且会放大 `age`）。
- 与快线的共享：只共享**标定配置**（只读）和 `LatestSlot`（单向写）；不共享任何工作 buffer（避免锁）。

### 4.2 YOLO 怪物检测（含 UI 干扰掩膜）

**输入预处理**

1. 从最新帧按标定的 `detect_rect`（默认整个客户区）做**一次**下采样到模型输入（默认 `640×352`，32 的倍数），letterbox 到 `640×384` 或等比缩放（配置里固定，训练与推理必须一致）。
2. 归一化写入预分配 `float32` buffer（`HWC→CHW` 用 `np.transpose` 视图后 `copyto`，或直接在导出模型里内置 `Div`/`Sub` 节点，减少 Python 侧开销）。
3. 记录 `source_seq` / `source_captured_at`，一路带到输出。

**推理与后处理**

- `InferBackend` 抽象（§6.3）：`run(input_buf) -> raw_outputs`。
- 解码（YOLOv8/v11 风格，输出 `[1, 4+nc, N]`）→ 置信度过滤（默认 `conf ≥ 0.35`）→ `cv2.dnn.NMSBoxes`（`iou=0.5`）。
- 坐标反变换回客户区像素，得到浮点 `bbox`，脚点 `anchor = (cx, y2)`。

**UI 干扰区掩膜（必须有）**

- 由标定 `ui_mask[]` 生成一张与客户区同尺寸的 `uint8` 掩膜（0/1），在**后处理阶段**剔除：
  - 检测框中心落在掩膜内 → 丢弃；
  - `IoU(bbox, mask_bbox) > ui_mask_iou`（默认 0.3）→ 丢弃；
  - 掩膜像素占框面积 `> 50%` → 丢弃（怪被 UI 遮住一半以上，位置不可信）。
- 掩膜区域必含：顶部 HUD（血蓝条/经验条）、小地图、Buff 栏、快捷栏、聊天框、任务追踪、伤害数字密集区（可选）。**不做**整帧涂黑裁剪（会浪费算力），只做后处理剔除。

**输出**

- `MobEntity` 列表（见 §8.2），带 `source_seq`、`source_captured_at`、`conf`、`cls`。已拍板（T5）：`x/y` 改为 `float | None`，`None` = 该维度不可信；因此 `cam` 不可信时 perception 直接留 `None`，无需也不允许填 `0.0`。
- 可选：轻量跟踪（IoU 匹配 + 匈牙利/贪心，仅用于稳定 `track_id`，**不做速度外推**）。跟踪在慢线内完成，跨帧状态仅含 `track_id → last_bbox, last_seen_seq`，容量上限 64。

**与小地图的交叉校验（可选，M3）**

- 若 `MinimapState` 可用且 `cam` 可信：把 YOLO 的屏幕框换算到世界坐标，与小地图怪物点做最近邻匹配；不匹配的点只降 `conf` 置信标记 `minimap_agree=False`，**不丢弃**（小地图分辨率低，会漏）。

### 4.3 Buff 图标视觉检测（连续消失防抖）

**槽位标定**

- `buff_bar` 给出行首槽位与 `slot.size` / `slot.pitch` / `slot.count` / `order`，据此算出每个槽位的 ROI（32×32 级，极小，全槽位合计 < 25KB）。

**单槽判定（三态）**

1. 取槽位 ROI → HSV。
2. "空槽"判据：`S` 均值低、`V` 方差小、边缘能量（Sobel 均值）低，且与标定的 `empty_slot_template` 相似度高（≥ 0.9）。
3. "有图标"判据：非空 && 与图标模板集（`assets/icons/buffs/*.png`）的 `TM_CCOEFF_NORMED` 最大值 ≥ `icon_match_min`（默认 0.72）。
4. 匹配不上任何模板 → **返回 `icon_id=UNKNOWN`**（不猜成最近邻），仍算 `PRESENT`（因为"有东西"这件事是可信的）。
5. 输出 `BuffSlot{index, icon_id, conf, state, absent_for_ms, first_seen_at}`。

**防抖状态机（核心：防"快到期闪烁"导致误补）**

游戏内 buff 在剩余时间很短时图标会闪烁（亮/暗交替，约 0.4~0.6s 周期）。若按单帧判定，会把它当成"已消失"从而触发补 buff，造成浪费与动作抖动。

```
        ┌───────── 连续 present_frames 帧 PRESENT ─────────┐
        ▼                                                 │
   [ABSENT] ──1 帧非空──> [MAYBE_PRESENT] ──1 帧非空──> [PRESENT] ──1 帧空──┐
        ▲                      │ 空                              ▲          │
        │                      └──────────────► [ABSENT]          │          ▼
        │                                                    [MAYBE_ABSENT]
        └──── absent_frames ≥ 3 且 absent_for_ms ≥ 300 ─────────────┘  │
                                          ▲                            │
                                          └──── 任一帧非空（回抖，重置计时）─┘
```

- `MAYBE_ABSENT`（灰区）**不算消失**：对外仍报 `state=PRESENT`，但附 `absent_for_ms`，让决策层自行决定是否激进。
- 只有满足 **`absent_frames ≥ 3`（15Hz 下 ≈ 200ms）且 `absent_for_ms ≥ 300ms`（大于闪烁半周期）** 才进入 `ABSENT`；进入 `ABSENT` 后需**连续 2 帧 PRESENT** 才恢复，防止单帧误亮。
- 采样率自适应：低频（10Hz）时把 `absent_frames` 提高到 4，保证**时基阈值优先于帧数阈值**（帧数只是二次确认）。
- 语义边界：perception 只给"视觉上有没有"，"该不该补"由 `decision` 结合冷却/技能状态判断。`ABSENT` 只是"看不到"的强证据，不等于"已过期"。

### 4.4 慢线输出与坐标换算

- `MobView{mobs: tuple[MobEntity,...], source_seq, source_captured_at, produced_at, backend: str, input_size: (w,h), infer_ms}`。
- 世界坐标（`x/y`）**仅当**本帧 `CameraState.conf ≥ cam_conf_min`（默认 0.6）且 `cam` 与慢线帧的时间差 ≤ 100ms 时才可填；否则 `None`（用旧 `cam` 换算等于猜）。
- 慢线不读快线结果，避免跨线程耦合；`cam` 换算在 `tick()` 组装阶段一次性完成（同一快照内所有 `mob` 使用同一个 `cam` 与同一时间基准）。`cam` 的换算结果由 `world_model` 决定是否采纳（本模块只给候选与置信度）。

---

## 5. 失效语义与新鲜度

### 5.1 "读不到就老实返回 `None`，绝不猜值"

**原则**

1. 每个字段都可为 `None`；`None` 的唯一含义是**"本快照无法给出可信值"**，绝不等价于"0/空/上次值"。
2. **空集 ≠ 未知**：`mobs=()` 表示"看了，没有怪"；`mobs=None` 表示"没看到"（慢线未产出/过期/后端异常）。这个区分必须写进契约，否则决策层会误判"清图完成"。
3. 禁止行为清单（**代码评审红线**）：
   - 用上一次成功值填充本次失败值（hold-last-value）—— 属于 `decision` 的职责；
   - 用插值/线性外推补 `cam`、`hp`；
   - 用 `0.0` / `1.0` / `False` 表达未知；
   - 把"置信度低"悄悄抬成"置信度刚好过阈值"；
   - 在 `except` 里返回默认值而不带 reason。
4. 每个 `None` 都要带 `reason`（枚举），便于 UI 诊断与回放分析：

| reason | 含义 | 典型触发 |
| --- | --- | --- |
| `NO_FRAME` | 本 tick 没有可用帧 | 采集未启动/窗口最小化 |
| `FRAME_TORN` | 帧内容不可信 | 复用帧 `stale=True` 且被当成新画面 / `generation` 中途变化 |
| `STALE` | 数据年龄超阈值 | 慢线卡顿、采集卡死 |
| `ROI_OUT_OF_BOUNDS` | 标定 ROI 超出客户区 | 分辨率/DPI 变化 |
| `ROI_CLIPPED` | ROI 被窗口边缘裁切 | 窗口化拖出屏幕 |
| `TOO_FEW_PIXELS` | 有效像素不足 | 遮挡、UI 隐藏、颜色不匹配 |
| `BROKEN_FILL` | 填充段异常断裂 | 技能特效覆盖 |
| `AMBIGUOUS_EMPTY` | 0 与"读不到"不可分辨 | 血条全空 |
| `LOW_CONF` | 置信度低于阈值 | 模板匹配弱 |
| `MISSING_TERRAIN` | 该地图无地形底图 | 未烘焙 |
| `LOW_PSR` | 配准峰值不显著 | 场景剧变/传送 |
| `NOT_CALIBRATED` | 该分辨率无标定配置 | 首次运行 |
| `BACKEND_ERROR` | 推理后端异常 | ONNX 会话失败 |
| `BUDGET_EXCEEDED` | 单阶段超预算被跳过 | CPU 抢占 |
| `DISABLED` | 该能力被配置关闭 | 低配模式 |
| `WARMING_UP` | 推理后端预热中 | OpenVINO/DML 首帧编译 |

> `Reason` 是**模块内诊断枚举**（进 `PerceptionSnapshot.reasons` 与回放 trace），回答"为什么看不见"；**对外报障**（UI `Notice` / Dashboard 报警）必须翻译成 `core/failcodes.py` 的 `FailCode`（failcodes 是运行期唯一合法的异常词汇表，禁止自造字符串），回答"系统该报什么警"。建议新增的 FailCode 见 §8.5。

### 5.2 三类时间戳

| 字段 | 打点位置 | 用途 |
| --- | --- | --- |
| `captured_at`（float 秒，源自 `Frame.ts_qpc`） | **采集后端拿到画面内容的瞬间**（优先 DXGI `LastPresentTime`，退化取 `grab()` 前的 QPC，见 CAPTURE §1.2） | 一切新鲜度的唯一基准 |
| `produced_at`（float 秒） | 该字段 / 该视图**产出完成**的瞬间 | 区分"采集慢"与"推理慢" |
| `now`（消费者传入） | `core.step()` 调用 `tick(now)` 时取的同源时钟 | 计算 `age`，保证同一快照内时间一致 |

- 三者必须**同源**（QPC 单调时钟），禁止混用 `time.time()`。
- `contracts.FramePacket.captured_at` 若保留，必须明确语义为"单调秒且与 `Frame.ts_qpc` 同源"，否则 `mobs_age_ms` 无法定义——这是本次评审第一诉求（§8.1）。
- 采集侧若拿不到精确的 "present 时刻"，退化用 `grab()` 前时刻，并在 `Frame`/`FramePacket` 标记质量降级（建议字段 `timestamp_quality: "exact" | "coarse"`）。
- 跨进程/跨机器不做时钟对齐（本系统全本地，无此需求）。

### 5.3 `mobs_age_ms` 定义与阈值

```
mobs_age_ms          = (now - mobs.source_captured_at) * 1000              # 检测所依据画面的年龄
mobs_produce_lag_ms  = (mobs.produced_at - mobs.source_captured_at) * 1000 # 推理耗时（不含采集）
fast_age_ms          = (now - snapshot.captured_at) * 1000                 # 快线字段年龄
```

- `mobs_age_ms` 与 `WorldSnapshot.mobs_age_ms` **同名同义**（float 毫秒），由消费者在读取时用 `now` 计算（快照提供 `mobs.source_captured_at` 与辅助方法 `snapshot.mobs_age_ms(now)`）；快照一旦生成，年龄就随时间增长，不能固化在值里。
- 语义：年龄 = "这个结论所依据的画面有多旧"，**不是**"检测跑了多久"。
- 已采纳（`docs/ARCHITECTURE_V2.md` §14）：`WorldSnapshot.mobs_age_ms: float | None = None`，`None` = 感知本轮没有产出。默认值不得用 `0.0` 撒谎（否则未检测时看起来像"刚刚检测到"）。

默认阈值（可配，写在标定 `thresholds` 里）：

| 量 | 阈值 | 超阈值后的行为 |
| --- | --- | --- |
| `fast_age_ms` | 150ms | HP/MP/名字标签 → `None` + `STALE` |
| `mobs_age_ms`（用于**攻击/靠近**类决策） | 250ms | `mobs` 视为不可用于精确打击，`core` 应停止攻击或退化为"方向性"动作 |
| `mobs_age_ms`（用于**粗定位/记忆**） | 800ms | 超过则 `mobs` 整体 `None` |
| `buff_age_ms` | 300ms | Buff 状态 → `None`（不保留 `ABSENT`） |
| `cam_age_ms` | 200ms | `cam` → `None`；`MobEntity.x/y` 一并置 `None` |
| 采集卡死 | 500ms | 置 `AnomalyFlags` 的 `CAPTURE_STALLED` 位，并上报 `FailCode.SENSOR_LOST` |

> 阈值的初值来自"60Hz 下 9 帧 / 15Hz 下 4 帧"的经验值，**M1 必须用实测 p99 延迟重新标定**，并在文档 §11 记录。

### 5.4 降级状态机

`DegradedState{level: 0..3, reasons: tuple, since: float}`（`since` 为进入该等级的单调秒）：

- `L0`：全功能（快线 60Hz + 慢线 15Hz）
- `L1`：慢线降频到 10Hz、Buff 隔帧检测
- `L2`：检测输入降到 `512×288`、关闭交叉校验
- `L3`：仅快线 + 慢线 5Hz 粗检测（保命模式）

触发条件（任一满足，连续 3 个统计窗口）：慢线迭代耗时 p95 > 周期 × 1.2、`mobs_age_ms` p95 > 200ms、采集帧率 < 目标 × 0.8、`BUDGET_EXCEEDED` 计数 > 5/10s。降级/恢复都要写进诊断并可在 UI 显示（普通用户需要知道"为什么变笨了"）。

---

## 6. 算力预算与推理加速选型

### 6.1 目标机器画像（预算基线）

| 项 | 取值（基线机型） | 备注 |
| --- | --- | --- |
| CPU | 4 核 8 线程（i5-1135G7 / R5 5500U 级） | 单核性能是 Python 侧主要瓶颈 |
| GPU | Intel Iris Xe 80EU / AMD Vega 7（**无独显**） | 可用 OpenVINO / DirectML |
| 内存 | 16GB 双通道 | 池化采集帧 + 模型常驻 < 300MB |
| OS | Win10 21H2+ | DirectML 需 DX12 |
| 游戏窗口 | 窗口化 1280×720（默认）/ 1600×900 | 全屏独占采集受限，见 §12 风险 |
| 目标 | 快线 60Hz、慢线 15Hz、CPU ≤ 35% 单核当量、游戏帧率损失 ≤ 5% | |

### 6.2 分项预算表（已按真机素材实测回填，见 §14.2）

快线（每帧，1280×720 客户区）：

| 阶段 | 预算 p99 | 说明 |
| --- | --- | --- |
| ROI 视图 + scratch 拷贝（2 条血条） | 0.20ms | ≤ 30KB 拷贝 |
| 血蓝条 HSV + 列投影 | 0.30ms | 真机 ROI 105×14（§15.2） |
| 小地图（黄点 + 差分 + 配准） | 1.00ms | 内区 179×112，配准降采样到 96×72 |
| 名字标签 | 1.30ms | ROI 240×220，含形态学（实测最贵的一项） |
| 地形配准（仅启用时，30Hz） | 1.20ms | 搜索窗 256×144 梯度相位相关 |
| 异常哨兵（`sentinel_period_frames` 节流） | 0.50ms | 64×36 抽样 + 死亡弹窗模板匹配 |
| 快照组装 + 归一 | 0.10ms | 纯 Python 结构构造 |
| **合计** | **≤ 4.0ms**（含地形配准时 ≤ 4.6ms） | 目标上限 6ms |

慢线（每次迭代，15Hz，槽位 66.7ms）：

| 阶段 | ORT-CPU（本机实测，fp32） | OpenVINO iGPU (fp16) |
| --- | --- | --- |
| 取帧 + letterbox resize + 归一 | 0.6ms | 0.6ms |
| YOLO 推理（640×384，yolo11n 级） | 19.2ms（p50） | **未实测**（本机无核显） |
| 解码头 + NMS + UI 掩膜剔除 | 0.1ms | 0.1ms |
| Buff（10 槽，32×32 模板匹配） | 2.0~3.0ms（未接入，仍为设计值） | 2.0~3.0ms |
| 跟踪（≤64 目标，贪心 IoU） | 0.5ms | 0.5ms |
| **合计** | **≈ 22~25ms** | 待核显机器实测 |

结论：**CPU-only 也能满足 15Hz**（占用槽位 ≈ 30%；实测依据见 §15.6）。iGPU 后端留出的余量可用于 20Hz 或更大输入（如训练分辨率 768）。采集开销（DXGI 复制 + 裁剪约 1~3ms，1080p，见 CAPTURE §1.4）由 capture 模块承担，不计入本预算；`Frame.capture_ms` 可用于对齐两侧统计。

### 6.3 推理加速选型

| 方案 | 适用 | 优点 | 缺点 | 结论 |
| --- | --- | --- | --- | --- |
| **ONNX Runtime CPU**（默认保底） | 全部机器 | 部署简单、无驱动依赖、int8 成熟 | 速度一般 | ✅ **必做基线** |
| **ONNX Runtime + OpenVINO EP** | Intel 核显 | 核显利用率高、fp16/int8 都可、CPU 释放 | 需装 OpenVINO 运行时、首帧编译开销 | ✅ **Intel 首选加速** |
| **ONNX Runtime + DirectML EP** | AMD/其他 DX12 核显 | 覆盖面广、无需额外运行时 | 小模型收益不稳定、显存开销 | ✅ 作为非 Intel 兜底 |
| **OpenVINO 原生 Runtime** | Intel | 峰值最快、支持异步流水 | 多一套 API/包体 | ⚠️ 仅当 EP 不达标时启用 |
| **TensorRT** | NVIDIA | 最快 | 目标机器无独显 | ❌ 排除 |
| **OpenCV DNN** | — | 零额外依赖 | CPU 后端慢、算子支持有限 | ❌ 不用于主路径 |
| **NCNN / MNN** | 可选 | 轻量、ARM 友好 | 生态与量化工具链弱 | ⚠️ 备选 |

**推荐路线（按里程碑渐进）**

1. **M1**：只做快线，不引入推理运行时（OpenCV + numpy 足够，零额外依赖，便于先把标定/契约打通）。
2. **M2/M3**：导出 ONNX（`opset 17`，**固定输入尺寸**，`dynamic_axes=None`），先跑 ORT-CPU int8 基线；再按 CPU 厂商自动切 EP：
   - Intel → `OpenVINOExecutionProvider`（`device_type=GPU`，fp16）
   - AMD/其他 → `DmlExecutionProvider`
   - 检测失败/无驱动 → 回落 CPU，并在诊断里报 `backend=ort-cpu(fallback)`
3. 量化策略：
   - `int8`（static，PTQ）：校准集取**本项目自己的** 300~500 帧（含 UI 遮挡、技能特效、不同地图），不要用公开数据集校准；
   - iGPU fp16：几乎无损，优先；
   - 量化后必须跑 §11 的验收指标，掉点 > 2% mAP 则回退 fp32/int8-CPU 组合。

**模型建议**

- 规模：YOLOv8n / YOLO11n 级（`~3M` 参数）；类别数尽量少（怪物 + 可选"玩家/自机"），`nc` 越小后处理越便宜。
  现有权重就是 `yolo11n` + **单类 `mob`**（§15.6）。
- 输入：`640×384`（32 对齐，匹配 16:9 客户区的 letterbox），或按"角色尺寸占比"标定后选 `512×288` 降级档；
  训练分辨率 768 时要评估 640 档的小目标掉点（§15.6 第 4 条建议）。
- 训练数据必须包含：UI 遮挡样本、技能特效覆盖、不同地图背景、不同亮度/透明度设置、近战贴身（大目标）与远距离（小目标）；
  **必须包含 NPC/宠物负样本**——单类 `mob` 实测会把狐狸 NPC 当成怪（§15.6）。
- 导出后做一次 `onnx-simplifier` + 常量折叠；**注意 ultralytics 导出的 ONNX 默认不含 `/255` 归一化**（实测，§15.6），
  要么调用方自己归一化（当前标定 `normalize_in_graph=false`），要么显式把 `Div` 塞进图里，二选一，不能两头都不做。

### 6.4 线程/库配置细节（易踩坑）

- `cv2.setNumThreads(2)`（慢线）/ `1`（快线、core 线程）；ORT 侧 `intra_op_num_threads=3`、`inter_op_num_threads=1`，避免与 OpenCV 抢核。
- ORT `SessionOptions`：`graph_optimization_level=ORT_ENABLE_ALL`、`execution_mode=SEQUENTIAL`；Windows 下 `enable_mem_pattern=True`，输入输出张量**预分配并复用**（不要每帧 `np.zeros`）。
- 首帧编译/预热：启动时用 3 次 dummy 推理预热（OpenVINO/DirectML 首次编译可能 1~3s），预热在后台线程完成，期间慢线输出 `None` + `reason=WARMING_UP`（新增 reason）。
- GIL：`cv2` 与 `numpy` 大数组运算会释放 GIL，但**不要**在慢线里写 Python 循环处理 8400 个候选框（用 numpy 布尔索引 + `cv2.dnn.NMSBoxes`）。
- 内存：池化帧 3 × 1280×720×4（BGRA8）≈ 11MB（capture 侧池 2~3 张），模型 + 工作区 < 300MB，整体 RSS 目标 < 600MB。
- 电源策略：笔记本插电/电池可能触发降频，性能统计必须记录 `power_source`，否则"集显笔记本实测"不可比。

### 6.5 降级阶梯（对应 §5.4）

| 级别 | 快线 | 慢线 | 触发后的预期耗时 |
| --- | --- | --- | --- |
| L0 | 全开 60Hz | 15Hz / 640×384 | 快 4~6ms，慢 12~26ms |
| L1 | 全开 60Hz | 10Hz / 640×384，Buff 隔帧 | 慢线占用减半 |
| L2 | 地形配准关，哨兵 1Hz | 10Hz / 512×288 | 快 ≤ 4ms，慢 ≈ 8~15ms |
| L3 | 仅血蓝条 + 哨兵 30Hz | 5Hz / 512×288 | 总占用 < 15% |

---

## 7. 标定输入格式（M1/M3）

### 7.1 总体约定

- 格式：**JSON**（UTF-8，无注释），文件名 `calib/<profile_id>.json`；`schema_version` 必填，加载时严格校验，未知字段报错（避免拼写错误静默失效）。
- `profile_id` 生成规则：`<os>_<client_w>x<client_h>_<dpi%>_<ui_skin>`，如 `win10_1280x720_100pct_default`。
- 配置文件带 `hash`（规范化 JSON 的 sha256），`replay_v2` 必须把该 hash 写入回放元数据，保证"同一帧 + 同一配置 = 同一结果"。
- 加载器（`perception/calib/loader.py`，M1 实现）负责：schema 校验 → 归一化为内部 dataclass（**运行时不再出现 dict 访问**）→ 交叉校验（ROI 是否越界、HSV 区间合法性 `h_min ≤ h_max`、slot 数量与 ROI 宽度自洽）。
- 注意：标定的 `schema_version`（字符串，如 `perception.calib/1`）与 `core.contracts.SCHEMA_VERSION`（整数契约版本）是**两套独立版本**，不得互相替代或混用。
- 所有"默认值"只存在于 schema 的 `default` 文档中，**运行时不允许隐式 fallback**：缺字段即报错（宁可启动失败，也不要静默用错阈值）。

### 7.2 完整示例

```json
{
  "schema_version": "perception.calib/1",
  "profile_id": "win10_1280x720_100pct_default",
  "created_at": "2026-12-31T10:00:00+08:00",
  "author": "calibrator",
  "capture": {
    "window_title_regex": "^MapleStory",
    "client_size": [1280, 720],
    "dpi_scale": 1.0,
    "window_mode": "windowed"
  },
  "roi": {
    "hp_bar":   { "x": 32,  "y": 96,  "w": 214, "h": 16, "inset": 2, "fill_dir": "ltr" },
    "mp_bar":   { "x": 32,  "y": 116, "w": 214, "h": 16, "inset": 2, "fill_dir": "ltr" },
    "minimap":  { "x": 12,  "y": 12,  "w": 168, "h": 128, "border": { "mode": "auto", "tol": 12 } },
    "name_tag": { "x": 520, "y": 300, "w": 240, "h": 180, "center_priority": true },
    "buff_bar": { "x": 900, "y": 8,   "w": 372, "h": 40,
                  "slot": { "size": 32, "pitch": 36, "count": 10, "order": "ltr" } },
    "detect_rect": { "x": 0, "y": 0, "w": 1280, "h": 720 },
    "anomaly": {
      "death_modal":      { "x": 400, "y": 220, "w": 480, "h": 280 },
      "lie_modal":        { "x": 420, "y": 240, "w": 440, "h": 240 },
      "disconnect_modal": { "x": 420, "y": 240, "w": 440, "h": 240 }
    }
  },
  "ui_mask": [
    { "x": 0,   "y": 0,   "w": 1280, "h": 60,  "reason": "top_hud" },
    { "x": 0,   "y": 60,  "w": 260,  "h": 90,  "reason": "status_bars" },
    { "x": 12,  "y": 12,  "w": 168,  "h": 128, "reason": "minimap" },
    { "x": 900, "y": 8,   "w": 372,  "h": 40,  "reason": "buff_bar" },
    { "x": 0,   "y": 640, "w": 1280, "h": 80,  "reason": "bottom_hud" }
  ],
  "hsv": {
    "hp": { "ranges": [[0, 8, 120, 255, 90, 255], [172, 180, 120, 255, 90, 255]],
            "min_col_ratio": 0.5, "min_occupancy": 0.03, "empty_confirm_frames": 3 },
    "mp": { "ranges": [[100, 130, 110, 255, 90, 255]],
            "min_col_ratio": 0.5, "min_occupancy": 0.03, "empty_confirm_frames": 3 },
    "minimap_border": { "s_max": 40, "v_min": 200 },
    "minimap_dot":    { "ranges": [[18, 38, 140, 255, 150, 255]],
                        "area_min": 4, "area_max": 400 },
    "name_tag":       { "s_max": 60, "v_min": 200, "row_h_min": 8, "row_h_max": 20 }
  },
  "thresholds": {
    "det_conf": 0.35,
    "nms_iou": 0.5,
    "ui_mask_iou": 0.3,
    "ui_mask_cover": 0.5,
    "buff_icon_match_min": 0.72,
    "buff_empty_match_min": 0.90,
    "buff_absent_frames": 3,
    "buff_absent_ms": 300,
    "buff_present_frames": 2,
    "cam_conf_min": 0.6,
    "rotate_psr_min": 5.0,
    "terrain_psr_min": 6.0,
    "stale_fast_ms": 150,
    "stale_mobs_ms": 250,
    "stale_mobs_hard_ms": 800,
    "stale_buff_ms": 300,
    "stale_cam_ms": 200,
    "black_luma": 8,
    "black_ms": 1500,
    "capture_stall_ms": 500
  },
  "terrain": {
    "map_id": 100000000,
    "plate": "assets/terrain/100000000/plate_1280x720.png",
    "meta": "assets/terrain/100000000/meta.json",
    "px_per_unit": 1.0,
    "origin": [0, 0],
    "search_radius": 24,
    "enabled_when_minimap_down": true
  },
  "model": {
    "path": "models/mob_yolo11n_int8.onnx",
    "input_size": [640, 352],
    "classes": ["snail", "mushroom", "slime"],
    "normalize_in_graph": true,
    "backend_preference": ["openvino", "dml", "cpu"]
  },
  "hash": "sha256:0000000000000000000000000000000000000000000000000000000000000000"
}
```

### 7.3 字段说明（要点）

| 字段 | 类型 | 约束 / 说明 |
| --- | --- | --- |
| `roi.*` | 对象 | 客户区像素；`inset` 为该 ROI 的内缩像素（去掉描边/圆角） |
| `roi.*.fill_dir` | `"ltr"`/`"rtl"`/`"ttb"`/`"btb"` | 血条填充方向，MP 有的皮肤反向填充 |
| `roi.minimap.border.mode` | `"auto"`/`"manual"` | `auto`＝在 ROI 内搜近白边框得内区（默认设计）；`manual`＝ROI 直接就是内区（固定 UI，私服真机标定用这个，理由见 §15.2） |
| `roi.buff_bar.slot` | 对象 | `count × pitch ≤ w` 必须成立，否则加载失败 |
| `roi.anomaly.death_template` | 对象（可选） | `{path, match_min, search_pad}`：真截图截取的死亡弹窗模板（相对仓库根）+ NCC 门限；**可选**，缺省时死亡判据退回"灰屏 + 名字标签消失"单通路 |
| `ui_mask[]` | 数组 | 可重叠；生成 uint8 掩膜时取并集 |
| `hsv.*.ranges` | 数组 | 每项为 `[h_min,h_max,s_min,s_max,v_min,v_max]`，OpenCV `H∈[0,180]`，**顺序固定，不做猜测** |
| `thresholds.*` | 数值 | 全部有明确物理含义（ms / px / 比例 / 相似度），禁止"魔法数字"散落在代码里 |
| `terrain.*` | 对象 | 由离线烘焙产出；`enabled_when_minimap_down` 控制 §3.5 启用条件 |
| `model.backend_preference` | 数组 | 按序探测，全部失败回落 `cpu` 并报诊断 |
| `hash` | 字符串 | 规范化 JSON（键排序、去空白）sha256，`replay_v2` 一致性校验用 |

### 7.4 标定流程与产物（M1/M3 需要项目方提供的输入）

**标定工具（M1 交付，仅离线脚本）**：给定 1 张截图 + `profile_id`，交互/参数化得出 ROI，输出 JSON 草稿 + 可视化预览图（ROI 框、HSV mask、黄点、名字标签框叠加），供人工确认。**配置文件必须可人工审阅**，不能是二进制。

**M1 需要的最小输入集**（由项目负责人提供，放入 `_refs/incoming/`，我只读并登记 hash）：

1. 游戏窗口化截图 ≥ 6 张：满血/半血/空血 × 小地图开/关（PNG 无损，客户区 1:1，无缩放）。
2. 同一分辨率下"死亡 / 掉线 / 测谎"三个弹窗各 1 张。
3. Buff 栏"满 / 部分 / 全空 / 临近到期闪烁"各 1 张（最好含 2 段 10s 录屏）。
4. 至少 2 个不同地图的完整画面（用于名字标签与地形配准调参）。

**M3 需要的额外输入集**：

1. YOLO 标注数据集（YOLO txt 格式）：≥ 2000 帧，≥ 3 张地图，含 UI 遮挡与技能特效，且**划分好 train/val**（同一段录屏不能跨集）。
2. Buff 图标截取集（每个图标 ≥ 20 张，含 CD 灰态与选中高亮态）。
3. 目标地图的解包静态地形产物（若希望启用"无小地图反推 cam"）。

**产物目录约定**

```
assets/
  terrain/<map_id>/{plate_<res>.png, meta.json}
  icons/buffs/<icon_name>/*.png
  templates/{name_tag_chars/, anomaly_modals/}
perception/calib/templates/<profile_id>_*.png     # 已落地：death_modal_winms_1280x720.png
perception/calib/<profile_id>.json
models/best.pt                                     # 现有权重（单类 "mob"）
models/mob_yolo11n_<size>.onnx                     # 由 best.pt 导出后可放这里（当前未入库）
```

---

## 8. 对 `core/contracts.py` 的字段补充建议（提交核心架构评审）

> 本节已按仓库现有 [contracts.py](../core/contracts.py)（`SCHEMA_VERSION = 1`）逐字段核对，**不再是凭空建议稿**。原则：perception 只填事实字段，不填决策字段；所有增补都需 core 冻结时 `SCHEMA_VERSION += 1` 并在 `docs/ARCHITECTURE_V2.md` 契约表登记（contracts 模块第 3 条铁律）。

### 8.0 现有契约事实核对与表决项

**核对结果**

| 对象 | 现有字段（v1） | 感知侧缺失 / 冲突 | 后果 |
| --- | --- | --- | --- |
| `FramePacket` | `frame_seq, captured_at(float), width, height, is_black, window_focused, source_name` | 元信息：`content_seq`、`generation`、`client_rect`、`dpi_scale`、`stale`；像素通道**不进 contracts**（T2 已拍板，由 `capture.Frame` 提供） | 缺 `client_rect`/`dpi_scale` 标定必然错位；缺 `generation`/`content_seq` 无法区分"复用帧"与"后端重建" |
| `MobEntity` | `mob_id, x, y, platform_id, cls, conf, detected_at`（`x/y` 已改 `float \| None`，T5 已采纳） | 屏幕 `bbox`/`anchor`、`source_frame_seq`、`track_id`、`is_boss`（`world_ok` 已不需要） | 无 `bbox` 则 UI 无法画框、decision 无法判"贴脸/远端"；`x/y=None` 需消费方显式处理 |
| `WorldSnapshot` | `mobs: tuple = ()`、`mobs_age_ms: float \| None = None`（已采纳）、`hp_ratio/mp_ratio: float \| None`、`world: WorldState` | `mobs` 的"空 vs 未知"标志、`buffs`、异常位图、感知健康度 | `mobs` 默认 `()` 仍会静默撒谎（从未检测时也像"刚看过、没有怪"）；`mobs_age_ms` 的 `None` 语义已修正 |
| `WorldState` | `cam_x, cam_y, loc_source, confidence, ...` | 基本够用 | perception 只提供 cam 候选与 `source`，最终由 world_model 填 `WorldState` |

**表决项（建议 M1 骨架冻结前一次性定稿）**

| 编号 | 议题 | 我方建议 |
| --- | --- | --- |
| T1 | 时钟不统一：contracts 用 float 秒、`capture.Frame` 用 `ts_qpc`、UI `Notice` 用 `ts_mono_ns` | 以 QPC 为唯一源；contracts 提供 `qpc_to_sec()` 换算函数，感知快照边界统一为 float 秒 |
| T2 | `FramePacket` 是否需要像素通道 | **已拍板**：不携带 `memoryview`，保持纯元信息；perception 直接消费 `capture.Frame`（`buf`/`stride`/`generation` 都在 `Frame` 上） |
| T3 | `mobs_age_ms` 默认值 | **已采纳**（`ARCHITECTURE_V2.md` §14）：`float \| None = None`，`None` = 从未产出 |
| T4 | `mobs` 空集与未知 | 新增 `mobs_valid: bool = False`（`False` 时 core 不得据此判断"清图完成"） |
| T5 | `MobEntity.x/y` 可空性 | **已拍板**：`x/y: float \| None`（`None` = 该维度不可信），核心架构同步契约中；不再引入 `world_ok` |
| T6 | 反向反馈通道 | 新增 `PerceptionHints{moving_command: bool, last_move_at: float, expected_map_id: str \| None}`（core → perception，只读），用于 §3.6 卡地形判定；不复用 `WorldSnapshot` 反读（会造成循环依赖） |
| T7 | 平台归属分工 | `MobEntity.platform_id` 由 **world_model** 填（perception 不猜平台，默认 `-1` 表示未定） |
| T8 | 接口形态 | **拉**：`perception.tick(now: float) -> PerceptionSnapshot`；不使用回调推送（避免重入、便于回放） |

### 8.1 `FramePacket`（差异 + 建议）

```python
@dataclass(frozen=True, slots=True)
class FramePacket:
    # 定位（T2 已拍板）：FramePacket 只承载纯元信息，不含任何像素通道；
    # 像素由 capture.Frame 直接交给 perception，contracts 不引 numpy/memoryview 语义。
    frame_seq: int
    captured_at: float            # 单调秒；必须与 capture.Frame.ts_qpc 同源
    width: int
    height: int
    is_black: bool
    window_focused: bool
    source_name: str
    # ---- 建议新增（均为元信息，仍有默认值，不破坏既有构造点） ----
    content_seq: int = 0          # 仅"确有新画面"时递增；区分复用帧
    generation: int = 0           # 后端重建代数；变化即坐标/缓存失效
    client_rect: tuple[int, int, int, int] = (0, 0, 0, 0)  # 客户区物理像素矩形
    dpi_scale: float = 1.0
    fmt: str = "BGRA8"
    stride: int = 0               # 0 表示紧致打包；仅作诊断，像素由 Frame 提供
    stale: bool = False
    timestamp_quality: str = "exact"   # "exact" | "coarse"
    capture_ms: float = 0.0       # 采集耗时，用于区分"采集慢/推理慢"
```

理由（按重要性排序）：

1. **`captured_at` 的时钟语义必须写死为"单调秒、源自 QPC"**：`mobs_age_ms` 全部建立在此之上，若它其实是墙上时钟，年龄会在系统对时/夏令时切换时跳变。
2. `content_seq` + `stale` 让"相机静止导致的复用帧"与"链路卡死"可区分（CAPTURE §1.6 已定义，contracts 未承接）。
3. `client_rect` + `dpi_scale` 是 ROI 坐标系的唯一来源，缺任一项标定必然错位（CAPTURE §2.5 已强调 DPI 感知）。
4. `generation` 是缓存失效的触发器：必须能在快照里看到，否则 perception 只能靠"猜它变了"。
5. `fmt` / `stride` 仅作诊断与日志；**像素本体不从 `FramePacket` 取**（T2 已拍板），感知直接消费 `capture.Frame.buf` 并按 `Frame.stride` 构造视图。

### 8.2 `MobEntity`（差异 + 建议）

```python
@dataclass(frozen=True, slots=True)
class MobEntity:
    # ---- 现有 ----
    mob_id: int
    x: float | None               # 【已采纳 T5】None = 该维度不可信
    y: float | None               # 【已采纳 T5】None = 该维度不可信
    platform_id: int              # 【分工】world_model 填；perception 留 -1
    cls: str
    conf: float
    detected_at: float            # 【语义澄清】= 源帧 captured_at，不是后处理完成时刻
    # ---- 建议新增 ----
    bbox: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)  # 客户区像素
    anchor: tuple[float, float] = (0.0, 0.0)                        # 脚点 (cx, y2)
    source_frame_seq: int = 0
    track_id: int = -1            # 慢线内短期跟踪 id；-1 = 无
    is_boss: bool = False
    minimap_agree: bool | None = None   # None = 未校验
```

关键点：

1. `detected_at` 必须是**源帧采集时刻**而不是"我算完的时刻"，否则 `mobs_age_ms` 会把推理耗时算进新鲜度，导致决策层误判"怪很旧"。
2. `bbox`/`anchor` 是 `decision` 与 UI 叠加层（UI_SPEC §Overlay 平台/目标框）都需要的，且必须由 perception 提供——**不能让 UI 或 decision 自己从世界坐标反推屏幕坐标**（那等于复制一套相机模型）。
3. `x/y` 可空已拍板（T5），因此不再需要 `world_ok` 标志：`cam` 不可信时直接留 `None`，消费方（world_model/core）见到 `None` 即视为该维度未知。**红线不变**：绝不接受"cam 不可信时填 `0.0` 当没事"。

### 8.3 `WorldSnapshot`（差异 + 建议）

```python
@dataclass(frozen=True, slots=True)
class WorldSnapshot:
    # ---- 现有（mobs_age_ms 已按 §14 改为 None；mobs_valid 仍待裁定） ----
    mobs: tuple[MobEntity, ...] = ()
    mobs_age_ms: float | None = None      # 【已采纳】None = 感知本轮从未产出
    mobs_valid: bool = False              # 【建议新增】空集 ≠ 未知
    hp_ratio: float | None = None         # 已正确；注释需写明 None ≠ 0.0
    mp_ratio: float | None = None
    # ---- 建议新增 ----
    buffs: tuple[BuffSlot, ...] | None = None
    buffs_age_ms: float | None = None
    anomaly_bits: int = 0                 # 位掩码；翻译成 FailCode 由 core 做
    perception_health: PerceptionHealth | None = None
```

`loc_source` 映射建议（world_model 填 `WorldState.loc_source` 时使用）：

| 情形 | 建议取值 |
| --- | --- |
| 小地图滚动配准 或 地形配准成功 | `LocSource.FAST`（快线提供） |
| 仅慢线 YOLO 交叉校验可用 | `LocSource.SLOW` |
| 快慢线一致且 `conf` 均达标 | `LocSource.FUSED` |
| 全部失效、world_model 用上次速度外推 | `LocSource.DEAD_RECKON`（**仅 world_model 可用，perception 永不给此值**） |

> 注意：`DEAD_RECKON` 是我方明确要求保留给 world_model 的——perception 若也开始"猜"，误差来源将无法定位（§8.0 T3/T5 同理）。

### 8.4 新增结构（建议，命名与单位对齐 contracts 风格）

```python
class Reason(str, Enum):        # 模块内诊断枚举，见 §5.1；对外报障一律用 FailCode
    ...

@dataclass(frozen=True, slots=True)
class Ratio:                    # 血蓝条
    value: float                # 0~1
    conf: float | None
    roi_clipped: bool

@dataclass(frozen=True, slots=True)
class MinimapDot:
    x: float
    y: float
    kind: str                   # "mob" | "self" | "other_player" | "portal" | "unknown"
    area: int

@dataclass(frozen=True, slots=True)
class MinimapState:
    inner_rect: tuple[int, int, int, int]
    dots: tuple[MinimapDot, ...]
    source: str                 # "scrolling" | "static_map"
    conf: float

@dataclass(frozen=True, slots=True)
class CameraState:              # 相机**候选**；是否采信由 world_model 决定
    x: float
    y: float
    conf: float
    source: str                 # "minimap" | "terrain"

@dataclass(frozen=True, slots=True)
class NameTagState:
    bbox: tuple[float, float, float, float]
    center: tuple[float, float]
    conf: float | None

@dataclass(frozen=True, slots=True)
class BuffSlot:
    index: int
    icon_id: str | None         # None / "UNKNOWN" 均表示未识别出具体图标
    conf: float | None
    state: str                  # "PRESENT" | "MAYBE_ABSENT" | "ABSENT"
    absent_for_ms: float

@dataclass(frozen=True, slots=True)
class MobView:                  # 慢线整体产出（不可变）
    mobs: tuple[MobEntity, ...] # () = 看了没有；"没看到"由 PerceptionSnapshot.mobs=None 表达
    source_seq: int
    source_captured_at: float
    produced_at: float
    backend: str
    input_size: tuple[int, int]
    infer_ms: float

@dataclass(frozen=True, slots=True)
class AnomalyFlags:
    bits: int                   # 位掩码
    conf: Mapping[str, float]
    first_seen_at: Mapping[str, float]

@dataclass(frozen=True, slots=True)
class DegradedState:
    level: int                  # 0..3，见 §5.4
    reasons: tuple[str, ...]
    since: float

@dataclass(frozen=True, slots=True)
class PerceptionHealth:         # 进 WorldSnapshot.perception_health 与 UI 诊断面板
    backend: str                # "ort-cpu" | "openvino" | "dml" | "none"
    degraded: DegradedState
    fast_ms_p99: float
    slow_ms_p95: float
    calib_hash: str
    model_hash: str

@dataclass(frozen=True, slots=True)
class PerceptionSnapshot:       # perception 唯一交付物（world_model 消费）
    seq: int
    captured_at: float          # 快线所用帧的采集时刻（单调秒）
    now: float                  # 组装时刻（同源时钟）
    hp: Ratio | None
    mp: Ratio | None
    cam: CameraState | None
    minimap: MinimapState | None
    self_tag: NameTagState | None
    mobs: MobView | None        # None = 未产出 / 过期 / 已作废
    buffs: tuple[BuffSlot, ...] | None
    anomalies: AnomalyFlags
    reasons: Mapping[str, Reason]
    degraded: DegradedState
    health: PerceptionHealth

    def mobs_age_ms(self, now: float) -> float | None: ...
```

### 8.5 `FailCode` 对齐（`core/failcodes.py`）

现有枚举**已足够覆盖主要感知事件**，不需要自造字符串（failcodes 明确"所有模块报障必须用这里的枚举"）：

| 感知事件 | 现有 FailCode | 备注 |
| --- | --- | --- |
| 测谎/验证弹窗 | `LIE_DETECT` | 已有，直接复用 |
| 死亡 / 血量归零确认 | `HP_EMPTY_ALERT` | 已有；与 §5.1 的 `AMBIGUOUS_EMPTY` 区分（后者不报警，只判空） |
| 采集失联 / 卡死 / 全帧不可用 | `SENSOR_LOST` | 已有 |
| 窗口失焦 / 最小化 | `INPUT_UNFOCUSED` | 已有（主要来自 capture，感知侧复核） |
| 传送 / 换图 | `MAP_CHANGED` | 已有 |
| 卡地形（相机长时间不变 + 仍在发移动键） | `STUCK` | 已有；需 T6 反馈通道 |
| 其他 | `UNKNOWN` | 兜底，禁止自定义字符串 |

**建议新增 3 个（克制，避免词汇表膨胀）**：

| 建议新增 | 语义 | 触发条件 |
| --- | --- | --- |
| `CALIB_MISMATCH` | 标定与当前画面对不上 | `client_rect`/`dpi_scale` 与 `calib` 不符，或白框位置偏移 > 8px 持续 5s |
| `PERCEPT_BLIND` | 整体失明（非单字段） | 快线全部字段同时 `None` 且持续 ≥ 1s（用于把"眼瞎"与"这帧没血条"区分开） |
| `INFER_BACKEND_DOWN` | 推理后端不可用 | 会话创建失败 / 连续 5 次推理异常且回落 CPU 后仍失败 |

**不建议**新增 `BUFF_UNREADABLE` 之类的细分码：buff 不可读属于"局部看不清"，用 `PERCEPT_BLIND` / `SENSOR_LOST` 的语义边界已能覆盖，细粒度信息放 `Reason` 与 `Notice.payload` 即可。

### 8.6 需要在评审中确定的语义（我方立场）

| # | 议题 | 我方建议 | 理由 |
| --- | --- | --- | --- |
| 1 | 谁负责 `hold-last-value` / 轨迹外推 | **`decision` / `world_model`**，perception 不做 | 感知保持忠实，否则离线回放无法定位误差来源 |
| 2 | `None` 的载体 | `Optional` + `reasons` 映射（MVP 简单） vs `Valid[T]{value, reason}`（更严谨） | 建议 MVP 用前者，M3 若字段膨胀再升级 |
| 3 | 推 vs 拉 | **拉**：`core.step()` 调 `perception.tick(now)` | 纯函数、可复现、避免回调重入 |
| 4 | `mobs_age_ms` 归属 | 快照给 `mobs.source_captured_at` + 辅助方法，**消费者算** | 快照生成后年龄持续增长，固化会失真 |
| 5 | `MobEntity.x/y` 是否可空 | **已拍板**：可空（T5），不再加 `world_ok` | 避免"用旧相机算新坐标"的静默错误 |
| 6 | 空集与未知的区分 | **必须区分** `()` 与 `None`（T4） | 否则"清图完成"会被误判 |
| 7 | 时间单位 | 时间戳 float 秒（QPC 同源）、时长 float ms（T1） | 与现有 contracts 字段对齐，避免全局改造 |
| 8 | 快照能否跨 tick 持有 | 允许（frozen），但 `age` 必须由调用方传入 `now` 重算 | 便于 core 做缓存判断 |
| 9 | `track_id` 语义 | 仅"慢线内部短期稳定"，不承诺跨遮挡/跨地图 | 避免 core 依赖不可靠 id |
| 10 | 诊断字段位置 | 进 `reasons` / `degraded` / `health`，不散落 | UI 要能展示"为什么变笨了" |
| 11 | 反向反馈 `PerceptionHints` | 新增（T6） | 纯视觉无法区分"站着"与"卡着" |
| 12 | 快照分配开销 | `slots=True` + `frozen=True` + 复用容器 | 60Hz 下避免 GC 抖动 |

### 8.7 待核心确认的风险项

- 若 `FramePacket` 的 `captured_at` 实际是墙上时钟（而非 QPC 单调源），`age` 体系必须整体改为"逻辑帧号 + 已知映射"，请在 M1 骨架冻结前定稿（T1）。
- 若 `capture.Frame` 未实际提供 `content_seq` / `generation` / `stale`（CAPTURE §1.2 已设计提供，需 M1 落地核对），感知将无法区分"画面静止复用帧"与"链路卡死"，会把正常站立误判为卡屏——这是最可能引发误报警的一条（T2）。
- 若 core 拒绝 T6 反向反馈，则"卡地形"判定降级为"只报 cam 长时间不变"，由 core 结合自身指令判断，可接受但会多一次耦合。
- `SCHEMA_VERSION` 从 1 → 2 的变更建议**一次性合并**（T1/T3/T4/T5 一起），避免 `replay_v2` 多次迁移；变更后必须同步 `docs/ARCHITECTURE_V2.md` 契约表。

---

## 9. 与 `replay_v2` / `consolidator` 的契约

1. **确定性要求**：给定（录制的原始帧序列 + `calib` hash + 模型 hash + 起始单调时钟），离线回放必须逐帧产出与实时一致的 `PerceptionSnapshot`。因此：
   - 所有限频节流（哨兵 2Hz、地形 30Hz、降级判定）必须基于**帧序号与时间戳的确定性规则**，不能依赖 `wall clock` 抖动；
   - 禁止 `random`（跟踪/多候选打破平局时用"按面积/按 x 排序"等确定性规则）。
2. **回放时钟**：注入 `Clock` 接口（实时 = QPC，回放 = 录制的 `ts_qpc` 序列），perception 内部不直接调用 `time`。
3. **追踪产物**（供 `consolidator` 做数据清洗与回归）：可选导出 `perception_trace.jsonl`，每帧一行：

```json
{"seq": 10231, "captured_at": 982.310, "hp": 0.87, "mp": 0.42,
 "cam": {"x": 312.4, "y": 88.0, "conf": 0.81, "source": "minimap"},
 "mobs": [{"cls": "snail", "conf": 0.74, "bbox": [612, 421, 658, 470], "track_id": 3}],
 "buffs": [{"index": 0, "icon_id": "haste", "state": "PRESENT"}],
 "anomalies": 0, "reasons": {}, "degraded": 0,
 "timing": {"fast_ms": 3.9, "slow_ms": 21.4, "mobs_age_ms": 47.0}}
```

4. **配置演进**：`schema_version` 升版时必须提供迁移脚本；`replay_v2` 遇到未知版本直接失败（不静默降级）。

---

## 10. 按需参考清单（历史资产，由项目负责人按文件提供）

> 约束：本仓库为独立新建项目，**我不访问旧仓库**。以下资产若需要，请负责人按"提供方式"放入本仓库指定目录（只读），我登记 sha256 后使用；未提供的项默认以"重新设计"处理，不阻塞 M1。

| # | 资产 | 用途 | 需要里程碑 | 提供方式 | 优先级 |
| --- | --- | --- | --- | --- | --- |
| 1 | 旧 YOLO 权重（`.pt` / `.onnx`，怪物检测） | 作为 M3 基线，对比新训练结果；必要时做蒸馏/初始化 | M3 | `_refs/incoming/models/*.onnx` | 高 |
| 2 | 旧训练配置与数据集划分（`data.yaml`、类别清单） | 对齐类别命名，避免 `cls_id` 语义漂移 | M3 | `_refs/incoming/dataset_meta/` | 高 |
| 3 | 旧标注数据集（YOLO txt + 图，或压缩包） | 扩充训练样本；我需重新做清洗与去重 | M3 | `_refs/incoming/dataset/`（≤ 5GB） | 中 |
| 4 | 旧血蓝条 HSV 常量与 ROI 参数 | 作为标定初值，减少调参时间 | M1 | `_refs/incoming/legacy_calib/*.json/.py` | 高 |
| 5 | 旧小地图识别实现（黄点/滚动掩膜代码片段） | 复用经验，避免重复踩坑（仅参考思路，不直接并入） | M1 | `_refs/incoming/legacy_perception/`（代码片段） | 中 |
| 6 | 旧地形配准/解包地图数据 | 判断是否可直接生成 `assets/terrain/plate` | M1/M3 | `_refs/incoming/terrain/`（含格式说明） | 中 |
| 7 | Buff 图标素材/旧 buff 识别思路 | 建立图标模板库与防抖参数初值 | M3 | `_refs/incoming/buffs/`（PNG 切片） | 中 |
| 8 | 异常弹窗模板图（死亡/掉线/测谎） | 哨兵模板匹配的初值 | M1 | `_refs/incoming/templates/anomaly/` | 高 |
| 9 | 真实游戏录屏（≥ 10min，无损，固定分辨率） | 离线回放与性能/精度评测基线 | M1/M3 | `_refs/incoming/video/`（或告知路径自取） | 高 |
| 10 | 旧版本已知问题清单（误检/漏检的典型场景） | 指导数据增强与验收用例设计 | M3 | 文本/文档 | 低 |

**提供格式建议**：每个资产附一行说明（来源版本、分辨率、采集时间、是否有隐私/账号信息需打码）。凡是含账号昵称/聊天的录屏，请先打码或提供"可公开片段"。

---

## 11. 里程碑与验收指标

### M1（快线打通）

| 指标 | 目标 | 测法 |
| --- | --- | --- |
| HP/MP 读取误差 | 绝对误差 ≤ 1.5%（满条），p99 ≤ 2.5% | 人工标注 200 帧对比 |
| 判空正确率 | 在"不可读"样本上返回 `None` 的召回 ≥ 98% | 构造遮挡/隐藏 UI/错分辨率样本 |
| 小地图黄点 | 召回 ≥ 95%，误检 ≤ 1 点/帧 | 人工标注 300 帧 |
| `cam` 稳定性 | 静止时抖动 ≤ 1px；滚动时漂移 ≤ 2px/1000 帧 | 对照回放 |
| 名字标签 | 正常游戏内命中率 ≥ 97%，误检 ≤ 0.5% | 500 帧 |
| 快线耗时 | p99 ≤ 6ms（1280×720，iGPU 笔记本） | 内置计时直方图 |
| 异常哨兵 | 死亡/掉线/测谎 触发延迟 ≤ 800ms，误报 ≤ 1 次/10min | 20min 实录 |
| 崩溃/异常 | 连续 60min 无未捕获异常，无内存增长 > 50MB | 浸泡测试 |

### M3（慢线闭环）

| 指标 | 目标 | 测法 |
| --- | --- | --- |
| 怪物检测 | mAP@0.5 ≥ 0.85（验证集 ≥ 500 帧，≥ 3 地图） | 标准 mAP 计算 |
| UI 区误检 | ≤ 0.2 框/帧 | 统计掩膜内检出 |
| 端到端延迟 | 采集→快照可见 p95 ≤ 90ms | 时间戳打点 |
| `mobs_age_ms` | p95 ≤ 120ms @15Hz | 同上 |
| Buff 判定 | 消失判定延迟 ≤ 450ms；闪烁误判 ≤ 1/100 次 | 专项用例（含临近到期） |
| 帧率/占用 | 慢线稳定 15Hz；CPU ≤ 35%（4C8T）；游戏帧率损失 ≤ 5% | 性能剖析 |
| 加速后端 | OpenVINO/DML 相对 CPU 加速 ≥ 1.5×，精度损失 ≤ 2% mAP | A/B 对比 |
| 回放一致性 | 同一录制离线回放与实时结果字段一致率 ≥ 99.9% | `replay_v2` 对比 |

---

## 12. 风险与开放问题

| # | 风险 | 影响 | 缓解 |
| --- | --- | --- | --- |
| 1 | 分辨率/DPI/窗口模式变化 | 全部 ROI 失效 | `profile_id` 多套标定 + 启动时校验 `client_rect`，不匹配直接 `NOT_CALIBRATED` 并提示用户重标定 |
| 2 | UI 皮肤/透明度/自定义血条颜色 | HSV 阈值失效 | 全部阈值可配；M1 提供"一键采样"标定（框选血条自动算 HSV 区间） |
| 3 | 小地图被玩家关闭 / 地图本身无小地图 | 定位退化 | 地形配准兜底；两者皆无则 `cam=None`，决策层降级为"保守模式" |
| 4 | 全屏独占导致采集黑屏 | 完全不可用 | 文档明确要求窗口化；哨兵报 `BLACK_SCREEN` |
| 5 | 技能特效/伤害数字遮挡怪物与血条 | 误检/同帧不一致 | UI 掩膜 + 判空 + 多帧去抖，宁可报 `None` |
| 6 | 集显笔记本性能波动（降频/插电状态） | 帧率不稳 | 自动降级 + 诊断记录 `power_source` |
| 7 | 外挂/反作弊风险（测谎弹窗） | 账号安全 | 哨兵必须能可靠发现测谎弹窗并交由 `core` 处置（本模块只报告） |
| 8 | 模型泛化（新地图/新怪物） | 漏检 | 类别化"未知怪"策略：高置信未知目标仍上报 `cls_name="unknown"`，供 `core` 保守处理 |
| 9 | GIL 与线程抢占 | 延迟毛刺 | 关键的 cv2/ORT 线程数显式配置；慢线丢帧不排队 |
| 10 | 复用帧被当成新画面 | 静止误判/缓存脏 | 用 `content_seq` + `stale` 判定；`generation` 变化立即清缓存（§2.2 规则 3/4） |

开放问题（需评审给出结论）：

1. `core.step()` 的 tick 频率最终是 60Hz 还是跟随游戏帧？若锁定 60Hz 而游戏 30fps，快线需做帧去重（本设计已含）。
2. 是否需要"玩家自身血条数字 OCR"（当前只做比例）？若需要，建议单独作为 M4 能力，不塞进快线。
3. `capture` 是否确认 `captured_at`（`ts_qpc`）为单调源，并承诺提供 `client_rect` / `generation`（§8.1 诉求）。
4. `assets/terrain` 的解包数据由谁负责产出与版权合规确认。
5. 诊断数据是否允许落盘（隐私：可能含角色名/聊天）→ 建议默认只存结构化数值，不存画面。

---

## 13. 附录

### 13.1 模块文件规划（M1 起逐步落地，本阶段仅为规划）

```
src/perception/
  __init__.py
  hub.py            # PerceptionHub：生命周期、快线编排、快照组装
  frame.py          # Frame.buf → numpy 视图 / ROI 切片 / 预分配 scratch（含 stride 处理）
  clock.py          # 可注入时钟（实时 QPC / 回放录制的 ts_qpc）
  diagnostics.py    # 计时直方图、降级状态机、Reason 统计、FailCode 上报
  fast/
    hpmp.py         # 血蓝条
    minimap.py      # 白框 / 黄点 / 滚动掩膜 / 配准
    nametag.py      # 名字标签
    terrain.py      # 静态地形配准
    sentinel.py     # 异常哨兵
  slow/
    worker.py       # 慢线线程与节流（写 core/slots.LatestSlot[MobView]）
    detector.py     # YOLO 封装 + 跟踪
    backend.py      # InferBackend（ort-cpu / openvino / dml）
    ui_mask.py      # UI 掩膜生成与剔除
    buffs.py        # Buff 图标 + 防抖状态机
  calib/
    loader.py       # 配置加载与严格校验
    schema.json     # JSON Schema
tests/
  perception/       # 单元测试 + 固定样本回归（golden snapshots）
```

> 说明：容量 1 槽**不再自建**，直接使用 [slots.py](../core/slots.py) 的 `LatestSlot`。

### 13.2 快线单帧伪代码（说明执行顺序与拷贝边界）

```python
# 由 core.step() 调用；now 为外部传入的同源单调时钟（float 秒）
def tick(self, now: float) -> PerceptionSnapshot:
    frame = self.capture_slot.get()                  # 容量 1 单槽，无等待
    if frame is None:
        return self._snapshot_none(now, Reason.NO_FRAME)
    if frame.generation != self._gen:                # 后端重建/DPI 变化 → 清缓存
        self._invalidate_all()
        self._gen = frame.generation
    if frame.stale and frame.frame_seq == self._last_seq:   # 复用帧：复用结论，age 如实增长
        return self._snapshot_from_cache(now, frame)
    self._last_seq = frame.frame_seq

    view = to_ndarray(frame.buf, frame.width, frame.height, frame.stride)  # 0 拷贝视图
    hp = self._hpmp.read(view, self.calib.roi.hp_bar)        # 仅拷贝该 ROI（丢 A 通道）
    mp = self._hpmp.read(view, self.calib.roi.mp_bar)
    mm = self._minimap.read(view, self.calib.roi.minimap)    # 内部含差分与相位相关
    tag = self._nametag.read(view, self.calib.roi.name_tag)
    cam = self._resolve_camera(mm, tag, now)                 # 小地图优先，地形兜底（30Hz）
    anomalies = self._sentinel.poll(frame, now)              # 2Hz 节流（按 frame_seq 确定性）
    mob_view = self._slow_slot.get()                         # O(1)，可能为 None
    return self._assemble(now, frame, hp, mp, mm, tag, cam, anomalies, mob_view)
```

### 13.3 变化记录

| 版本 | 日期 | 变更 |
| --- | --- | --- |
| v0.1 | 2026-12-31 | M0 初版：快慢线拆解台、失效语义与新鲜度、算力预算与加速选型、标定格式、契约补充建议、参考清单、里程碑指标 |
| v0.2 | 2026-12-31 | 按仓库实际代码对齐：时间戳改为单调 float 秒（`Frame.ts_qpc` 同源）、帧格式 BGRA8 + stride、复用 `core/slots.LatestSlot`、区分 `stale` 复用帧与卡死、第 8 章重写为基于 `contracts.py` v1 的差异核对（T1~T8 表决项）、并用 `core.failcodes.FailCode` 作为对外报障词汇表 |
| v0.3 | 2026-12-31 | M1 骨架落地：新增 §14「实现落地与设计偏差记录」（代码目录、实测预算、6 处偏差、素材缺口） |
| v0.4 | 2026-12-31 | M1.5 小收口：`MobView` 增加 `detections`（屏幕 `bbox`/`anchor_px`）与显式 `source_seq`（§14.5）；修正 `frame.py` 中已过期的 capture 落地描述（补充拍平适配缺口） |
| v0.5 | 2026-12-31 | 真机素材标定：新增 §15（WingsMS 私服 1280×720 的 ROI/HSV 实测、死亡弹窗模板与哨兵对照、YOLO 权重 CPU/ONNX 实测与选型、未覆盖清单）；标定 JSON 全量替换为实测值并在 §14.2/§14.3/§14.4 回填 |
| v0.6 | 2026-12-31 | M2 慢线落地：新增 §16（ONNX+ORT-CPU 真实推理装配与坐标口径、标定不符的拒绝/告警口径、Buff 图标配置口）；标定新增 `model` 推理字段、`thresholds.det_min_box_px`、顶层 `buffs`；新增 `tests/test_perception_detector.py` |

---

## 14. 实现落地与设计偏差记录（M1）

### 14.1 落地文件（全部在 `perception/` 内，未改 `core/` / `capture/` / `world_model/`）

```
perception/
  __init__.py        导出 PerceptionHub / load_calib / 快照结构
  frame.py           FrameLike 协议 + to_bgra_view（stride 处理）+ ROI 裁剪 + BgrScratch
  snapshot.py        PerceptionSnapshot / Ratio / MinimapState / CameraState / MobView / MobDetection / Reason …
  synth.py           ★纯内存合成帧（CI 无真机驱动入口，非实机结果）
  hub.py             tick(now) 编排、预算丢弃、复用帧、代数失效、降级与健康度
  diagnostics.py     分阶段耗时直方图 + 降级状态机
  calib/loader.py    标定严格校验（未知/缺失字段报错、跨字段自洽、hash 校验、资产路径解析）
  calib/calib_win10_1280x720_100pct_default.json
  calib/templates/death_modal_winms_1280x720.png   ★真截图截取的死亡弹窗模板（§15.5）
  fast/{hpmp,minimap,nametag,terrain,sentinel,phase}.py
  slow/{backend,detector,buffs,ui_mask,worker}.py
tests/test_perception_{calib,frame,fast,terrain,slow,detector,hub,budget,realcalib}.py
```

`capture` 已落地为 `capture.frame.CapturedFrame`（`packet` 元信息 + `content_seq/stale/generation`
+ `surface` 像素句柄），但 perception **仍不 import capture**：它用扁平结构化 Protocol
（`frame.FrameLike`）消费帧，理由见 `perception/frame.py` 顶部。把 `CapturedFrame` 拍平成
`FrameLike` 的适配器属于 capture/runtime 侧（**当前尚未提供**，联调前必须补上），
字段对应表同样写在 `frame.py` 顶部注释里。

### 14.2 实测预算（1280×720，**真机截图像素**，本机 CI 环境；**不是目标集显笔记本**）

数据来源：`data/samples/live/正常.png` 与 `data/samples/dead/死亡.png` 的客户区像素
（各 120 次采样，`perf_counter_ns`）。合成帧时代的旧数字已被下表取代。

| 阶段 | 实测 p50 / p95 | 配置预算（`thresholds`） |
| --- | --- | --- |
| 血条 | 0.08~0.10 / 0.14 ms | `budget_hpms_ms=0.3`（各） |
| 蓝条 | 0.08 / 0.10 ms | 同上 |
| 小地图（manual ROI + 黄点 + 相位相关） | 0.96~0.99 / 1.28 ms | `budget_minimap_ms=1.0` |
| 名字标签 | 0.62~0.66 / 0.97~1.13 ms | `budget_nametag_ms=1.3` |
| 异常哨兵（含死亡弹窗模板匹配） | 0.77 / 0.95 ms | `budget_sentinel_ms=0.5`（按 `sentinel_period_frames=30` 节流） |
| 整帧 `hub.tick()`（含真实节流） | **2.27 / 2.86 ms**（90 帧，live/dead 交替） | 目标 p95 ≤ 4.0 ms |

`tests/test_perception_budget.py` 与 `tests/test_perception_realcalib.py` 做**配置级门禁**；
绝对性能仍须在目标机型实测回填（§15.7 第 7 条）。

### 14.3 与 v0.2 设计的偏差（每条都写了原因，评审可直接否）

| # | 偏差 | 原因 | 影响 |
| --- | --- | --- | --- |
| 1 | 血条"0 值歧义"分支顺序：`有效列 == 0` 直接走 `AMBIGUOUS_EMPTY` 确认流程（而非先报 `TOO_FEW_PIXELS`） | `min_occupancy=0.03` 时有效列下限≈7 列，占 1% 宽度都不到，原顺序会让 `AMBIGUOUS_EMPTY` 永远不可达 | "满条空血"与"血条被隐藏"都能表达；`TOO_FEW_PIXELS` 专门留给"部分遮挡" |
| 2 | 小地图滚动改为**相邻两帧**相位相关，不用 EMA 背景 `B` | alpha=0.05 的 EMA 参考图严重滞后，把"累积位移"当"本帧位移"，滚越快误差越大（实测 3 帧内误差翻 3 倍） | 静态图标/动态标记的区分（原 §3.3 的 dynamic_mask）**未实现**，等真实素材 |
| 3 | 地形配准**必须**有 `cam_hint` 先验，无先验直接判 `LOW_CONF`，不做全局搜索 | 1600×1000 底图 × 1280×720 画面做全局模板匹配远超 1.2ms 预算（集显上 > 100ms） | 首帧定位只能来自小地图；`valid_rects` 已解析但暂未参与剔除 |
| 4 | 哨兵整帧统计用**等步长抽样**（`view[::20, ::20]`）替代 `cv2.resize(INTER_AREA)` | 带 stride 的三通道视图走 OpenCV resize 慢路径实测 5.2ms，抽样只要 0.05ms，且黑屏/灰屏都是大面积统计量 | 单帧少数像素异常不影响结论；已写进代码注释与本节 |
| 5 | 死亡判据改为**两条并联通路**：灰屏+名字消失 **或** 死亡弹窗模板匹配（模板来自真截图，`roi.anomaly.death_template`） | 真机素材证明灰屏通路在私服上**必然漏报**：死亡帧低饱和像素占比只有 0.204（门槛 0.85），名字标签仍在（y=515 处照常读到） | 弹窗类仍一律报 `MODAL_SUSPECTED` → 暂译 `FailCode.UNKNOWN`，模板到位后拆成 `LIE_DETECT` / `SERIAL_DISCONNECT` |
| 6 | 慢线 `MobEntity.x/y` 恒为 `None`，`perception` 不填世界坐标（屏幕事实改由 `MobView.detections` 承载，见 §14.5） | 世界坐标唯一写入方是 world_model（需要相机模型 + 平台归属），感知自己换算会让误差来源无法定位；`MobEntity` 契约 v1 也没有 `bbox` 字段 | 慢线交付"有没有/是什么/多可信"+"屏幕 bbox/anchor"；`world_model` 拿到 `x/y=None` 必须显式处理 |
| 7 | 小地图 L1 支持 `border.mode="manual"`（ROI 即内区，不搜白框） | 私服面板位置固定，整面板搜白框会把 28px 静态标题栏并进内区 → 滚动量被系统性低估（§15.2） | 面板被拖动/缩放后必须重新标定；`inner_rect` 恒等于 ROI |

### 14.5 `MobView` 屏幕事实字段（M1.5 补齐）

`core/contracts.py` 的 `MobEntity` **不改**（契约 v1 冻结），屏幕事实放在 perception 内部结构上：

```python
@dataclass(frozen=True, slots=True)
class MobDetection:                    # 单只怪的屏幕事实（客户区像素）
    mob_id: int
    cls: str
    conf: float                        # 0~1，构造期强校验
    bbox: tuple[float, float, float, float]      # (x1, y1, x2, y2)，必须 x1<x2 且 y1<y2
    anchor_px: tuple[float, float]               # 脚点 (cx, y2)，不让下游各推一套
    track_id: int = -1                 # 慢线内短期跟踪 id；-1 = 无
    platform_id: int = -1              # 未定，由 world_model 填（与 MobEntity 一致）

@dataclass(frozen=True, slots=True)
class MobView:
    mobs: tuple = ()                   # core.MobEntity（x/y 恒 None，platform_id=-1）
    detections: tuple[MobDetection, ...] = ()   # 与 mobs 按 mob_id 一一对应
    source_seq: int = 0                # 源帧 content_seq：world_model 用它判断 cam 与检测是否同帧
    source_captured_at: float = 0.0    # 源帧采集时刻（年龄基准）
    produced_at: float = 0.0
    backend: str = "none"
    input_size: tuple[int, int] = (0, 0)
    infer_ms: float = 0.0
```

语义不变（红线）：
- `mobs=()` / `detections=()` = **看了，没有怪**；"没看到"仍由 `PerceptionSnapshot.mobs is None` 表达；
- 世界坐标仍不在 perception 出现：`MobDetection` 只有屏幕像素；
- 换算约定：世界坐标 = 快照 `cam` + `anchor_px`（`world_model` 负责，且必须用 `source_seq`
  校验"cam 与这批检测是不是同一帧/时间差 ≤ 100ms"，否则留 `None`）；
- 工厂 `slow.detector.build_mob_detection()` 固定 `anchor_px=(cx, y2)`，避免各处自算脚点。


### 14.4 素材缺口（**更新于 v0.5：真机素材已到位一部分**）

已收到（本轮据此完成标定，详见 §15）：`data/samples/live/正常.png`（村庄 NPC 场景、血蓝满）、
`data/samples/dead/死亡.png`（未裁剪死亡整图、HP 0/2965、死亡弹窗在场）、`models/best.pt`（单类 `mob`）。
**每类只有 1 帧**，因此只能做"单帧标定 + 存在性验证"，给不出误报率/漏报率统计。

仍缺（按影响排序）：

1. **多状态血蓝条样本**（半血/残血/空蓝各若干帧）+ **小地图开/关**：本轮只有满与空两端，比例映射只验证了 1.000 / 0.0762 / 0 三个点。
2. **掉线 / 测谎弹窗各 1 张**：`lie_modal` / `disconnect_modal` 仍是设计占位值，`MODAL_SUSPECTED` 只能译 `UNKNOWN`。
   （掉线在本私服表现为进程直接消失、由 capture 侧检测，本轮**未**为它编造模板。）
3. **Buff 栏截图**（满/部分/空/临近到期闪烁）：两张图里都没有 buff 图标，`buff_bar` ROI 仍是设计占位值，图像匹配未接。
4. **YOLO 标注集**（≥2000 帧、≥3 地图、含 UI 遮挡与技能特效，且 train/val 按录屏切分）：没有标注就无法复测 mAP，也无法做 int8 PTQ 校准。
5. 小地图标记类型映射（自身/怪物/传送门）：私服标记有黄(H≈30) 与绿(H≈60) 两族，当前只取黄色，`kind` 恒 `"unknown"`。
6. 小地图 `px_per_unit`（小地图像素 → 世界单位）与"自身点"锚定：`cam` 目前只是**小地图内容像素**位移。
7. 目标地图解包地形产物（`plate_<res>.png` + `meta.json`）：`TerrainReader` 已能消费，缺数据。
8. 目标机型（集显笔记本）实测：快线 p95、慢线 15Hz 占用、游戏帧率损失、iGPU EP（OpenVINO/DML）加速比。

---

## 15. 真实素材标定与模型实测（v0.5）

### 15.1 标定对象与坐标换算

- 素材为**整窗截图** 1282×747：客户区 1280×720，原点在整窗 `(1, 26)`（上 26px 标题栏、左右各 1px 边框）。
  下文所有坐标均为**客户区像素**；标定 JSON 里的 ROI 也全部换算过。
- 窗口标题实测为 `WingsMS-V1.34 (1.34.00) [33ms]`，原标定 `window_title_regex="^MapleStory"` 抓不到窗口，
  已改为 `^(MapleStory|WingsMS)`（**capture 侧请复核**：该字段是 perception 对被采窗口的期望，不是 capture 的配置源）。

### 15.2 ROI 标定结果（全部来自真图像素测量）

| 项 | 旧值（设计示例） | **实际标定值** | 测量依据 |
| --- | --- | --- | --- |
| `hp_bar` | (24, 168, 214×16) | **(220, 702, 105×14)**, inset 0, ltr | 红色填充连通域 1 帧满血 = 105×14，列投影全列 ≥0.86 |
| `mp_bar` | (24, 188, 214×16) | **(328, 702, 105×14)**, inset 0, ltr | 蓝色连通域同尺寸；死亡帧 25/292 得 8 列填充 |
| `minimap` | (12, 12, 168×128) auto | **(14, 37, 179×112)**, `border.mode="manual"`, tol 4 | 面板白框 x 9~197 / y 9~161，内容区 x 14~192 / y 37~148 |
| `name_tag` | (520, 300, 240×180) | **(520, 380, 240×220)** | 两帧实测标签块 (648,459)-(686,471)、(611,515)-(646,527) |
| `anomaly.death_modal` | (400, 220, 480×280) | **(500, 100, 280×140)** | 弹窗白边 x 500~779 / y 100~239（水平居中于 640） |
| `ui_mask` | 全宽 top/bottom 假设值 | 小地图 (9,9,189×153)、任务面板 (1000,54,280×42)、buff 占位 (900,8,372×40)、底部 HUD (0,685,1280×35) | 面板边框投影 + HUD 暗灰行占比从 y=685 起 >0.5 |
| `buff_bar` | (900, 8, 372×40) | **未标定，保持占位** | 两张图都没有 buff 图标，不猜 |

### 15.3 HSV 标定（真机像素统计）

| 项 | 结论 | 依据 |
| --- | --- | --- |
| HP 红 | **沿用默认双区间** `(0,8)/(172,180)`、S≥120、V≥90 | 满血填充 H=0、S 的 5% 分位 136、V 的 5% 分位 102 |
| MP 蓝 | **沿用默认** `(100,130)`、S≥110、V≥90 | 填充 H∈[100,107]、S 的 5% 分位 136、V 最小 95 |
| 小地图黄点 | **S 下限 140 → 100** | 真实黄点 `(136,255,255)` 的 S=119，用旧阈值会被漏掉；放宽后同帧标记块 9 → 12 |
| 名字标签 | 沿用 `S≤60 && V≥200`，行高 8~20 | 实测文字行高 12、宽高比 2.9~3.2 |

### 15.4 真实帧读数（2 帧，判定通路端到端跑通）

| 帧 | HP | MP | 名字标签 | 小地图 | 哨兵 |
| --- | --- | --- | --- | --- | --- |
| `live/正常.png` | 1.000 | 1.000 | 命中 (648,459)-(686,471) | 内区 (14,37,193,149)、黄点 12 | **bits=0**（无死亡误报、无弹窗误报） |
| `dead/死亡.png` | `AMBIGUOUS_EMPTY`（0 血，未给死亡证据时**不猜 0.0**） | 0.0762（真值 25/292=0.0856，误差 −0.94pp ≈ 1px 量化） | 命中 (611,515)-(646,527) | 内区同上、黄点 7 | **DEATH_SUSPECT**，conf 0.99995 → `FailCode.HP_EMPTY_ALERT` |

小地图滚动（在真实像素上把内容区人工横移）：dx=+6 → cam −5.7；dx=−6 → cam +5.9；dx=+12 → cam −12.4，
PSR 充足（`conf=1.0`），方向与"内容右移 ⇒ 相机左移"一致，误差 ≤3.5%。
**但 `px_per_unit` 未标定**，这些数只是小地图内容像素，不是世界坐标。

### 15.5 死亡判据：为什么必须换模板

| 判据 | live | dead | 结论 |
| --- | --- | --- | --- |
| 灰屏：低饱和像素占比 > 0.85 | 0.110 | **0.204** | 两条都远低于门槛，**私服死亡画面根本不灰** |
| 名字标签消失 | 存在 | **仍存在**（y=515 读到） | 死亡时标签照常显示 |
| 组合判据（灰屏 ∧ 无标签） | 不成立 | **不成立** | → 原设计判据在私服 100% 漏报（真阳性 0/1） |
| 死亡弹窗模板 NCC（280×140，1/4 降采样，±8px 搜索） | **0.066** | **1.000** | 门限 0.75：真阳性 1/1，假阳性 0/1 |

模板文件：`perception/calib/templates/death_modal_winms_1280x720.png`（从 dead 帧 1:1 截取，29KB）。
实现：`Sentinel._template_score()`（模板缺失/损坏/画面平坦时返回 0，绝不假装匹配）。
**已知风险**：该私服各弹窗共用同一套外框，若掉线/测谎弹窗出现在同一位置，模板通路可能把它们也判成死亡
（方向安全：`core` 会停下来报警，而不是带着尸体继续跑），但要拆开语义仍需各自的模板（§14.4 第 2 条）。

### 15.6 YOLO 权重实测（`models/best.pt`）

**权重事实**（从 checkpoint 直接读出，不是猜）：ultralytics 8.4.244 checkpoint，`yolo11n.yaml`，
`task=detect`，`nc=1`，`names={0:'mob'}`，训练 `imgsz=768 / epochs=60 / batch=16 / device=cpu / AdamW / patience=15`。

> ⚠️ 标定里的 `model.classes` 原为 `["snail","mushroom","slime"]`（设计假设），**实际只有 1 个类 `mob`**，已改。
> 权重自带的**训练期验证指标**（不是本团队复测）：P 0.836 / R 0.833 / mAP50 0.874 / mAP50-95 0.612。
> 本仓库没有标注集，**无法独立复测**这些数字。

**耗时**（本机：Intel 6 逻辑核 Kaby/Coffee Lake，torch 2.16.0+cpu，onnxruntime 1.32.0；**不是集显笔记本**）：

| 路径 | 输入 | p50 | p95 | 说明 |
| --- | --- | --- | --- | --- |
| torch `.pt`（含 letterbox + NMS） | 640×384 | 32.2ms | 34.9ms | 6 线程 |
| torch `.pt` | 640×640 | 32.2ms | 35.0ms | 加 padding 不明显更贵 |
| torch `.pt` | 768×768（训练分辨率） | 40.3ms | 46.8ms | 比 640 档慢 ~25% |
| torch `.pt` | 640×384，**1 线程** | 71.2ms | 73.7ms | 少 5 线程慢 2.2×，**线程数必须显式设置** |
| ONNX + ORT-CPU | 640×384 | 19.2ms（run） | 36.8ms（run，抖动大） | 前处理 0.6ms + 后处理 0.05ms → 端到端 ≈20ms |
| OpenVINO / DirectML EP | — | **未实测** | — | 本机无 Intel 核显；不编造 |

其它实测事实：
- ONNX 导出**成功**（opset 12 + simplify，4.4s，10.5MB，固定输入 `[1,3,384,640]`）；
- **归一化不在图里**：给 ONNX 喂 0~255 原值会吐出 1100+ 个置信度 1.0 的框，喂 `/255` 后与 `.pt` 的 10 个框置信度逐位一致
  → 标定 `model.normalize_in_graph=false`，调用方必须自己 `/255`；
- 真图检出（`conf≥0.35`）：死亡帧 10 框（0.41~0.92），坐标核对后落在蓝帽小怪与石像怪上，其中 2~3 框落在狐狸 NPC/宠物上；
  村庄帧 0 框（该场景只有 NPC）。**单类 `mob` 对 NPC 有混淆**，且无标注集无法量化精度。

**集显笔记本选型建议**

1. 主路径：**ONNX（opset 12、固定输入 640×384、fp32）+ ORT-CPU**，`intra_op_num_threads=3`、`inter_op=1`，
   输入张量预分配复用；15Hz 下占用槽位 ≈ 20ms/66.7ms ≈ 30%。
2. Intel 核显机器上加 **OpenVINO EP**（`device_type=GPU`，fp16），预期再快 2~3×，但**本轮未实测**，上线前必须在目标机回填数字。
3. 弱机降级顺序：输入 640×384 → 512×288 → 慢线降到 10Hz；**不要**为了省 CPU 把输入降到 320×192，怪物目标太小会直接掉召回。
4. 训练分辨率是 768，推理用 640 会有小目标掉点风险；若精度不够，优先在 640 档重训/微调，而不是硬上 768（CPU 上 15Hz 会破）。
5. int8 PTQ **未做**：没有本项目校准集，宁可不量化也不要用公开数据集校准（§6.3 第 3 条）。

### 15.7 本轮未覆盖（诚实清单）

1. 只有 1 帧 live + 1 帧 dead → 所有结论是"单帧存在性验证"，**没有误报率/漏报率**统计（样本不足以谈率）。
2. Buff 图标：无素材，ROI 与图标匹配均未标定/未接入。
3. 掉线/测谎弹窗：无私服素材，ROI 仍为设计占位；掉线由 capture 侧按"进程消失"处理，感知侧不参与。
4. 小地图 `px_per_unit`、自身点/怪物点/传送门的颜色映射：未标定，`cam` 只是小地图内容像素位移。
5. 地形配准：无底图产物，仍是"无底图快速判空"。
6. 名字标签 `conf=None`：无字符模板，不编造相似度。
7. 目标机型（集显笔记本）+ iGPU EP：未实测。
8. 死亡弹窗模板只覆盖这一套私服 UI（WingsMS V1.34）；换版本/换皮肤必须重取模板并重跑 §15.5 的对照。

---

## 16. M2 落地：真实推理装配、标定告警、Buff 配置口（v0.6）

本轮只动 `perception/`（含 `perception/calib/`）与 `docs/`、`tests/test_perception_*`，
**未改** `core/` / `capture/` / `world_model/` / `roadbook/` / `skills/` / `decision/`。
另外只做了一处必要的登记类改动：`tests/test_layer_boundaries.py` 的 `ALLOWED_THIRD_PARTY.perception`
增加 `onnxruntime`（该表是"新增依赖必须显式登记"的门禁，不登记就无法引入推理运行时）。

### 16.1 推理链路（`slow/backend.py` + `slow/detector.py`）

```
BGRA 帧视图
  → 裁 roi.detect_rect（零拷贝切片，不拷贝整帧）
  → letterbox 到 model.input_size（等比缩放 + pad_value 居中填充，画布预分配复用）
  → NCHW float32（channel_order 由标定给定；normalize_in_graph=false 时自己 /255）
  → backend.infer（ORT-CPU，intra_op_threads 来自标定，inter_op=1）
  → 解码 (1,4+nc,N) / (1,N,4+nc) / 含 objectness 的 (1,5+nc,N)
  → 置信度过滤 → numpy 贪心 NMS（同一坐标系内做，省一次无谓换算）
  → 反 letterbox 回客户区像素 → 裁剪到 detect_rect → 最小边长过滤
  → UI 掩膜剔除（keep_box：中心落在 UI 内或覆盖率超 ui_mask_cover 一律丢）
  → MobDetection（bbox + anchor_px=(cx,y2)）+ MobEntity（x/y=None, platform_id=-1）
```

**未产出语义（红线）**：权重文件不存在 ⇒ `Reason.MISSING_MODEL`；运行时缺失/建会话失败/
输出形状不认识/`infer` 抛错 ⇒ `Reason.BACKEND_ERROR`。以上全部返回 ``(None, Reason)``，
**绝不返回空检测框**；只有"推理成功且过滤后确实没有框"才是 `MobView(detections=())`。

**坐标口径**：模型坐标 `m` → 客户区 `c = (m - pad) / scale + roi.detect_rect.xy`。
默认标定（input 640×384、detect_rect 1280×720）下 `scale=0.5`、`pad=(0,12)`，
`tests/test_perception_detector.py` 把这三个常数钉成断言，实现漂移会立刻炸。

**标定新增字段**（都在 `model` 段，改完必须重算 hash）：

| 字段 | 取值 | 说明 |
| --- | --- | --- |
| `intra_op_threads` | 1~64，默认标定 3 | ORT 算子内线程数；实测 6→1 线程慢 2.2×，但吃满核会抢游戏线程 |
| `pad_value` | 0~255，114 | letterbox 填充色，必须与训练时一致 |
| `channel_order` | `rgb` / `bgr` | 默认标定取 `rgb`（Ultralytics 训练口径）；**拿到 ONNX 后需复核** |
| `output_layout` | `auto` / `nc_major` / `n_major` | `auto` 先按"通道维是否等于 4+nc/5+nc"判，再按长短边兜底 |
| `thresholds.det_min_box_px` | ≥1，默认 12 | 反变换后最小边长，比它小的框视为噪点 |

`OnnxCpuBackend` 支持注入 `session_factory`，因此**没有 onnxruntime 的 CI 也能验证整条链路**
（解码、坐标换算、NMS、UI 剔除），本轮的 17 条检测器用例全部走这条路。

### 16.2 标定不符：拒绝 + 告警（不再静默降级）

旧行为（M1）是"尺寸不符 → 全字段 `NOT_CALIBRATED`"，等同于静默降级。M2 改成两级：

| 场景 | 入口 | 行为 |
| --- | --- | --- |
| 启动期 | `PerceptionHub.ensure_calibrated(frame)` | 尺寸或 DPI 与标定不符 ⇒ 抛 `PerceptionCalibError`（带 `.alert`），**拒绝启动** |
| 运行中 | `tick(now)` | 首帧命中即清空全部缓存、作废慢线、**本轮不跑任何 reader**，全字段判空 + `Reason.CALIB_MISMATCH`，并在快照 `calib_alert` 上带出告警 |
| 恢复 | `tick(now)` | 尺寸/DPI 回到标定值后自动恢复（无需人工 `reset()`），缓存重新积累 |

告警结构 `CalibAlert(code, detail, expected_size, actual_size, expected_dpi, actual_dpi, at)`：

- `code="resolution_changed"`：与 `capture.safety.Trigger.RESOLUTION_CHANGED` **逐字一致**，
  两侧同一次事件能在 UI 上归并；尺寸优先于 DPI（尺寸错时 DPI 已无意义）。
- `code="dpi_mismatch"`：`abs(actual - expected) > 0.01` 才算换了缩放（系统上报有 ±1% 抖动）。
- `capture` 侧没有独立 DPI 触发器，因此本侧只保证 `code` 词汇表不与 `Trigger` 冲突；
  **建议 capture 后续也加 `dpi_mismatch`**，但那是 capture 的改动，本轮不碰。

### 16.3 Buff 图标：只留配置口，不造模板

标定新增顶层 `buffs`：

```json
"buffs": { "templates": {}, "empty_template": "" }
```

- `templates`：`icon_id → 相对仓库根路径`，允许为空（默认标定就是空）；
- `empty_template`：空槽参考图路径，空串表示未提供；
- `BuffIconCatalog(cfg, root)` 只做登记与存在性检查：`icon_ids` / `missing` /
  `empty_template_ready` / `ready`，**不做任何匹配**；
- `SlowLane.latest_buffs()` 的两级原因：空模板缺失 ⇒ `NOT_CALIBRATED`（连"这格是空的"
  都判定不了），素材到位但匹配未实现 ⇒ `DISABLED`。**任何情况下都返回 `None`，不返回空元组**。

没有为"想象中存在的 buff 图标"编造任何模板文件或阈值；`buff_icon_match_min` 等阈值保持
标定里的设计值，等真实素材到位再按 §4.3 接匹配。

### 16.4 与 v0.5 的偏差 / 未覆盖（诚实清单）

| # | 偏差或缺口 | 原因 | 影响 |
| --- | --- | --- | --- |
| 1 | 仓库里 **没有 ONNX 产物**（`models/` 只有 `best.pt`，且 `models/` 不入库），CI **没有** onnxruntime | 导出/量化需要完整 ultralytics 环境，本轮不在感知侧做 | 默认标定下慢线恒报 `BACKEND_ERROR`：这是**正确行为**，不是故障；上线前必须补 `models/*.onnx` 并装 ORT |
| 2 | `channel_order="rgb"` 属**推断值**（Ultralytics 训练口径） | 没有 ONNX 就无法实测验证 | 首次接真模型时必须用固定种子帧比对 `.pt` 与 ONNX 的框，若不一致先怀疑通道序 |
| 3 | 只落地 CPUExecutionProvider；`backend_preference` 里的 openvino/dml 暂未生效 | 集显机未实测（§15.6 第 2 条） | health 里只会出现 `onnx_cpu`；选型结论仍待目标机回填 |
| 4 | 没有跟踪器：`MobDetection.track_id` 恒 `-1` | 跟踪需要跨帧关联与稳定 id 分配，属独立议题 | world_model 需容忍 `track_id=-1`，不要在短期做 track-based 去重 |
| 5 | 类别名直接取 `model.classes`，单类模型下恒为 `"mob"` | 与 §15.6 的 `nc=1 / names={0:'mob'}` 一致 | NPC 混淆问题依旧存在（权重问题，不是后处理问题） |
| 6 | `mob_id` 在**单帧内**从 1 重新编号 | 无跟踪即无跨帧稳定 id，编造会误导下游 | 只保证"同帧内唯一"，跨帧一致性由 world_model 自行建立 |
| 7 | 集显笔记本上的 15Hz 占用、UI 剔除对召回的影响**未实测** | 无目标机型、无标注集 | 见 §15.7 第 7 条，同一缺口 |

### 16.5 本轮测试增补

| 文件 | 覆盖 |
| --- | --- |
| `tests/test_perception_detector.py`（新增 17 例） | letterbox→解码→NMS→反变换 bbox（含 pad 补偿）、归一化/RGB/NCHW 口径、`nc_major`/`n_major`/objectness 三种输出、低置信度/过小框/UI 掩膜剔除、空结果=`detections=()`、推理失败/形状不认识/权重缺失=`(None, Reason)`、`session_factory` 装配与 infer 失败自降级、`detect_rect` 越界不推理 |
| `tests/test_perception_calib.py` | `model` 四个新字段与 `det_min_box_px` 的取值校验、`buffs` 段必填与类型校验、拼写错误必须炸 |
| `tests/test_perception_hub.py` | 尺寸不符 → `CALIB_MISMATCH`+`resolution_changed` 告警、DPI 不符 → `dpi_mismatch`、`ensure_calibrated` 启动拒绝、尺寸恢复后自动恢复 |
| `tests/test_perception_slow.py` | 权重缺失 → `MISSING_MODEL`（槽位恒空）、运行时缺失 → `BACKEND_ERROR`、无 buff 素材 → `NOT_CALIBRATED` |

`python -m pytest tests -q` → **507 passed**（M1.5 基线 441 + 本轮 66 项增补/改写）。



