"""Overlay Mock 演示入口：``python -m ui.overlay``（无 PySide6、无引擎进程）。

做两件事：
1. 生成一段“录制好的 ``WorldSnapshot`` 序列”（含怪物坐标缺失的样本）；
2. 通过 ``dump_recording`` / ``load_recording`` 走一遍真实的文件格式，
   再逐帧渲染成绘制指令并打印——这就是 M1 阶段给团队看的调试画布 Mock。

接真实录制时：``python -m ui.overlay --record path/to/xxx.jsonl``。
"""

from __future__ import annotations

import argparse
import tempfile
from pathlib import Path

from ui.overlay.recording import dump_recording, load_recording
from ui.overlay.renderer import Canvas, DrawOp, OverlayRenderer, Tier
from ui.protocol.snapshot_codec import MobMark, Rect, WorldSnapshotSummary


def _synthetic_frames() -> tuple[WorldSnapshotSummary, ...]:
    """三段合成快照：位置/相机在动，怪物分别覆盖“坐标齐全 / 缺 x / 缺 x+y”。"""
    frames: list[WorldSnapshotSummary] = []
    for index, x in enumerate((320.0, 360.0, 402.0)):
        frames.append(
            WorldSnapshotSummary(
                snapshot_seq=index + 1,
                captured_at=100.0 + index / 60.0,
                map_id="mock_map",
                window_focused=True,
                user_yielded=False,
                world_x=x,
                world_y=540.0,
                vx=40.0,
                vy=0.0,
                cam_x=x - 640.0,
                cam_y=0.0,
                platform_id=3,
                loc_source="fused",
                confidence=0.92,
                vr_clamped_x=None,
                vr_clamped_y=None,
                hp_ratio=0.71,
                mp_ratio=0.55,
                energy=0.8,
                rest_state="active",
                mobs=(
                    MobMark(11, x + 120.0, 548.0, 3, "snail", 0.88, 100.0 + index / 60.0),
                    # 横向坐标不可信：只画虚线 + 问号
                    MobMark(12, None, 520.0, 3, "mushroom", 0.41, 100.0 + index / 60.0),
                    # 两个维度都不可信：右侧灰框问号
                    MobMark(13, None, None, -1, "slime", 0.22, 100.0 + index / 60.0),
                ),
                mobs_age_ms=120.0,
                view_rect=Rect(0.0, 0.0, 1280.0, 720.0),
                interact_rect=Rect(32.0, 96.0, 1180.0, 656.0),
                prediction=(x + 0.6, 540.0),
            )
        )
    return tuple(frames)


def _print_ops(frame_no: int, ops: tuple[DrawOp, ...]) -> None:
    print(f"--- 帧 {frame_no}：{len(ops)} 条绘制指令 ---")
    for op in ops:
        coords = " ".join(f"({x:.1f},{y:.1f})" for x, y in op.points)
        text = f' text="{op.text}"' if op.text else ""
        print(f"  {op.kind:<11} {op.color} alpha={op.alpha:.2f} {coords}{text}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Overlay B 档绘制 Mock（离线，无 Qt）")
    parser.add_argument("--record", type=Path, default=None, help="录制文件（JSONL）；缺省用合成样本")
    parser.add_argument("--grid", action="store_true", help="叠加 64px 网格（仅 B 档）")
    args = parser.parse_args(argv)

    if args.record is None:
        with tempfile.TemporaryDirectory(prefix="zdh_overlay_mock_") as tmp:
            path = dump_recording(Path(tmp) / "mock.jsonl", _synthetic_frames())
            frames = load_recording(path)
        print(f"已用合成录制（{len(frames)} 帧）；实际文件格式：JSONL + 首行 recording 头")
    else:
        frames = load_recording(args.record)
        print(f"已读取录制 {args.record}（{len(frames)} 帧）")

    renderer = OverlayRenderer(show_grid=args.grid)
    canvas = Canvas(1280.0, 720.0)
    for index, frame in enumerate(frames, start=1):
        ops = renderer.render(frame, canvas, tier=Tier.DEBUG)
        _print_ops(index, ops)
    print("Mock 渲染完成：绘制指令可直接交给 Qt 后端翻译（本轮不引入 Qt 依赖）")
    return 0


if __name__ == "__main__":  # pragma: no cover - 手动演示入口
    raise SystemExit(main())
