"""B1 指令安全不变量的构造期正负用例（`ShellCommand`）。

审查意见 B1：新增的安全不变量必须有**正例 + 反例**，否则"校验存在"与"校验生效"无法区分。
本文件只测构造期行为（`ValueError` / 构造成功），不涉及安全壳运行期时序——
时序指标在 M3（M3-1/2/3/10），契约层义务在 M1（§3.1 L2/L3）。

覆盖清单：
1. `release_all=True` 且 `desired_holds` / `pulses` / `charge_keys` / `hold_exempt_keys` 任一非空 → 拒绝；
2. `release_all=True` 且四项全空 → 通过（含元信息可带 priority / trigger_source / raw_pin_level）；
3. `hold_exempt_keys` 非空但 `max_hold_guard_ms=0` → 拒绝；
4. `max_hold_guard_ms<0` → 拒绝；
5. `max_hold_guard_ms=0` 且无豁免 → 通过；
6. 合法的 charge 指令（豁免 + 正 guard）→ 通过；
7. `release_all` 短路优先于其它规则（先报 release_all 的错，不报子集/豁免的错）。

另外两项已有覆盖，本文件不重复：
- `ReplayRecord` 脏标记**双向**校验：`tests/test_m1_perception.py::test_m0_5_dirty_flag_and_reasons_must_agree`；
- `coerce_failcode` 各态兜底：`tests/test_m1_perception.py::test_m0_2_coerce_failcode_never_raises`（13 组输入，覆盖审查要求的六态）。
"""

from __future__ import annotations

import pytest

from core.contracts import KeyPulse, ShellCommand, TriggerSource

CHARGE_KEY = "charge_skill"


def _charge_cmd(**overrides: object) -> ShellCommand:
    """一条合法的 charge 指令基线：按住 + 声明 charge + 豁免 + 正 guard。"""
    kwargs: dict[str, object] = {
        "cmd_id": 1,
        "priority": 10,
        "desired_holds": (CHARGE_KEY,),
        "charge_keys": (CHARGE_KEY,),
        "hold_exempt_keys": (CHARGE_KEY,),
        "max_hold_guard_ms": 1200,
    }
    kwargs.update(overrides)
    return ShellCommand(**kwargs)  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------
# 反例 1：release_all 与“同时按住什么”互斥（L2 短路分支必须干净）
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "field",
    ["desired_holds", "pulses", "charge_keys", "hold_exempt_keys"],
)
def test_release_all_rejects_non_key_fields(field: str) -> None:
    """`release_all=True` 时四个键字段必须全空——非空即说明调用方语义自相矛盾。"""
    kwargs: dict[str, object] = {"cmd_id": 1, "priority": 999, "release_all": True}
    kwargs[field] = (KeyPulse(key="a"),) if field == "pulses" else ("a",)
    with pytest.raises(ValueError, match="release_all=True 时这些字段必须为空"):
        ShellCommand(**kwargs)  # type: ignore[arg-type]


def test_release_all_with_all_key_fields_empty_is_accepted() -> None:
    """急停指令的合法形态：四项全空，只带优先级。"""
    panic = ShellCommand(
        cmd_id=7,
        priority=999,
        release_all=True,
        trigger_source=TriggerSource.ESTOP_PIN,
        raw_pin_level=1,
        issued_at=12.5,
    )
    assert panic.release_all is True
    assert panic.desired_holds == ()
    assert panic.pulses == ()
    assert panic.charge_keys == ()
    assert panic.hold_exempt_keys == ()
    # 元信息（非键字段）不受 release_all 限制：急停必须能带触发源与引脚电平
    assert panic.priority == 999
    assert panic.trigger_source == TriggerSource.ESTOP_PIN
    assert panic.raw_pin_level == 1
    assert panic.issued_at == 12.5


