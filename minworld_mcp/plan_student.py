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
import time
from pathlib import Path
from typing import Any

import numpy as np

from . import plans

REPO = Path(__file__).resolve().parents[1]
TRAIN_DIR = REPO / "runtime" / "training"
NPZ_PATH = TRAIN_DIR / "plan_student.npz"
META_PATH = TRAIN_DIR / "student_vocab.json"
FEEDBACK_PATH = REPO / "runtime" / "student_feedback.jsonl"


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


def get_runtime() -> _StudentRuntime:
    global _RUNTIME
    if _RUNTIME is None:
        _RUNTIME = _StudentRuntime()
    return _RUNTIME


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
    }
    if oid not in table:
        raise ValueError(f"组合引擎不认识 id 字面量 {oid!r}（封闭词表拒绝）")
    return table[oid]
DIMS_OF = {
    "wall": "wall_dims", "platform": ["dx", 1, "dz"], "floor": ["dx", 1, "dz"],
    "roof": ["dx", 1, "dz"], "wall_n": ["dx", "dy", 1], "wall_s": ["dx", "dy", 1],
    "wall_w": [1, "dy", "dz"], "wall_e": [1, "dy", "dz"],
    "cleanup": ["dx", "dy", "dz"], "pillar": [1, "height", 1],
}
# wall 的 dims 排布由 axis 决定（x → [length,height,thickness]，z → 翻转）
VERIFY_RATE = {"wall": 0.02, "platform": 0.01, "shell_box": 0.005,
               "pillar_row": 0.01, "cleanup_region": 0.01}


def _wall_dims(p: dict) -> list[int]:
    if p.get("axis") == "x":
        return [p["length"], p["height"], p["thickness"]]
    return [p["thickness"], p["height"], p["length"]]


def _bbox(fills: list[dict]) -> tuple[list[int], list[int]]:
    lo = [min(f["origin"][i] for f in fills) for i in range(3)]
    hi = [max(f["origin"][i] + f["dims"][i] - 1 for f in fills) for i in range(3)]
    return lo, [hi[i] - lo[i] + 1 for i in range(3)]


def compose_plan(task: dict, skeleton: list[dict]) -> list[dict]:
    """骨架 → 完整 Plan IR。任何无法填的槽位 loudly 报错（封闭词表强制）。"""
    ttype, p = task["task"], dict(task.get("params", {}))
    out: list[dict] = []
    fills: list[dict] = []
    pillar_i = 0
    for node in skeleton:
        op, oid = node["op"], node["id"]
        spec: dict[str, Any] = {"op": op}
        if op in ("block_fill", "block_write"):
            if op == "block_fill" and oid is None:
                raise ValueError(f"组合引擎无法填槽：{op} 缺 id 字面量（骨架不完整）")
            if oid == "pillar":
                origin = [p["origin"][0] + pillar_i * p["gap"], p["origin"][1], p["origin"][2]]
                pillar_i += 1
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
                dims = [p["gap"] * p["count"], p["height"], 1]  # 数据集金标语义
            spec.update(origin=lo, dims=dims,
                        expect_blockid=int(fills[0].get("blockid", 0)),
                        sample_rate=VERIFY_RATE.get(ttype, 0.02))
        elif op == "scene_commit":
            spec["name"] = f"{ttype}_{hash((ttype, json.dumps(p, sort_keys=True))) % 1000:03d}"
        elif op == "model_import":
            spec["path"] = p.get("path", "<待填>")
        elif op == "lua":
            spec["code"] = p.get("code", "<待填>")
        else:  # 封闭词表之外——不可能从解码产生，防御性 loudly
            raise ValueError(f"未知 op {op!r}（封闭词表拒绝）")
        out.append(spec)
    return out


def propose(task: dict) -> dict[str, Any]:
    """学生提案：任务描述符 → 骨架 → 完整 Plan IR → validate + dry_run。"""
    rt = get_runtime()
    skeleton = rt.tokens_to_skeleton(rt.greedy_decode(task))
    if not skeleton:
        raise ValueError("学生解码为空骨架（任务描述符超出训练分布？）")
    plan = compose_plan(task, skeleton)
    validated = plans.validate_ops(plan)      # 结构 loudly 验证
    cost = plans.dry_run(validated)           # 成本估算，绝不执行
    pid = plans.plan_id(validated)
    return {"proposal_id": pid, "via": "distilled_student", "task": task,
            "plan": validated, "dry_run": cost,
            "gate": "execution_requires_mw_plan_confirm"}


def record_feedback(proposal_id: str, accepted: bool, note: str = "") -> dict[str, Any]:
    """云端确认结果回流（被接受的提案 → 下一轮训练数据）。"""
    FEEDBACK_PATH.parent.mkdir(parents=True, exist_ok=True)
    rec = {"ts": time.time(), "proposal_id": proposal_id, "accepted": bool(accepted),
           "note": note}
    with FEEDBACK_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return stats()


def stats() -> dict[str, Any]:
    """提案接受率账本统计（真指标）。"""
    if not FEEDBACK_PATH.exists():
        return {"feedback_records": 0, "accepted": 0, "acceptance_rate": None}
    recs = []
    for line in FEEDBACK_PATH.read_text(encoding="utf-8").splitlines():
        try:
            recs.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # 坏行容错
    n = len(recs)
    acc = sum(1 for r in recs if r.get("accepted"))
    return {"feedback_records": n, "accepted": acc,
            "acceptance_rate": round(acc / n, 3) if n else None,
            "proposals_in_ledger": n}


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
            "npz": rt.meta.get("npz"), "feedback": stats()}
