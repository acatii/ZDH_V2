"""时间与帧数常量唯一收口。

规矩（不要破）：
1. 任何模块禁止写裸数字（0.4 / 60 / 2.5 …），一律从这里取；
2. 单位必须写进名字：秒用 ``*_SEC``、毫秒用 ``*_MS``、帧用 ``*_FRAMES``；
3. 凡是以 60Hz 帧为准的时序，同时给出 ``_SEC`` 与 ``_FRAMES`` 两版，
   避免各处各自 ``round()`` 出不同的取整结果（回放对不齐的经典来源）。
"""

from __future__ import annotations

import math

# --------------------------------------------------------------------------------------
# 基础帧率
# --------------------------------------------------------------------------------------

FRAME_HZ = 60
FRAME_DT_SEC = 1.0 / FRAME_HZ


def sec_to_frames(sec: float) -> int:
    """秒 → 帧（四舍五入到最近帧），非正数返回 0。"""
    if sec <= 0:
        return 0
    return int(round(sec * FRAME_HZ))


def frames_to_sec(frames: int) -> float:
    """帧 → 秒（精确换算，不做取整）。"""
    return frames / FRAME_HZ


def ms_to_frames(ms: float) -> int:
    """毫秒 → 帧（四舍五入到最近帧）。

    帧换算约定（全仓唯一口径）：
    - 秒常量 → 帧：``sec_to_frames``；毫秒常量 → 帧：``ms_to_frames``；
    - 反算只允许 ``frames_to_sec`` / ``frames_to_ms``；
    - 任何模块禁止自己写 ``round(x * 60)``，否则会出现 15 帧 / 14 帧这种对不齐的经典问题。
    """
    if ms <= 0:
        return 0
    return int(round(ms * FRAME_HZ / 1000.0))


def frames_to_ms(frames: int) -> float:
    """帧 → 毫秒（精确换算，不做取整）。"""
    return frames * 1000.0 / FRAME_HZ


# --------------------------------------------------------------------------------------
# 按键保持守卫（Longest-Hold）与 charge 豁免
# --------------------------------------------------------------------------------------

# 普通「按住」类指令的默认守卫窗口：超过即由安全壳强制抬键。
DEFAULT_MAX_HOLD_GUARD_MS = 1200
DEFAULT_MAX_HOLD_GUARD_FRAMES = ms_to_frames(DEFAULT_MAX_HOLD_GUARD_MS)  # 72

# charge 蓄力允许申请的最大守卫窗口（软上限，v1 与固件硬上限对齐）。
CHARGE_GUARD_CEIL_MS = 3000
CHARGE_GUARD_CEIL_FRAMES = ms_to_frames(CHARGE_GUARD_CEIL_MS)  # 180

# 固件侧单键硬上限：不可下调、不可关闭（见 docs/CAPTURE_AND_HARDWARE.md §3.5）。
# 这里只做“唯一真相源镜像”，实际执行在固件；host 侧任何 guard 都不得超过它。
FW_KEY_HARD_MAX_MS = 3000
FW_KEY_HARD_MAX_FRAMES = ms_to_frames(FW_KEY_HARD_MAX_MS)  # 180



# --------------------------------------------------------------------------------------
# 点按 / 连击节拍
# --------------------------------------------------------------------------------------

# 单次「点按」的保持时长：跳跃键必须点一下就松（长按会变成大跳/取消），普通攻击同理。
KEY_TAP_MS = 40
KEY_TAP_FRAMES = ms_to_frames(KEY_TAP_MS)  # 2

# 连击步之间的间隔：同一技能连续多段脉冲的最小节拍，短于它会被游戏判成一次按键。
COMBO_STEP_GAP_MS = 140
COMBO_STEP_GAP_FRAMES = ms_to_frames(COMBO_STEP_GAP_MS)  # 8


# --------------------------------------------------------------------------------------
# 控制权 / 看门狗
# --------------------------------------------------------------------------------------

