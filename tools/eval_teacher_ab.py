# -*- coding: utf-8 -*-
"""教师标注一致性 A/B 评测（EV-TAB-1）装置。

设计（2027-01-02 用户拍板：真 A/B——教师带/不带范例标注一致性对比）：
- 教师 = 全新上下文的子智能体（无本会话历史、不知组合引擎实现，只有生产级文档上下文）
  ——对应生产现实：级联教师本来就是 agent 级模型调用。
- 条件 A（对照）：任务描述符 + 学生草稿 + 生产级 op 语义文档。
- 条件 B（实验）：同 A + teacher_exemplars（replay 真值对 + 缓存骨架，与 propose 附带同源）。
- 任务 16 个（覆盖 8 类型），双 flavor：agree（草稿=金标，理想教师应 accept）/ perturb（草稿单点扰动，理想教师应修正回金标）。
- 金标 = plan_student.propose 输出（480/480 数据集精确匹配 + 真机验证背书）。
- 指标：精确 plan_id 命中率（agr）、决策正确率、op 结构匹配率。
"""
from __future__ import annotations

import json
import random
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tools"))

from minworld_mcp import plans, plan_student  # noqa: E402
from minworld_mcp import exemplars as exm  # noqa: E402
from eval_cache_hitrate import _plot  # noqa: E402

OUT = REPO / "runtime" / "eval" / "teacher_ab"
N_TASKS = 16
BATCH = 4  # 每个教师实例批 4 任务（两条件同构，批内顺序效应对等）

# 教师可见的任务描述符 schema：单一事实源 = plan_student._TASK_PARAM_KEYS（EV-TAB-SPEC）。
# 历史坑：静态文案曾漂移（写了 size_x/dims/axis/dir/thickness 等真实 params 里不存在的键），
# 教师按文案对不上键 → 误 revise。改为动态生成；键名/必填逐项由真实校验表导出，杜绝再漂移。
_TYPE_SEMANTICS = {
    "wall": "沿轴 axis 的矩形墙体：占据 length×height 截面、thickness 厚",
    "platform": "origin.y 高度的平板（厚 1），覆盖 dx×dz",
    "shell_box": "空心盒体外壳（地/四墙/顶），内部留空；跨 dx×dy×dz",
    "pillar_row": "count 根 1×height×1 竖柱沿 +x 排列，第 i 根起点 x = origin.x + i*gap（相邻起点间距 gap 格）",
    "cleanup_region": "把区域 dx×dy×dz 内全部体素清为空气（blockid 冗余可带）",
    "box_fill": "实心长方体 dx×dy×dz",
    "tower": "单根实心塔柱 1×height×1",
    "stair_row": "沿 +x 的 count 级阶梯：第 i 级起点 x = origin.x + i*gap，高 i+1 的 1×(i+1)×1 柱",
}


def _schema_doc() -> str:
    lines = ["## 任务描述符 schema（task + params，零自然语言；键名逐字与键校验一致，不得臆造键）"]
    for ttype, (allowed, required) in plan_student._TASK_PARAM_KEYS.items():
        lines.append(f"- {ttype}: 参数 {', '.join(sorted(allowed))}"
                     f"（必填: {', '.join(sorted(required))}）—— {_TYPE_SEMANTICS.get(ttype, '')}")
    return "\n".join(lines) + "\n"


# 教师可见的生产级上下文（唯一信息来源；不含组合引擎确定性规则）
TEACHER_SPEC = """\
# Plan IR 标注教师规范（生产级文档）

你在为「迷你世界」建造系统标注学生的 Plan IR 草案。坐标系：体素网格，origin=[x,y,z] 为立方体
最小角，dims=[dx,dy,dz] 为三轴完整跨度（含端点，格数即跨度）。blockid=0 表示空气（用于清理）。

## 封闭词表算子（未知 op 一律不得出现）
- block_fill: 必填 origin(list[int,3]), dims(list[int,3]), blockid(int)；可选 state(int)。
  语义：把 [origin, origin+dims) 长方体内全部体素置为 blockid。
- verify_blocks: 必填 origin(list[3]), dims(list[3]), expect_blockid(int)；可选
  sample_rate(float 0~1, 全量精确校验 vs 抽样查异料), allow_empty(bool, 允许 bbox 内留空格——
  用于非实心形状如楼梯/柱阵, 此时配 expect_count(int)=期望占用格数精确校验), expect_count(int)。
  语义：执行后回读验证写入正确。
- scene_commit: 可选 name(str)。语义：场景一次性提交（放在计划末尾）。
- block_write: 必填 items(list)。语义：逐格写入（block_fill 是它的批量封装，优先用 block_fill）。

""" + _schema_doc() + """

## 你的工作
逐条审查学生草稿：草稿是否**精确**实现任务描述符？
- 正确 → decision="accept"，plan 原样返回。
- 有错（几何错误/参数与任务不符/遗漏清理或验证/用了非封闭词表写法等）→ decision="revise"，
  plan 输出你修正后的完整计划（修正必须仍是封闭词表 op，参数名精确）。
计划惯例：写块 op 在前，verify_blocks 随后（覆盖写入区域），scene_commit 收尾。
实心形状（wall/platform/box_fill/tower/shell_box 实体部分）用全量精确校验；非实心形状
（pillar_row/stair_row/空心盒）验证时注意 bbox 内合法空格的语义。

## 输出格式（严格遵守，无 markdown、无解释文字）
单个 JSON 对象：
{"results": [{"id": <任务编号>, "decision": "accept"|"revise", "plan": [<op>, ...]}, ...]}
"""