def test_release_all_short_circuits_before_subset_rules() -> None:
    """短路优先：即使同时违反“子集/豁免”规则，也必须先报 release_all 的错。

    这样排障时才不会把“急停指令写脏了”误诊成“charge 语义配错了”。
    """
    with pytest.raises(ValueError, match="release_all=True"):
        ShellCommand(
            cmd_id=2,
            priority=999,
            release_all=True,
            charge_keys=("not_held",),  # 违反 charge ⊆ holds
            hold_exempt_keys=("not_held",),  # 违反 exempt ⊆ charge
            max_hold_guard_ms=0,  # 违反“有豁免必须正 guard”
        )


# --------------------------------------------------------------------------------------
# 反例 2：豁免必须绑定正 guard（L3：豁免只免误杀，不免硬上限）
# --------------------------------------------------------------------------------------


def test_exemption_without_guard_is_rejected() -> None:
    """`hold_exempt_keys` 非空但 `max_hold_guard_ms=0` → 拒绝（0 表示未声明 guard）。"""
    with pytest.raises(ValueError, match="max_hold_guard_ms 必须 > 0"):
        _charge_cmd(max_hold_guard_ms=0)


def test_exemption_without_charge_semantics_is_rejected_first() -> None:
    """未声明 charge 就豁免 → 先报“豁免必须与蓄力绑定”，而不是先抱怨 guard。"""
    with pytest.raises(ValueError, match="只能豁免已声明为 charge 语义的键"):
        ShellCommand(
            cmd_id=3,
            priority=10,
            desired_holds=(CHARGE_KEY,),
            hold_exempt_keys=(CHARGE_KEY,),
            max_hold_guard_ms=0,
        )


def test_negative_guard_is_rejected() -> None:
    """负数 guard 没有物理含义（连普通 hold 也不允许），必须构造期拒绝。"""
    with pytest.raises(ValueError, match="max_hold_guard_ms 不得为负"):
        ShellCommand(cmd_id=4, priority=1, desired_holds=("a",), max_hold_guard_ms=-1)


@pytest.mark.parametrize("guard", [-1, -1200])
def test_negative_guard_is_rejected_for_any_value(guard: int) -> None:
    with pytest.raises(ValueError, match="不得为负"):
        ShellCommand(cmd_id=5, priority=1, max_hold_guard_ms=guard)


# --------------------------------------------------------------------------------------
# 正例：默认值与本轮新增合法组合不得被误伤
# --------------------------------------------------------------------------------------


def test_zero_guard_without_exemption_is_accepted() -> None:
    """普通按住指令不需要 guard：`max_hold_guard_ms=0` 且无豁免必须放行。"""
    hold = ShellCommand(cmd_id=6, priority=10, desired_holds=("arrow_right",))
    assert hold.max_hold_guard_ms == 0
    assert hold.hold_exempt_keys == ()
    assert hold.desired_holds == ("arrow_right",)


def test_default_command_is_accepted() -> None:
    """全默认值构造必须成功（否则所有上游都得显式填字段）。"""
    command = ShellCommand(cmd_id=1, priority=0)
    assert command.release_all is False
    assert command.trigger_source == TriggerSource.SW_CMD


def test_valid_charge_command_is_accepted() -> None:
    """豁免 + 正 guard + 合法子集链：必须通过，且字段原样保留。"""
    charge = _charge_cmd()
    assert charge.charge_keys == (CHARGE_KEY,)
    assert charge.hold_exempt_keys == (CHARGE_KEY,)
    assert charge.max_hold_guard_ms == 1200
    assert set(charge.hold_exempt_keys) <= set(charge.charge_keys) <= set(charge.desired_holds)


def test_pulse_and_hold_mix_on_distinct_keys_is_accepted() -> None:
    """脉冲键与按住键不同即可共存（正例，防止把互斥规则写得过宽）。"""
    command = ShellCommand(
        cmd_id=8,
        priority=5,
        desired_holds=("arrow_up",),
        pulses=(KeyPulse(key="jump", hold_ms=30),),
    )
    assert {p.key for p in command.pulses}.isdisjoint(set(command.desired_holds))