# Dashboard Controller 桥唯一持有的心跳租约：超时即视为 UI 已死，核心必须让权。
DASHBOARD_LEASE_GRACE_SEC = 2.5
DASHBOARD_LEASE_GRACE_FRAMES = sec_to_frames(DASHBOARD_LEASE_GRACE_SEC)  # 150

# 硬件安全壳看门狗：超过该时长没收到新指令就强制抬键。
WATCHDOG_TIMEOUT_SEC = 0.4
WATCHDOG_TIMEOUT_FRAMES = sec_to_frames(WATCHDOG_TIMEOUT_SEC)  # 24

# --------------------------------------------------------------------------------------
# 黑匣子
# --------------------------------------------------------------------------------------

# 60Hz 全量轨迹只在内存里滚动保留这么长的窗口，超窗降采样后落盘。
BLACKBOX_TRACE_WINDOW_SEC = 60.0
BLACKBOX_TRACE_WINDOW_FRAMES = sec_to_frames(BLACKBOX_TRACE_WINDOW_SEC)  # 3600

# --------------------------------------------------------------------------------------
# drop_down 三段下跳时序（顺序敏感，禁止调换）
# --------------------------------------------------------------------------------------

# 第一段：按住“下”键，让游戏侧进入下跳待判定状态。
DROP_PRESS_SEC = 0.10
DROP_PRESS_FRAMES = sec_to_frames(DROP_PRESS_SEC)  # 6

# 第二段：在“下”仍按住时点跳，跳跃键保持时长。
DROP_JUMP_MS = 60
DROP_JUMP_FRAMES = sec_to_frames(DROP_JUMP_MS / 1000.0)  # 4

# 第三段：跳起后继续按住“下”，保证穿越当前平台而非原地小跳。
DROP_POST_JUMP_SEC = 0.08
DROP_POST_JUMP_FRAMES = sec_to_frames(DROP_POST_JUMP_SEC)  # 5

# 空中锁定：本段时间内禁止再发任何跳跃类指令，防止连跳把下落轨迹打乱。
DROP_AIR_LOCK_SEC = 0.25
DROP_AIR_LOCK_FRAMES = sec_to_frames(DROP_AIR_LOCK_SEC)  # 15

# 一次完整 drop_down 动作的理论最短占用时长（供 FSM 计算 timeout 下限）。
#
# 秒是权威单位（三段秒值来自实测），帧必须由秒派生——绝不允许人为写死，
# 否则 0.10+0.06+0.08=0.24s 与手写 6+4+5=15 帧(0.25s) 会互相矛盾。
DROP_TOTAL_SEC = DROP_PRESS_SEC + DROP_JUMP_MS / 1000.0 + DROP_POST_JUMP_SEC
DROP_TOTAL_FRAMES = sec_to_frames(DROP_TOTAL_SEC)


# --------------------------------------------------------------------------------------
# 不变式自检：导入即校验，宁可启动即崩，也不带病跑 60Hz 闭环
# --------------------------------------------------------------------------------------

# 分段各自四舍五入后再相加，累计误差最多 1 帧；这是允许的唯一取整差。
SEGMENT_FRAME_ROUNDING_TOLERANCE = 1


def _require(ok: bool, message: str) -> None:
    """常量自检失败即抛错（不用 assert，避免 `python -O` 把安全检查优化掉）。"""
    if not ok:
        raise RuntimeError(f"config/timing.py 不变式被破坏：{message}")