def _select_tasks() -> list[dict]:
    """W1 村庄负载 8 地块 → 覆盖 8 类型的 16 个任务（每类型 2 个）。"""
    tasks: list[dict] = []
    for i in range(8):
        tasks += _plot(i, random.Random(20270102))
    by_type: dict[str, list[dict]] = {}
    for t in tasks:
        by_type.setdefault(t["task"], []).append(t)
    picked: list[dict] = []
    for _round in range(2):
        for tt in sorted(by_type):
            pool = by_type[tt]
            if len(pool) > _round:
                picked.append(pool[_round])
    return picked[:N_TASKS]


def _perturb(plan: list[dict]) -> list[dict]:
    """单点扰动：第一个 block_fill 的 dims[1] ±1（height 类微差，参数级可发现）。"""
    out = json.loads(json.dumps(plan))
    for op in out:
        if op.get("op") == "block_fill":
            op["dims"] = [op["dims"][0], op["dims"][1] + 1, op["dims"][2]]
            break
    return out


def build() -> None:
    (OUT / "prompts").mkdir(parents=True, exist_ok=True)
    (OUT / "outputs").mkdir(parents=True, exist_ok=True)

    tasks = _select_tasks()
    manifest = {"spec": TEACHER_SPEC, "n_tasks": len(tasks), "items": []}

    for idx, t in enumerate(tasks):
        gold = plan_student.propose(json.loads(json.dumps(t)))["plan"]
        flavor = "agree" if idx % 2 == 0 else "perturb"
        draft = json.loads(json.dumps(gold)) if flavor == "agree" else _perturb(gold)
        plans.validate_ops(draft)  # 扰动必须仍是合法计划
        ex = exm.for_task(json.loads(json.dumps(t)), k=3)
        manifest["items"].append({
            "id": idx + 1, "flavor": flavor,
            "task": t, "gold": gold,
            "gold_plan_id": plans.plan_id(gold),
            "draft": draft, "draft_plan_id": plans.plan_id(draft),
            "exemplars": ex.get("exemplars", []),
        })

    # 双条件 × 4 批提示词
    conds = {"A": manifest["items"], "B": manifest["items"]}
    for cond, items in conds.items():
        for b in range((len(items) + BATCH - 1) // BATCH):
            chunk = items[b * BATCH:(b + 1) * BATCH]
            parts = [TEACHER_SPEC, "\n# 待标注任务\n"]
            for it in chunk:
                parts.append(f"\n[{it['id']}] task={json.dumps(it['task'], ensure_ascii=False)}")
                parts.append(f"draft={json.dumps(it['draft'], ensure_ascii=False)}")
                if cond == "B":
                    parts.append(f"teacher_exemplars={json.dumps(it['exemplars'], ensure_ascii=False)}")
            parts.append('\n按规范输出 JSON 写入文件 runtime/eval/teacher_ab/outputs/'
                         f'{cond}{b + 1}.json（UTF-8，内容仅一个 JSON 对象）。')
            (OUT / "prompts" / f"{cond}{b + 1}.txt").write_text(
                "\n".join(parts), encoding="utf-8")

    (OUT / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    print(f"tasks={len(manifest['items'])} "
          f"flavors={ {f: sum(1 for i in manifest['items'] if i['flavor'] == f) for f in ('agree', 'perturb')} }")
    print("prompts:", sorted(p.name for p in (OUT / 'prompts').iterdir()))
    for it in manifest["items"]:
        print(f"  [{it['id']:>2}] {it['flavor']:<7} {it['task']['task']:<14} "
              f"gold_ops={len(it['gold'])} draft_id={it['draft_plan_id'][:8]} "
              f"gold_id={it['gold_plan_id'][:8]}")


if __name__ == "__main__":
    build()
