"""D1 蒸馏学生服务层：plan 提案者纯 numpy 前向（不 import torch）。

复刻 llama.cpp「PyTorch 训练、轻量运行时」分工：
- 训练侧 tools/train_plan_proposer.py（torch + CUDA，RTX 5060）→ plan_student.npz
- 服务侧本文件：numpy 前向（微秒级）→ op 骨架 → **确定性组合引擎填数值槽** →
  plans.validate_ops 结构验证 → plans.dry_run 成本估算。**绝不执行**——
  执行仍走 mw_plan（云端确认门控）。

三铁律在本文件的落实：
1. API 事实不进权重：op 语义全部在 plans.OP_SPECS 注册表，本文件只做组合
2. 网络只产 op 骨架：数值由 COMPOSITION 注册表（确定性代码）填入
3. 封闭词表强制：解码只可能产生训练词表内的 token；未知结构 loudly 报错

被云端确认接受的提案经 record_feedback 回流 runtime/student_feedback.jsonl，
作为下一轮训练数据（提案接受率 = 真指标）。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

import numpy as np

from . import plans
from . import plan_cache

REPO = Path(__file__).resolve().parents[1]
TRAIN_DIR = REPO / "runtime" / "training"
NPZ_PATH = TRAIN_DIR / "plan_student.npz"
META_PATH = TRAIN_DIR / "student_vocab.json"
FEEDBACK_PATH = REPO / "runtime" / "student_feedback.jsonl"
PROPOSALS_PATH = REPO / "runtime" / "student_proposals.jsonl"

# 学生训练分布的封闭任务类型（与 student_vocab.json / 训练脚本一致；
# cascade_features 等外部消费者用它做 one-hot——分布外类型 loudly 拒绝在 propose）
TASK_TYPES = ["wall", "platform", "shell_box", "pillar_row", "cleanup_region",
              "box_fill", "tower", "stair_row"]


# ---------------------------------------------------------------- 权重加载

class _StudentRuntime:
    """npz 权重 + numpy 前向运行时（懒加载，进程内复用）。"""

    def __init__(self) -> None:
        if not NPZ_PATH.exists() or not META_PATH.exists():
            raise FileNotFoundError(
                "学生权重缺失：先跑 tools/train_plan_proposer.py 生成 "
                f"{NPZ_PATH.name} 与 {META_PATH.name}")
        self.meta = json.loads(META_PATH.read_text(encoding="utf-8"))
        w = np.load(NPZ_PATH)
        self.tok = self.meta["dec_tokens"]
        self.pad, self.bos, self.eos = (self.meta["special"][k] for k in ("pad", "bos", "eos"))
        self.ops = set(self.meta["dec_ops"])
        self.args = set(self.meta["dec_args"])
        self.ids = set(self.meta["dec_ids"])
        self.task_types = self.meta["task_types"]
        self.param_keys = self.meta["param_keys"]
        self.axes = self.meta["axes"]
        self.blockids = self.meta["blockids_onehot"]
        self.norm_max = self.meta["norm_max"]
        self.max_len = self.meta["max_len"]
        d = self.meta["dims"]
        self.input_dim, self.hid, self.emb = d["input"], d["hid"], d["emb"]
        # GRU 三门按 r/z/n 堆叠（与 torch.nn.GRU 一致）
        self.w_ih = w["gru.weight_ih_l0"]     # (3*emb, hid)
        self.w_hh = w["gru.weight_hh_l0"]     # (3*emb, emb)
        self.b_ih = w["gru.bias_ih_l0"]
        self.b_hh = w["gru.bias_hh_l0"]
        self.w_enc1, self.b_enc1 = w["enc.0.weight"], w["enc.0.bias"]
        self.w_enc2, self.b_enc2 = w["enc.2.weight"], w["enc.2.bias"]
        self.w_out, self.b_out = w["out.weight"], w["out.bias"]
        self.w_emb = w["emb.weight"]          # (vocab, hid) 查表矩阵

    # ---- numpy 前向 ----

    def encode_input(self, task: dict) -> np.ndarray:
        """与训练脚本 tools/train_plan_proposer.encode_input 严格同构。"""
        v = np.zeros(self.input_dim, dtype=np.float32)
        params = task.get("params", {})
        v[self.task_types.index(task["task"])] = 1.0
        i = len(self.task_types)
        for k in self.param_keys:
            if k in params:
                v[i + self.param_keys.index(k)] = 1.0
        i += len(self.param_keys)
        if "origin" in params:
            v[i:i + 3] = [params["origin"][0] / 500.0, params["origin"][1] / 60.0,
                          params["origin"][2] / 500.0]
        i += 3
        if params.get("axis") in self.axes:
            v[i + self.axes.index(params["axis"])] = 1.0
        i += len(self.axes)
        if "blockid" in params:
            v[i + self.blockids.index(int(params["blockid"]))] = 1.0
        i += len(self.blockids)
        for k in ["count", "dx", "dy", "dz", "gap", "height", "length"]:
            if k in params:
                v[i] = float(params[k]) / float(self.norm_max[k])
            i += 1
        return v

    @staticmethod
    def _gru_cell(x: np.ndarray, h: np.ndarray, rt: _StudentRuntime) -> np.ndarray:
        e = rt.emb
        z_all = rt.w_ih @ x + rt.b_ih + rt.w_hh @ h + rt.b_hh
        r, z = z_all[:e], z_all[e:2 * e]
        r_s, z_s = 1 / (1 + np.exp(-r)), 1 / (1 + np.exp(-z))
        n_t = np.tanh(rt.w_ih[2 * e:] @ x + rt.b_ih[2 * e:] + r_s * (rt.w_hh[2 * e:] @ h + rt.b_hh[2 * e:]))
        return (1 - z_s) * n_t + z_s * h

    def greedy_decode(self, task: dict) -> list[int]:
        x = self.encode_input(task)
        h = np.tanh(self.w_enc1 @ x + self.b_enc1)
        h = self.w_enc2 @ h + self.b_enc2  # 末层 Linear 无激活（对齐 torch Sequential(Linear,Tanh,Linear)）
        ids: list[int] = []
        cur = float(self.bos)
        for _ in range(self.max_len):
            e = self.w_emb[int(cur)]  # embedding 查表（等价于 one-hot × W_emb）
            h = self._gru_cell(e, h, self)
            logits = self.w_out @ h + self.b_out
            nxt = int(logits.argmax())
            if nxt == self.eos:
                break
            if nxt not in (self.pad, self.bos):
                ids.append(nxt)
            cur = float(nxt)
        return ids

    def tokens_to_skeleton(self, ids: list[int]) -> list[dict]:
        ops, cur, last_key = [], None, None
        for t in ids:
            tok = self.tok[t]
            if tok in self.ops:
                cur = {"op": tok, "args": [], "id": None}
                ops.append(cur)
                last_key = None
            elif cur is not None:
                if tok in self.args:
                    cur["args"].append(tok)
                    last_key = tok
                elif tok in self.ids and last_key == "id":
                    cur["id"] = tok
        return ops


_RUNTIME: _StudentRuntime | None = None

# 封闭词表的参数键校验（EV-STAIR-VALIDATE）：冷 agent 终考实证——考生用自然语言
# 参数名 steps/step_gap 调 stair_row，未知键被静默忽略 → 网络在缺 count/gap 特征下
# 退化输出单根 tower 柱（fills=1），考生误以为"学生错误"。未知键/缺必填必须 loudly 拒绝。
# 值为 (合法键, 必填键)；必填 = 组合引擎确定性填槽实际引用的键（blockid 可缺省默认 0）。
_TASK_PARAM_KEYS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "wall": (frozenset({"origin", "axis", "length", "height", "thickness", "blockid"}),
             frozenset({"origin", "axis", "length", "height", "thickness"})),
    "platform": (frozenset({"origin", "dx", "dz", "blockid"}),
                 frozenset({"origin", "dx", "dz"})),
    "shell_box": (frozenset({"origin", "dx", "dy", "dz", "blockid"}),
                  frozenset({"origin", "dx", "dy", "dz"})),
    "pillar_row": (frozenset({"origin", "count", "gap", "height", "blockid"}),
                   frozenset({"origin", "count", "gap", "height"})),
    "cleanup_region": (frozenset({"origin", "dx", "dy", "dz", "blockid"}),
                       frozenset({"origin", "dx", "dy", "dz"})),
    "box_fill": (frozenset({"origin", "dx", "dy", "dz", "blockid"}),
                 frozenset({"origin", "dx", "dy", "dz"})),
    "tower": (frozenset({"origin", "height", "blockid"}),
              frozenset({"origin", "height"})),
    "stair_row": (frozenset({"origin", "count", "gap", "blockid"}),
                  frozenset({"origin", "count", "gap"})),
}
# 跨类型常见误用键 → 正确键的指引（错误消息里主动给出）
_KEY_ALIAS_HINTS = {"steps": "count", "step_gap": "gap", "step": "count",
                    "level": "count", "levels": "count", "spacing": "gap",
                    "tall": "height", "long": "length", "block": "blockid",
                    "size": "count"}


def _validate_task(task: dict) -> None:
    """封闭词表参数校验：未知键/缺必填 loudly 拒绝并给出正确键（含常见自然语言别名提示）。"""
    ttype = task.get("task")
    p = task.get("params") or {}
    spec = _TASK_PARAM_KEYS.get(ttype)
    if spec is None:
        raise ValueError(f"未知 task_type {ttype!r}；封闭词表 = {sorted(_TASK_PARAM_KEYS)}"
                         "（键名语义见 mw_brief.build_semantics）")
    allowed, required = spec
    unknown = sorted(set(p) - allowed)
    if unknown:
        hints = []
        for k in unknown:
            if k in _KEY_ALIAS_HINTS:
                hints.append(f"{k}→{_KEY_ALIAS_HINTS[k]}")
        hint_s = f"（疑似别名: {', '.join(hints)}）" if hints else ""
        raise ValueError(f"{ttype} 不接受参数 {unknown}{hint_s}；合法参数: {sorted(allowed)}；"
                         f"键名语义见 mw_brief.build_semantics")
    missing = sorted(required - set(p))
    if missing:
        raise ValueError(f"{ttype} 缺必填参数 {missing}；合法参数: {sorted(allowed)}；"
                         f"键名语义见 mw_brief.build_semantics")



def get_runtime() -> _StudentRuntime:
    global _RUNTIME
    if _RUNTIME is None:
        _RUNTIME = _StudentRuntime()
    return _RUNTIME


# ---------------------------------------------------------------- 确定性模板骨架（EV-ABLATE）
# 消融装置：不用权重，按任务类型直接给出与网络解码同构的 op 骨架（args 列表逐字对齐
# tokens_to_skeleton 产物）。若与网络骨架在所有样本上等价，说明学生目前=模板查表。
_T_TPL_FILL_ARGS = ["origin", "dims", "blockid", "id"]
_T_TPL_VERIFY_ARGS = ["origin", "dims", "expect_blockid", "sample_rate"]
_T_TPL_COMMIT_ARGS = ["name"]


def template_skeleton(task: dict) -> list[dict]:
    """确定性模板骨架（零权重）：返回与 `tokens_to_skeleton(greedy_decode(task))` 同构的节点表。"""
    ttype = (task or {}).get("task")
    p = (task or {}).get("params") or {}

    def _fill(oid: str) -> dict:
        return {"op": "block_fill", "id": oid, "args": list(_T_TPL_FILL_ARGS)}

    verify = {"op": "verify_blocks", "id": None, "args": list(_T_TPL_VERIFY_ARGS)}
    commit = {"op": "scene_commit", "id": None, "args": list(_T_TPL_COMMIT_ARGS)}

    def _count() -> int:
        n = p.get("count")
        if not isinstance(n, int) or n <= 0:
            raise ValueError(f"template_skeleton: {ttype} 需要正整数 count，实际 {n!r}")
        return n

    if ttype == "wall":
        return [_fill("wall"), verify]
    if ttype == "platform":
        return [_fill("platform"), verify, commit]
    if ttype == "shell_box":
        return [_fill(x) for x in ("floor", "roof", "wall_n", "wall_s", "wall_w", "wall_e")] + [verify]
    if ttype == "cleanup_region":
        return [_fill("cleanup"), verify]
    if ttype == "box_fill":
        return [_fill("box"), verify, commit]
    if ttype == "tower":
        return [_fill("tower"), verify, commit]
    if ttype == "pillar_row":
        return [_fill("pillar")] * _count() + [verify]
    if ttype == "stair_row":
        return [_fill("step")] * _count() + [verify]
    raise ValueError(f"template_skeleton: 未知 task_type {ttype!r}（封闭词表 {sorted(TASK_TYPES)}）")


# ---------------------------------------------------------------- 组合引擎

# 确定性填槽注册表：网络产骨架，数值在这里由代码填入（三铁律之二）。
# 这些是「组合知识」而非 API 事实——API 语义仍在 plans.OP_SPECS。
# ORIGIN_ADJ[id] 返回相对 origin 的绝对偏移（shell_box 壳体拓扑来自数据集金标）。
def _origin_adj(oid: str, p: dict) -> tuple[int, int, int]:
    dx, dy, dz = p.get("dx", 1), p.get("dy", 1), p.get("dz", 1)
    table = {
        "floor": (0, 0, 0), "roof": (0, dy - 1, 0),
        "wall_n": (0, 0, 0), "wall_s": (0, 0, dz - 1),
        "wall_w": (0, 0, 0), "wall_e": (dx - 1, 0, 0),
        "wall": (0, 0, 0), "platform": (0, 0, 0), "cleanup": (0, 0, 0),
        "box": (0, 0, 0), "tower": (0, 0, 0),
    }
    if oid not in table:
        raise ValueError(f"组合引擎不认识 id 字面量 {oid!r}（封闭词表拒绝）")
    return table[oid]
DIMS_OF = {
    "wall": "wall_dims", "platform": ["dx", 1, "dz"], "floor": ["dx", 1, "dz"],
    "roof": ["dx", 1, "dz"], "wall_n": ["dx", "dy", 1], "wall_s": ["dx", "dy", 1],
    "wall_w": [1, "dy", "dz"], "wall_e": [1, "dy", "dz"],
    "cleanup": ["dx", "dy", "dz"], "pillar": [1, "height", 1],
    "box": ["dx", "dy", "dz"], "tower": [1, "height", 1],
}
# wall 的 dims 排布由 axis 决定（x → [length,height,thickness]，z → 翻转）
VERIFY_RATE = {"wall": 0.02, "platform": 0.01, "shell_box": 0.005,
               "cleanup_region": 0.01, "box_fill": 0.01, "tower": 0.02}
# 形状化验证类型：bbox 含合法空格（柱阵/阶梯/空心盒壳），verify 用 allow_empty+expect_count，
# rate 体积感知（≤512 全量精确校验占格数，>512 抽样只查异料）。
# shell_box 由 EV-TAB-2 补样暴露：空心盒 bbox 内部必为空腔，实心语义会把合法空格判失配。
_SHAPED_TYPES = {"pillar_row", "stair_row", "shell_box"}


def _wall_dims(p: dict) -> list[int]:
    axis = p.get("axis")
    if axis == "x":
        return [p["length"], p["height"], p["thickness"]]
    if axis == "z":
        return [p["thickness"], p["height"], p["length"]]
    # loudly 拒绝（EV-EXAM-3 教训）：缺 axis 曾静默按 z 处理——冷 agent 不传 axis
    # 得到朝向完全不同的墙且无任何告警，违反封闭词表 loudly 铁律。
    raise ValueError(f"wall 任务缺必填参数 axis（x|z）：params keys={sorted(p)}")


def _bbox(fills: list[dict]) -> tuple[list[int], list[int]]:
    lo = [min(f["origin"][i] for f in fills) for i in range(3)]
    hi = [max(f["origin"][i] + f["dims"][i] - 1 for f in fills) for i in range(3)]
    return lo, [hi[i] - lo[i] + 1 for i in range(3)]


def _union_voxels(fills: list[dict]) -> int:
    """fills 并集的体素数（expect_count 正确值）——shell_box 的 6 个壳面在棱角处重叠，
    简单 sum(dims 乘积) 会高估；柱阵/阶梯 fill 互不相交时与 sum 等价。"""
    seen: set[tuple[int, int, int]] = set()
    for f in fills:
        x0, y0, z0 = f["origin"]
        dx, dy, dz = f["dims"]
        for x in range(x0, x0 + dx):
            for y in range(y0, y0 + dy):
                for z in range(z0, z0 + dz):
                    seen.add((x, y, z))
    return len(seen)


def compose_plan(task: dict, skeleton: list[dict]) -> list[dict]:
    """骨架 → 完整 Plan IR。任何无法填的槽位 loudly 报错（封闭词表强制）。"""
    ttype, p = task["task"], dict(task.get("params", {}))
    # 类型-骨架前置护栏（先于填槽，防先撞 p["gap"]/p["height"] KeyError 而非类型不匹配消息）
    if ttype == "stair_row":
        if any(n.get("id") == "pillar" for n in skeleton):
            raise ValueError("骨架一致性护栏：stair_row 骨架混入 pillar 节点，类型不匹配")
    elif ttype == "pillar_row":
        if any(n.get("id") == "step" for n in skeleton):
            raise ValueError("骨架一致性护栏：pillar_row 骨架混入 step 节点，类型不匹配")
    elif any(n.get("id") in ("step", "pillar") for n in skeleton):
        raise ValueError(f"骨架一致性护栏：{ttype} 的骨架含 step/pillar 节点，类型不匹配")
    out: list[dict] = []
    fills: list[dict] = []
    pillar_i = 0
    step_n = 0
    pillar_n = 0
    for node in skeleton:
        op, oid = node["op"], node["id"]
        spec: dict[str, Any] = {"op": op}
        if op in ("block_fill", "block_write"):
            if op == "block_fill" and oid is None:
                raise ValueError(f"组合引擎无法填槽：{op} 缺 id 字面量（骨架不完整）")
            if oid in ("pillar", "step"):  # 按序还原：origin += i*gap；step 高度递增
                origin = [p["origin"][0] + pillar_i * p["gap"], p["origin"][1], p["origin"][2]]
                pillar_i += 1
                if oid == "step":
                    step_n += 1
                    dims = [1, pillar_i, 1]  # 第 i 级（1-based）：高度 i
                    spec.update(origin=origin, dims=dims, id=f"step{pillar_i - 1}",
                                blockid=int(p.get("blockid", 0)))
                    fills.append(spec)
                    out.append(spec)
                    continue
                pillar_n += 1
                final_id = f"pillar{pillar_i - 1}"
            else:
                ax, ay, az = _origin_adj(oid, p)
                o = p["origin"]
                origin = [o[0] + ax, o[1] + ay, o[2] + az]
                final_id = oid
            dims_rule = DIMS_OF.get(oid)
            if dims_rule is None:
                raise ValueError(f"组合引擎不认识 id 字面量 {oid!r} 的 dims 规则")
            if dims_rule == "wall_dims":
                dims = _wall_dims(p)
            else:
                # 规则元素：int=字面量，str=参数键（确定性填槽，无歧义）
                dims = [d if isinstance(d, int) else p[d] for d in dims_rule]
            spec.update(origin=origin, dims=dims, id=final_id)
            if "blockid" in node["args"]:
                spec["blockid"] = 0 if oid == "cleanup" else int(p.get("blockid", 0))
            fills.append(spec)
        elif op == "verify_blocks":
            if not fills:
                raise ValueError("组合引擎：verify_blocks 前无 block_fill，无法计算包围盒")
            lo, dims = _bbox(fills)
            if ttype == "pillar_row":
                # bbox 跨距 = (count-1)*gap + 1（与 fills 几何及 stair_row 的 _bbox 一致）；
                # 曾硬编码 gap*count 多出 1 列空列（教师 A/B 扩样审出：count=3 gap=2 应为 [5,3,1] 而非 [6,3,1]）
                dims = [(p["count"] - 1) * p["gap"] + 1, p["height"], 1]
            vol = dims[0] * dims[1] * dims[2]
            if ttype in _SHAPED_TYPES:  # 形状化验证：bbox 有合法空格（EV-SEM-V2）
                spec.update(origin=lo, dims=dims,
                            expect_blockid=int(fills[0].get("blockid", 0)),
                            allow_empty=True,
                            expect_count=_union_voxels(fills),
                            sample_rate=1.0 if vol <= 512 else 0.05)
            else:
                spec.update(origin=lo, dims=dims,
                            expect_blockid=int(fills[0].get("blockid", 0)),
                            sample_rate=VERIFY_RATE.get(ttype, 0.02))
        elif op == "scene_commit":
            # 确定性 name（EV-TAB2-DET）：曾用内置 hash()——Python 每进程随机盐（PYTHONHASHSEED），
            # 同一 task 跨进程 propose 出不同 name → plan_id 漂移 → plan_done 幂等账本跨进程失效、
            # 教师金标/评测不可复现。改 sha1（稳定、与进程无关）。
            h = int(hashlib.sha1(json.dumps([ttype, p], sort_keys=True).encode("utf-8")).hexdigest()[:8], 16)
            spec["name"] = f"{ttype}_{h % 1000:03d}"
        elif op == "model_import":
            spec["path"] = p.get("path", "<待填>")
        elif op == "lua":
            spec["code"] = p.get("code", "<待填>")
        else:  # 封闭词表之外——不可能从解码产生，防御性 loudly
            raise ValueError(f"未知 op {op!r}（封闭词表拒绝）")
        out.append(spec)
    # 骨架-参数一致性护栏（EV-STAIR-VALIDATE）：step/pillar 节点数必须等于 count——
    # 网络长序列退化会多/少产节点（count=8 解码出 9 个 step 实锤），静默接受=错误的阶梯/柱阵。
    if ttype == "stair_row":
        if step_n != p["count"] or pillar_n:
            raise ValueError(f"骨架一致性护栏：stair_row 解码出 {step_n} 个 step（应为 count={p['count']}）"
                             f"、{pillar_n} 个 pillar（应为 0）——模型输出不稳定，loudly 拒绝；可重试或改走 mw_plan 任意几何通道")
    elif ttype == "pillar_row":
        if pillar_n != p["count"] or step_n:
            raise ValueError(f"骨架一致性护栏：pillar_row 解码出 {pillar_n} 个 pillar（应为 count={p['count']}）"
                             f"、{step_n} 个 step（应为 0）——模型输出不稳定，loudly 拒绝")
    elif step_n or pillar_n:
        raise ValueError(f"骨架一致性护栏：{ttype} 的骨架混入 step/pillar 节点（step={step_n}, pillar={pillar_n}），类型不匹配")
    return out


def propose_backend() -> str:
    """当前 proposer 后端（环境变量 MW_PROPOSE_BACKEND，默认 template）。

    template：先走零权重 template_skeleton（EV-ABLATE 实测 490/490 与学生在封闭
              分布上逐节点同构、快约 200×）；模板失败才回退学生网络。
    student ：强制走原学生路径（cache_skeleton / distilled_student，权重 +
              形状缓存；用于分布漂移探针与消融对照）。
    auto    ：同 template（先模板后学生）。
    """
    return (os.environ.get("MW_PROPOSE_BACKEND") or "template").strip().lower()


def propose(task: dict) -> dict[str, Any]:
    """提案：任务描述符 → 骨架 → 完整 Plan IR → validate + dry_run。

    后端（EV-ABLATE 消融后默认模板优先，可用 MW_PROPOSE_BACKEND=student 切回）：
    - template_skeleton（默认）：零权重确定性查表，不加载 npz、不依赖权重文件；
    - 回退学生网络：形状键缓存命中 → cache_skeleton；否则前向解码 → distilled_student；
      （EV-CACHE-1：形状命中复用骨架重组，实测骨架一致 1.0 + 平移等价 1.0）
    via 区分来源；缓存命中在级联路由中独立记账（record_feedback）。"""
    _validate_task(task)
    backend = propose_backend()
    skeleton = None
    cache_info = None
    hit = None
    via = "template_skeleton"
    if backend in ("template", "auto", ""):
        try:
            skeleton = template_skeleton(task)
        except ValueError:
            skeleton = None  # 模板不认识 → 回退学生（保留扩展位：新类型）
    if skeleton is None:
        rt = get_runtime()
        hit = plan_cache.get_skeleton(task)
        if hit is not None:
            skeleton, cache_info = hit
            via = "cache_skeleton"
        else:
            skeleton = rt.tokens_to_skeleton(rt.greedy_decode(task))
            cache_info = None
            via = "distilled_student"
    if not skeleton:
        raise ValueError("学生解码为空骨架（任务描述符超出训练分布？）")
    try:
        plan = compose_plan(task, skeleton)
    except ValueError:
        if hit is not None:
            # 缓存骨架未过护栏 → 清除该条自愈（下次重走网络前向），异常照旧上抛
            try:
                plan_cache.drop_skeleton(task)
            except Exception:
                pass
        raise
    if hit is None and via != "template_skeleton":
        # 仅组合通过护栏的骨架入缓存（EV-STAIR-VALIDATE：坏骨架不得污染缓存）
        plan_cache.put_skeleton(task, skeleton)
    validated = plans.validate_ops(plan)      # 结构 loudly 验证
    cost = plans.dry_run(validated)           # 成本估算，绝不执行
    pid = plans.plan_id(validated)
    _remember_proposal(pid, task, validated, via)
    router = _router_hint(task)
    out = {"proposal_id": pid, "via": via, "cache": cache_info, "task": task,
           "plan": validated, "dry_run": cost, "router": router,
           "gate": "execution_requires_mw_plan_confirm"}
    if router.get("arm") == "teacher_direct":
        # 教师 few-shot 范例库（EV-CACHE-2 延伸）：路由建议调教师时，附上
        # 最相似的已验证对/缓存骨架，供教师标注保持一致（故障绝不阻塞）。
        try:
            from . import exemplars
            out["teacher_exemplars"] = exemplars.for_task(task, k=2)
        except Exception as e:
            out["teacher_exemplars"] = {"ok": False, "error": str(e)}
    return out


_PROPOSAL_FPS: dict[str, Any] = {}  # path -> 持久追加句柄（EV-CACHE-2 剖析：每次
# propose 重开文件 ~1.7ms，是缓存命中路径的最大头；按路径键控，异常即弃）


def _remember_proposal(pid: str, task: dict, plan: list[dict],
                       via: str = "distilled_student") -> None:
    """提案登记（反馈回流时按 proposal_id 取回 task/plan/via/接受状态）。失败不阻塞提案。"""
    try:
        PROPOSALS_PATH.parent.mkdir(parents=True, exist_ok=True)
        key = str(PROPOSALS_PATH)
        f = _PROPOSAL_FPS.get(key)
        if f is None or f.closed:
            f = PROPOSALS_PATH.open("a", encoding="utf-8")
            _PROPOSAL_FPS[key] = f
        f.write(json.dumps({"ts": time.time(), "proposal_id": pid, "task": task,
                            "plan": plan, "via": via}, ensure_ascii=False) + "\n")
        f.flush()
    except Exception:
        try:
            _PROPOSAL_FPS.pop(str(PROPOSALS_PATH), None)  # 句柄损坏 → 下次重开
        except Exception:
            pass


def _load_proposal(pid: str) -> dict[str, Any]:
    """取最后一次匹配的提案登记（含此前 feedback 合并进去的 accepted/teacher_plan）。

    性能（EV-CACHE-2 剖析）：倒序扫描首个命中即返回——登记是追加式，
    最新记录在文件尾部；此前全量正向扫描 512KB 尾巴是反馈热路径瓶颈。"""
    try:
        if PROPOSALS_PATH.exists():
            data = PROPOSALS_PATH.read_text(encoding="utf-8")[-512 * 1024:]
            for line in reversed(data.splitlines()):
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("proposal_id") == pid:
                    return rec
    except Exception:
        pass
    return {}


def _remember_feedback_state(pid: str, task: dict, accepted: Any,
                             teacher_plan: Any, extra: dict | None = None) -> None:
    """把接受状态合并进提案登记（两阶段反馈：先决策后验证）。

    合并而非覆盖：保留此前登记的 plan 等字段（replay 回流要取学生原 plan）。
    extra：附加字段（如 auto_complete 幂等标记），同样合并保留。"""
    try:
        prev = _load_proposal(pid)
        merged = {k: v for k, v in prev.items() if k not in ("ts", "proposal_id")}
        merged.update({"ts": time.time(), "proposal_id": pid, "task": task,
                       "accepted": accepted, "teacher_plan": teacher_plan})
        if extra:
            for k, v in extra.items():
                if isinstance(v, dict) and isinstance(merged.get(k), dict):
                    nv = dict(merged[k])
                    nv.update({kk: vv for kk, vv in v.items() if vv is not None})
                    merged[k] = nv
                else:
                    merged[k] = v
        PROPOSALS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with PROPOSALS_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(merged, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _find_by_executed_plan(pid: str) -> dict[str, Any]:
    """执行 plan_id 反查提案登记：先按提案 plan_id 匹配，再按已登记 teacher_plan 哈希匹配。

    teacher_plan 反查用于教师修订被执行的场景（决策阶段已由 agent 登记，
    服务端只自动补 verified 阶段）。倒序扫描（登记为追加式，最新在尾部）。"""
    rec = _load_proposal(pid)
    if rec.get("plan"):
        return rec
    try:
        if PROPOSALS_PATH.exists():
            data = PROPOSALS_PATH.read_text(encoding="utf-8")[-512 * 1024:]
            for line in reversed(data.splitlines()):
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                tp = r.get("teacher_plan")
                if isinstance(tp, list) and tp:
                    try:
                        if plans.plan_id(plans.validate_ops(tp)) == pid:
                            return r
                    except Exception:
                        continue
    except Exception:
        pass
    return {}


def auto_capture(plan_id: str, exec_results: list[dict] | None,
                 note: str = "auto:confirm") -> dict[str, Any]:
    """执行侧自动反馈捕获（EV-FBAUTO-1）：mw_plan(execute, confirm) 成功后由服务端调用。

    闭环自动化：agent 不再需要手动两阶段反馈——
    - 执行 plan_id 命中学生提案 → 视为 accepted=True（草案被原样执行）；
    - 命中已登记 teacher_plan → 教师修订被执行（决策阶段归 agent/自动补 False），
      服务端只补 verified 阶段；
    - verified 从执行结果中的 verify_blocks op 回读推导：有 verify 且全 ok→True、
      verify 失败→False；无 verify op 一律 None（不虚构验证真值）；
    - 幂等：提案状态写 auto_complete 标记，重复捕获与重复手动反馈自动去重，
      不产生重复奖励（防 LinUCB 双计污染）。
    失败绝不阻塞业务：任何异常向上返回 captured=False。"""
    if not plan_id or not isinstance(exec_results, list):
        return {"captured": False, "why": "bad_args"}
    try:
        rec = _find_by_executed_plan(plan_id)
        target_pid = rec.get("proposal_id")
        if not rec or not target_pid:
            return {"captured": False, "why": "no_matching_proposal"}
        is_draft = plan_id == target_pid
        prev = _load_proposal(target_pid)
        verified: bool | None = None
        verify_res = [r for r in exec_results if r.get("op") == "verify_blocks"]
        if verify_res:
            verified = all(bool(r.get("ok")) for r in verify_res)
        # 无 verify op → verified=None（不虚构）
        # 幂等去重：同一执行 plan_id 已捕获过 → 跳过
        ac = prev.get("auto_complete") or {}
        if ac.get("exec_plan_id") == plan_id:
            return {"captured": False, "dedup": True, "proposal_id": target_pid}
        if is_draft:
            accepted_val: bool = True
        else:
            accepted_val = prev.get("accepted")
            if accepted_val is None:
                accepted_val = False  # 执行教师修订 ⇒ 学生草案未被原样接受
        out = record_feedback(target_pid, accepted=accepted_val,
                              verified=verified, note=note)
        _remember_feedback_state(
            target_pid, rec.get("task") or {},
            accepted_val if accepted_val is not None else prev.get("accepted"),
            prev.get("teacher_plan"),
            extra={"auto_complete": {"exec_plan_id": plan_id, "verified": verified}})
        return {"captured": True, "proposal_id": target_pid,
                "matched": "draft" if is_draft else "teacher_plan",
                "verified": verified, "reward": out.get("reward"),
                "arm": out.get("arm"), "recorded": out.get("recorded")}
    except Exception as e:
        return {"captured": False, "error": str(e)}


def _router_hint(task: dict) -> dict[str, Any]:
    """级联路由建议：student_first vs teacher_direct（LinUCB + 探索加权）。"""
    try:
        from . import route_learner
        return route_learner.cascade_select(task)
    except Exception as e:
        return {"arm": "student_first", "method": "fallback", "error": str(e)}


# ---------------------------------------------------------------------------
# 反馈 schema v2（方法论来源：Hua & Artzi, arXiv:2612.45373 adaptive cascade）
#
# 奖励表（τ 语义 = 跳过教师时出错概率上界；默认 0.5 → 有用教师调用 = +1.0）：
#   student_first（学生提案被原样接受）：
#     verified=True  → +1.0          （真值增强：论文此臂恒 0，我们能回读验证）
#     verified=False → -1.0          （自主失败，已观察——教师本该被调）
#     verified=None  →  0.0          （不可观察，不探索不奖励）
#   teacher_direct（教师被调用修订）：
#     agr=True  （教师产出与学生一致=多余调用） → -1.0
#     agr=False & verified=False（教师产出回读失败） → -1.0
#     agr=False & 否则（有用调用） → +(1-τ)/τ
# agr 比对：plan 规范化哈希精确相等（封闭词表 IR 的免费 comparator，优于论文 NL 比对）。
# ---------------------------------------------------------------------------

CASCADE_TAU = 0.5


def _agr_of(teacher_plan: Any, proposal_id: str) -> bool | None:
    if teacher_plan is None:
        return None
    try:
        return plans.plan_id(plans.validate_ops(teacher_plan)) == proposal_id
    except Exception:
        return False  # 教师 plan 无法通过封闭词表验证 → 必然不同


def _reward_of(accepted: bool, agr: bool | None, verified: bool | None,
               tau: float) -> tuple[str, float]:
    arm = "student_first" if accepted else "teacher_direct"
    if accepted:
        if verified is True:
            return arm, 1.0
        if verified is False:
            return arm, -1.0
        return arm, 0.0
    if agr is True:
        return arm, -1.0           # 多余教师调用
    if verified is False:
        return arm, -1.0           # 教师产出回读失败
    return arm, (1.0 - tau) / tau  # 有用的教师调用（verified=None 乐观默认，同论文）


def record_feedback(proposal_id: str, accepted: bool | None = None,
                    teacher_plan: Any = None, verified: bool | None = None,
                    note: str = "", tau: float | None = None) -> dict[str, Any]:
    """云端确认结果回流（schema v2，两阶段：先决策后验证；向后兼容旧调用）。

    accepted/teacher_plan 在 propose 后的确认阶段提供；verified 在执行回读后
    可二次调用补充（自动从提案登记取回第一阶段状态合并计算最终奖励）。
    奖励同步喂给 cascade LinUCB（route_learner.cascade_update）。
    """
    if not proposal_id:
        raise ValueError("proposal_id required")
    prop = _load_proposal(proposal_id)
    # 幂等去重（EV-FBAUTO-1）：auto_complete 标记存在且本次调用不携带新信息
    # （无新 teacher_plan / accepted/verified 与已记录一致或为空）→ 不重复记账，
    # 防止服务端自动捕获与 agent 手动反馈双计奖励污染 LinUCB。
    ac = prop.get("auto_complete") or {}
    if ac.get("exec_plan_id") and teacher_plan is None \
            and (accepted is None or accepted == prop.get("accepted")) \
            and (verified is None or verified == ac.get("verified")):
        return {"recorded": False, "dedup": True, "proposal_id": proposal_id, **stats()}
    if accepted is None:
        accepted = prop.get("accepted")
    if accepted is None:
        raise ValueError("accepted required（首次反馈需显式 accepted=True/False）")
    if teacher_plan is None:
        teacher_plan = prop.get("teacher_plan")
    accepted = bool(accepted)
    task = prop.get("task") or {}
    agr = _agr_of(teacher_plan, proposal_id)
    t = CASCADE_TAU if tau is None else float(tau)
    arm, reward = _reward_of(accepted, agr, verified, t)
    # 缓存命中独立记账（EV-CACHE-1）：跳过前向的提案奖励不污染学生/教师臂统计，
    # 归入 ledger-only 臂 cache_hit（cascade_select 永不推荐，仅账本可观测）。
    via = prop.get("via")
    if via == "cache_skeleton":
        arm = "cache_hit"
    _remember_feedback_state(proposal_id, task, accepted, teacher_plan,
                             extra={"auto_complete": {**ac, **({"verified": verified}
                                          if verified is not None else {})}} if ac else None)
    rec = {"ts": round(time.time(), 3), "proposal_id": proposal_id, "arm": arm,
           "accepted": accepted, "agr": agr, "verified": verified, "via": via,
           "reward": round(reward, 4), "tau": t, "note": note}
    FEEDBACK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with FEEDBACK_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    router = {"ok": False, "error": "route_learner unavailable"}
    try:
        from . import route_learner
        router = route_learner.cascade_update(arm, reward, task)
    except Exception as e:
        router = {"ok": False, "error": str(e)}  # 路由器故障绝不阻塞业务回流
    # replay 回流（D2 ③）：有用的教师修订 / 真值验证通过的学生提案 → 训练 buffer
    replay_ret = None
    if accepted and verified is True and task:
        student_plan = _load_proposal(proposal_id).get("plan")
        if isinstance(student_plan, list) and student_plan:
            from . import replay
            replay_ret = replay.add(task, student_plan, source="student_verified")
    elif not accepted and teacher_plan and verified is not False and task:
        from . import replay
        replay_ret = replay.add(task, teacher_plan, source="teacher_revision")
    return {"recorded": True, "reward": rec["reward"], "agr": agr, "arm": arm,
            "verified": verified, "router": router, "replay": replay_ret, **stats()}


def stats() -> dict[str, Any]:
    """接受率 + 奖励账本统计（真指标；坏行容错；向后兼容旧 schema 行）。"""
    if not FEEDBACK_PATH.exists():
        return {"feedback_records": 0, "accepted": 0, "acceptance_rate": None}
    recs = []
    for line in FEEDBACK_PATH.read_text(encoding="utf-8").splitlines()[-2000:]:
        try:
            recs.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # 坏行容错
    n = len(recs)
    acc = sum(1 for r in recs if r.get("accepted"))
    rewards = [float(r["reward"]) for r in recs if isinstance(r.get("reward"), (int, float))]
    by_arm: dict[str, dict[str, Any]] = {}
    for r in recs:
        arm = r.get("arm")
        if not arm:
            continue  # 旧 schema 行无 arm 字段
        d = by_arm.setdefault(arm, {"n": 0, "rewards": [], "verified_true": 0,
                                    "verified_false": 0})
        d["n"] += 1
        if isinstance(r.get("reward"), (int, float)):
            d["rewards"].append(float(r["reward"]))
        if r.get("verified") is True:
            d["verified_true"] += 1
        elif r.get("verified") is False:
            d["verified_false"] += 1
    for d in by_arm.values():
        rs = d.pop("rewards")
        d["mean_reward"] = round(sum(rs) / len(rs), 4) if rs else None
    return {"feedback_records": n, "accepted": acc,
            "acceptance_rate": round(acc / n, 3) if n else None,
            "mean_reward": round(sum(rewards) / len(rewards), 4) if rewards else None,
            "by_arm": by_arm, "proposals_in_ledger": n}


def info() -> dict[str, Any]:
    """权重元信息（供 mw_brief / mw_plan_student(mode=info)）。"""
    try:
        rt = get_runtime()
    except FileNotFoundError as e:
        return {"loaded": False, "error": str(e)}
    return {"loaded": True, "params": int(sum(w.size for w in
             [rt.w_ih, rt.w_hh, rt.b_ih, rt.b_hh, rt.w_enc1, rt.b_enc1,
              rt.w_enc2, rt.b_enc2, rt.w_out, rt.b_out])),
            "val_exact_match": rt.meta.get("metrics", {}).get("val_exact_match"),
            "dec_tokens": len(rt.tok), "max_len": rt.max_len,
            "npz": rt.meta.get("npz"), "feedback": stats(),
            "plan_cache": plan_cache.stats(), "propose_backend": propose_backend()}
