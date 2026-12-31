"""地形配准测试：用临时底图验证"给先验 → 局部精配准"的闭环与各类判空。

底图是离线产物（``assets/terrain/...``），这里在 pytest 的 ``tmp_path`` 里造一份，
不依赖任何真实素材，也不往仓库里塞二进制。
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import cv2
import numpy as np
import pytest

from perception.calib.loader import Calib, TerrainCfg, load_calib
from perception.fast.terrain import TerrainReader, gradient_magnitude
from perception.frame import to_bgra_view
from perception.snapshot import Reason
from perception.synth import make_frame

MAP_W, MAP_H = 1600, 1000
CAM = (320.0, 180.0)


@pytest.fixture(scope="module")
def calib() -> Calib:
    return load_calib()


def _terrain_dir(tmp_path: Path, *, broken_size: bool = False) -> Path:
    """造一份"地图梯度底图 + meta"，返回根目录。"""
    rng = np.random.default_rng(11)
    terrain_map = rng.integers(30, 220, size=(MAP_H, MAP_W), dtype=np.uint8)
    terrain_map = cv2.blur(terrain_map, (3, 3))
    plate = gradient_magnitude(terrain_map)
    cv2.imwrite(str(tmp_path / "plate.png"), plate)
    size = [MAP_W, MAP_H - 1] if broken_size else [MAP_W, MAP_H]
    meta = {
        "map_id": 100000000,
        "px_per_unit": 1.0,
        "origin": [0, 0],
        "plate_size": size,
        "valid_rects": [[0, 0, MAP_W, MAP_H]],
    }
    (tmp_path / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return tmp_path


def _scene_frame(tmp_path: Path, cam: tuple[float, float] = CAM):
    """造一张"相机位于 cam 时的游戏画面"（整幅画面 = 地图裁剪）。"""
    rng = np.random.default_rng(11)
    terrain_map = cv2.blur(rng.integers(30, 220, size=(MAP_H, MAP_W), dtype=np.uint8), (3, 3))
    crop = terrain_map[int(cam[1]) : int(cam[1]) + 720, int(cam[0]) : int(cam[0]) + 1280]
    bgr = np.repeat(crop[:, :, None], 3, axis=2)
    return make_frame(bgr, captured_at=0.0)


def _reader(calib: Calib, root: Path, **overrides) -> TerrainReader:
    cfg = TerrainCfg(
        map_id=100000000,
        plate="plate.png",
        meta="meta.json",
        px_per_unit=1.0,
        origin=(0, 0),
        search_radius=24,
        enabled_when_minimap_down=True,
    )
    for key, value in overrides.items():
        cfg = dataclasses.replace(cfg, **{key: value})
    return TerrainReader(dataclasses.replace(calib, terrain=cfg), root=root)


def test_terrain_recovers_camera_from_hint(calib: Calib, tmp_path: Path) -> None:
    root = _terrain_dir(tmp_path)
    reader = _reader(calib, root)
    view = to_bgra_view(_scene_frame(root))
    cam, reason = reader.read(view, cam_hint=(CAM[0] + 3, CAM[1] - 2), now=0.0)
    assert reason is None and cam is not None
    assert cam.source == "terrain"
    assert cam.x == pytest.approx(CAM[0], abs=2.0)
    assert cam.y == pytest.approx(CAM[1], abs=2.0)
    assert 0.0 < cam.conf <= 1.0


def test_terrain_without_hint_returns_low_conf(calib: Calib, tmp_path: Path) -> None:
    root = _terrain_dir(tmp_path)
    reader = _reader(calib, root)
    cam, reason = reader.read(to_bgra_view(_scene_frame(root)), cam_hint=None, now=0.0)
    assert cam is None and reason is Reason.LOW_CONF


def test_terrain_hint_far_off_returns_low_psr(calib: Calib, tmp_path: Path) -> None:
    root = _terrain_dir(tmp_path)
    reader = _reader(calib, root)
    cam, reason = reader.read(
        to_bgra_view(_scene_frame(root)), cam_hint=(CAM[0] + 200, CAM[1] + 100), now=0.0
    )
    assert cam is None and reason is Reason.LOW_PSR


def test_terrain_hint_outside_plate_returns_low_conf(calib: Calib, tmp_path: Path) -> None:
    root = _terrain_dir(tmp_path)
    reader = _reader(calib, root)
    cam, reason = reader.read(
        to_bgra_view(_scene_frame(root)), cam_hint=(-500.0, -400.0), now=0.0
    )
    assert cam is None and reason is Reason.LOW_CONF


def test_terrain_missing_assets(calib: Calib, tmp_path: Path) -> None:
    reader = _reader(calib, tmp_path)  # 空目录：没有 plate/meta
    cam, reason = reader.read(
        to_bgra_view(_scene_frame(tmp_path)), cam_hint=CAM, now=0.0
    )
    assert cam is None and reason is Reason.MISSING_TERRAIN


def test_terrain_plate_size_mismatch(calib: Calib, tmp_path: Path) -> None:
    root = _terrain_dir(tmp_path, broken_size=True)
    reader = _reader(calib, root)
    cam, reason = reader.read(to_bgra_view(_scene_frame(root)), cam_hint=CAM, now=0.0)
    assert cam is None and reason is Reason.MISSING_TERRAIN


def test_terrain_cooldown_after_too_many_failures(calib: Calib, tmp_path: Path) -> None:
    root = _terrain_dir(tmp_path)
    reader = _reader(calib, root, search_radius=2)
    view = to_bgra_view(_scene_frame(root))
    bad_hint = (CAM[0] + 200, CAM[1] + 100)
    max_fail = calib.thresholds.terrain_max_fail_frames
    for _ in range(max_fail):
        reader.read(view, cam_hint=bad_hint, now=0.0)
    cam, reason = reader.read(view, cam_hint=bad_hint, now=0.5)
    assert cam is None and reason is Reason.DISABLED  # 冷却中，不再白烧 CPU
    # 冷却期过后允许重试
    cam2, reason2 = reader.read(view, cam_hint=bad_hint, now=10.0)
    assert cam2 is None and reason2 is Reason.LOW_PSR