def _assert_timing_invariants() -> None:
    """校验所有 *_SEC 与 *_FRAMES 常量之间的一致性。"""
    segment_sec = DROP_PRESS_SEC + DROP_JUMP_MS / 1000.0 + DROP_POST_JUMP_SEC
    _require(
        math.isclose(DROP_TOTAL_SEC, segment_sec, rel_tol=0.0, abs_tol=1e-9),
        f"DROP_TOTAL_SEC({DROP_TOTAL_SEC}) 必须等于三段秒值之和({segment_sec})",
    )
    _require(
        DROP_TOTAL_FRAMES == sec_to_frames(DROP_TOTAL_SEC),
        f"DROP_TOTAL_FRAMES({DROP_TOTAL_FRAMES}) 必须由 sec_to_frames(DROP_TOTAL_SEC) 派生",
    )
    # 帧换算只允许有半个帧的取整误差，超出说明有人手写了数字
    half_frame = 0.5 / FRAME_HZ
    _require(
        abs(frames_to_sec(DROP_TOTAL_FRAMES) - DROP_TOTAL_SEC) <= half_frame + 1e-9,
        f"DROP_TOTAL_FRAMES({DROP_TOTAL_FRAMES}) 与 DROP_TOTAL_SEC({DROP_TOTAL_SEC}) 相差超过半帧",
    )
    segment_frames = DROP_PRESS_FRAMES + DROP_JUMP_FRAMES + DROP_POST_JUMP_FRAMES
    _require(
        abs(DROP_TOTAL_FRAMES - segment_frames) <= SEGMENT_FRAME_ROUNDING_TOLERANCE,
        f"总帧({DROP_TOTAL_FRAMES}) 与分段帧之和({segment_frames}) 差超过 {SEGMENT_FRAME_ROUNDING_TOLERANCE} 帧",
    )
    _require(
        DROP_TOTAL_FRAMES <= DROP_AIR_LOCK_FRAMES,
        f"空中锁定({DROP_AIR_LOCK_FRAMES} 帧) 必须覆盖整个下跳动作({DROP_TOTAL_FRAMES} 帧)",
    )
    for name, sec in (
        ("DROP_PRESS", DROP_PRESS_SEC),
        ("DROP_JUMP", DROP_JUMP_MS / 1000.0),
        ("DROP_POST_JUMP", DROP_POST_JUMP_SEC),
        ("DROP_AIR_LOCK", DROP_AIR_LOCK_SEC),
    ):
        frames = globals()[f"{name}_FRAMES"]
        _require(
            frames == sec_to_frames(sec),
            f"{name}_FRAMES({frames}) 必须等于 sec_to_frames({sec})",
        )
    # ---- 按键守卫 ----
    _require(
        0 < DEFAULT_MAX_HOLD_GUARD_MS <= CHARGE_GUARD_CEIL_MS,
        f"默认守卫({DEFAULT_MAX_HOLD_GUARD_MS}) 必须落在 (0, CEIL={CHARGE_GUARD_CEIL_MS}] 内",
    )
    _require(
        CHARGE_GUARD_CEIL_MS <= FW_KEY_HARD_MAX_MS,
        f"charge 软上限({CHARGE_GUARD_CEIL_MS}) 不得超过固件硬上限({FW_KEY_HARD_MAX_MS})",
    )
    for name in ("DEFAULT_MAX_HOLD_GUARD", "CHARGE_GUARD_CEIL", "FW_KEY_HARD_MAX"):
        ms = globals()[f"{name}_MS"]
        frames = globals()[f"{name}_FRAMES"]
        _require(
            frames == ms_to_frames(ms),
            f"{name}_FRAMES({frames}) 必须等于 ms_to_frames({ms})",
        )
    # ---- 点按 / 连击 ----
    for name in ("KEY_TAP", "COMBO_STEP_GAP"):
        ms = globals()[f"{name}_MS"]
        frames = globals()[f"{name}_FRAMES"]
        _require(
            frames == ms_to_frames(ms),
            f"{name}_FRAMES({frames}) 必须等于 ms_to_frames({ms})",
        )
    _require(
        0 < KEY_TAP_MS <= COMBO_STEP_GAP_MS,
        f"点按时长({KEY_TAP_MS}ms) 必须为正且不超过连击间隔({COMBO_STEP_GAP_MS}ms)",
    )


_assert_timing_invariants()
