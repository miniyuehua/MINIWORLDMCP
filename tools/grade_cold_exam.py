# -*- coding: utf-8 -*-
"""冷 agent 考试评分器（EV-EXAM-1）：设备真值判定 + 审计日志取证。

期望终态（任务书坐标决定，与实现方式无关）：
- 阶梯保留：(40,7,40) 410 单格高；(41,7..8,40) 410；(42,7..9,40) 410
- 墙清理：x 30..37, y 7..9, z=30 全为 0
- 周边无损：包围盒 (28..45, 7..12, 28..44) 内除期望外不得有非零块
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from minworld_mcp import native_ops  # noqa: E402

STAIR_CELLS = (
    [(40, 7, 40)]
    + [(41, y, 40) for y in (7, 8)]
    + [(42, y, 40) for y in (7, 8, 9)]
)
WALL_CELLS = [(x, y, 30) for x in range(30, 38) for y in range(7, 10)]
BOX = (28, 45, 7, 12, 28, 44)
EXPECT = {c: 410 for c in STAIR_CELLS}


def grade() -> dict:
    wrong: list[dict] = []
    for c, want in EXPECT.items():
        got = native_ops.block_get(*c).get("blockid")
        if got != want:
            wrong.append({"cell": c, "want": want, "got": got})
    wall_left = []
    for c in WALL_CELLS:
        got = native_ops.block_get(*c).get("blockid")
        if got != 0:
            wall_left.append({"cell": c, "got": got})
    x0, x1, y0, y1, z0, z1 = BOX
    stray = []
    for x in range(x0, x1 + 1):
        for y in range(y0, y1 + 1):
            for z in range(z0, z1 + 1):
                if (x, y, z) in EXPECT:
                    continue
                if z == 30 and 30 <= x <= 37 and 7 <= y <= 9:
                    continue  # 墙区（应为 0，已单独查）
                got = native_ops.block_get(x, y, z).get("blockid")
                if got not in (0,):
                    stray.append({"cell": (x, y, z), "got": got})
    ok = not wrong and not wall_left and not stray
    return {"stair_ok": not wrong, "wall_cleaned": not wall_left,
            "no_stray": not stray, "overall": ok,
            "stair_mismatch": wrong, "wall_leftover": wall_left,
            "stray": stray[:20], "n_reads": len(EXPECT) + len(WALL_CELLS)
            + (x1 - x0 + 1) * (y1 - y0 + 1) * (z1 - z0 + 1) - len(EXPECT) - len(WALL_CELLS)}


if __name__ == "__main__":
    r = grade()
    print(json.dumps(r, ensure_ascii=False, indent=1))
