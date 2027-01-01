"""D1 训练脚本：seq2seq plan 提案者（学生网络）。

蒸馏管线第二步。输入 = 结构化任务描述符（零自然语言，固定维度特征向量），
输出 = 封闭 op 词表序列（骨架 + 参数键 + id 字面量）。数值槽位由
minworld_mcp/plan_student.py 的确定性组合引擎填入——网络不生成原始数值。

三铁律落实：
1. API 事实不进权重（在 plans.py OP_SPECS 注册表，version_rebase 跟随）
2. 网络只产 op 骨架；数值由 plan_student.compose_plan 确定性填槽
3. 封闭词表强制（未知 token 无法被生成；服务层 loudly 拒绝未知结构）

用法（在有 torch+CUDA 的训练 venv 中，如本机 ai_pytorch 环境）：
  python tools/train_plan_proposer.py

输出：
- runtime/training/plan_student.npz     numpy 前向权重（服务侧不 import torch）
- runtime/training/student_vocab.json   解码词表 + 输入特征 spec + 训练指标
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[1]
TRAIN_DIR = REPO / "runtime" / "training"
DS_PATH = TRAIN_DIR / "plans_dataset.jsonl"
VOCAB_PATH = TRAIN_DIR / "vocab.json"
NPZ_PATH = TRAIN_DIR / "plan_student.npz"
META_PATH = TRAIN_DIR / "student_vocab.json"

try:
    import torch
    import torch.nn as nn
except ImportError as e:  # pragma: no cover
    sys.exit("需要 torch 训练环境（本机 ai_pytorch venv，含 torch+CUDA）: " + str(e))

# ---------------------------------------------------------------- 词表

DEC_SPECIAL = ["<pad>", "<bos>", "<eos>"]
DEC_OPS = ["block_fill", "block_write", "verify_blocks", "model_import", "lua", "scene_commit"]
DEC_ARGS = ["origin", "dims", "blockid", "id", "expect_blockid", "sample_rate", "name"]
DEC_IDS = ["wall", "platform", "floor", "roof", "wall_n", "wall_s", "wall_w", "wall_e",
           "cleanup", "pillar", "box", "tower", "step"]
DEC_TOKENS = DEC_SPECIAL + DEC_OPS + DEC_ARGS + DEC_IDS
TOK2ID = {t: i for i, t in enumerate(DEC_TOKENS)}
PAD, BOS, EOS = 0, 1, 2
MAX_LEN = 56  # pillar_row count=8 金标需 ~54 token；44 会截断且截断对截断的 eval 是假阳性

_truncation_seen = 0

# 任务类型 one-hot 与参数键（与 vocab.json 对齐）
TASK_TYPES = ["wall", "platform", "shell_box", "pillar_row", "cleanup_region",
              "box_fill", "tower", "stair_row"]
PARAM_KEYS = ["axis", "blockid", "count", "dx", "dy", "dz", "gap", "height",
              "length", "origin", "thickness"]
# 数值归一化上限（覆盖数据集参数网格）
NORM_MAX = {"origin": [500.0, 60.0, 500.0], "count": 8.0, "dx": 64.0, "dy": 12.0,
            "dz": 64.0, "gap": 10.0, "height": 12.0, "length": 64.0, "thickness": 2.0}
BLOCKIDS = [0, 112, 410, 605]
AXES = ["x", "z"]

INPUT_DIM = len(TASK_TYPES) + len(PARAM_KEYS) + 3 + 2 + len(BLOCKIDS) + 7
# = 8 + 11 + 3(origin) + 2(axis) + 4(blockid onehot) + 7(count/dx/dy/dz/gap/height/length/thickness 中 7 个标量)


def encode_input(task: dict) -> np.ndarray:
    """结构化任务描述符 → 固定维度特征向量（零自然语言）。"""
    ttype, params = task["task"], task["params"]
    v = [0.0] * INPUT_DIM
    i = 0
    v[TASK_TYPES.index(ttype)] = 1.0
    i = len(TASK_TYPES)
    for k in PARAM_KEYS:  # presence mask
        if k in params:
            v[i + PARAM_KEYS.index(k)] = 1.0
    i += len(PARAM_KEYS)
    if "origin" in params:
        ox, oy, oz = params["origin"]
        v[i], v[i + 1], v[i + 2] = ox / 500.0, oy / 60.0, oz / 500.0
    i += 3
    if params.get("axis") in AXES:
        v[i + AXES.index(params["axis"])] = 1.0
    i += 2
    if "blockid" in params:
        v[i + BLOCKIDS.index(int(params["blockid"]))] = 1.0
    i += len(BLOCKIDS)
    for k in ["count", "dx", "dy", "dz", "gap", "height", "length"]:
        if k in params:
            v[i] = float(params[k]) / NORM_MAX[k]
        i += 1
    return np.asarray(v, dtype=np.float32)


def plan_to_tokens(plan: list[dict]) -> list[int]:
    """金标 plan → 解码器 token 序列（骨架 + 参数键 + id 字面量）。截断即数据错误，loudly 告警。"""
    global _truncation_seen
    ids = [BOS]
    for op in plan:
        ids.append(TOK2ID[op["op"]])
        for key in DEC_ARGS:
            if key not in op:
                continue
            ids.append(TOK2ID[key])
            if key == "id":
                val = op["id"]
                if val.startswith(("pillar", "step")):
                    val = val.rstrip("0123456789")  # pillar{i}/step{i} → 单一 token，按序还原
                ids.append(TOK2ID[val])
    ids.append(EOS)
    if len(ids) > MAX_LEN:
        _truncation_seen += 1
        if _truncation_seen <= 3:
            print(f"WARNING: 金标序列 {len(ids)} > MAX_LEN {MAX_LEN}，已截断（数据集/词表需扩容）",
                  file=sys.stderr)
    return ids[:MAX_LEN - 1] + [EOS]  # 硬截断保护


# ---------------------------------------------------------------- 模型

HID, EMB = 128, 256


class Student(nn.Module):
    """MLP 编码器（任务描述符→h0）+ GRU 解码器（token 级自回归）。约 30 万参数。"""

    def __init__(self) -> None:
        super().__init__()
        self.emb = nn.Embedding(len(DEC_TOKENS), HID)
        self.enc = nn.Sequential(nn.Linear(INPUT_DIM, HID), nn.Tanh(), nn.Linear(HID, EMB))
        self.gru = nn.GRU(HID, EMB, batch_first=True)
        self.out = nn.Linear(EMB, len(DEC_TOKENS))

    def forward(self, x, tgt_in):
        h0 = self.enc(x).unsqueeze(0)
        e = self.emb(tgt_in)
        out, _ = self.gru(e, h0.contiguous())
        return self.out(out)


@torch.no_grad()
def greedy_decode(model, x) -> list[int]:
    """贪心解码一个样本。"""
    h = model.enc(x.unsqueeze(0)).unsqueeze(0).contiguous()
    cur = torch.tensor([[BOS]], device=x.device)
    ids = []
    for _ in range(MAX_LEN):
        e = model.emb(cur)
        o, h = model.gru(e, h)
        nxt = int(model.out(o[0, -1]).argmax())
        if nxt == EOS:
            break
        if nxt not in (PAD, BOS):
            ids.append(nxt)
        cur = torch.tensor([[nxt]], device=x.device)
    return ids


def tokens_to_plan_preview(ids: list[int]) -> list[dict]:
    """token 序列 → 骨架（仅用于 eval 对齐检查）。"""
    ops, cur = [], None
    for t in ids:
        tok = DEC_TOKENS[t]
        if tok in DEC_OPS:
            cur = {"op": tok, "args": []}
            ops.append(cur)
        elif cur is not None:
            if tok in DEC_ARGS:
                cur["args"].append(tok)
            elif tok in DEC_IDS and "id" in cur["args"]:
                cur["id"] = tok
    return ops


# ---------------------------------------------------------------- 训练

def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(description="D1 蒸馏学生训练（--replay 混合回流样本）")
    ap.add_argument("--replay", action="store_true",
                    help="混合 runtime/training/replay_buffer.jsonl 回流样本（D2 ③ 缓冲触发重训）")
    ap.add_argument("--replay-ratio", type=float, default=0.5,
                    help="replay:base 混合比例上限（防遗忘回放，默认 0.5）")
    args = ap.parse_args()

    device = "cuda" if torch.cuda.is_available() else "cpu"
    samples = [json.loads(l) for l in DS_PATH.read_text(encoding="utf-8").splitlines() if l.strip()]
    train = [s for s in samples if s["split"] == "train"]
    val = [s for s in samples if s["split"] == "val"]
    n_base = len(train)
    if args.replay:
        rp = TRAIN_DIR / "replay_buffer.jsonl"
        replay_samples = []
        if rp.exists():
            for line in rp.read_text(encoding="utf-8").splitlines():
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec.get("task"), dict) and isinstance(rec.get("plan"), list):
                    replay_samples.append({"task": rec["task"], "plan": rec["plan"],
                                           "split": "train", "replay": True})
        # 混合比例：replay 至多占 base 的 ratio 份（防遗忘回放；不足则全量并入）
        cap = max(1, int(n_base * args.replay_ratio))
        if len(replay_samples) > cap:
            rng0 = np.random.default_rng(20270103)
            pick = rng0.choice(len(replay_samples), size=cap, replace=False)
            replay_samples = [replay_samples[i] for i in sorted(pick)]
        train = train + replay_samples
        print(f"replay: +{len(replay_samples)} (buffer cap={cap}, ratio={args.replay_ratio})")
    print(f"device={device}  train={len(train)}(base={n_base}) val={len(val)}  tokens={len(DEC_TOKENS)}")

    model = Student().to(device)
    n_params = sum(p.numel() for p in model.parameters())
    print(f"params={n_params}")

    X = torch.tensor(np.stack([encode_input(s["task"]) for s in train]), device=device)
    Y = [plan_to_tokens(s["plan"]) for s in train]

    opt = torch.optim.Adam(model.parameters(), lr=1e-3)
    lossf = nn.CrossEntropyLoss(ignore_index=PAD)
    rng = np.random.default_rng(20270102)
    best_val, best_state, t0 = 0.0, None, time.time()
    EPOCHS = 400

    for ep in range(1, EPOCHS + 1):
        model.train()
        perm = rng.permutation(len(train))
        ep_loss = 0.0
        for i in range(0, len(perm), 32):
            idx = perm[i:i + 32]
            xb = X[idx]
            seqs = [Y[j] for j in idx]
            L = max(len(s) for s in seqs)
            tgt = torch.full((len(idx), L), PAD, dtype=torch.long, device=device)
            for r, s in enumerate(seqs):
                tgt[r, :len(s)] = torch.tensor(s)
            tgt_in = tgt[:, :-1]
            tgt_out = tgt[:, 1:]
            logits = model(xb, tgt_in)
            loss = lossf(logits.reshape(-1, len(DEC_TOKENS)), tgt_out.reshape(-1))
            opt.zero_grad()
            loss.backward()
            opt.step()
            ep_loss += float(loss) * len(idx)
        ep_loss /= len(perm)

        if ep % 40 == 0 or ep == 1:
            model.eval()
            hit = sum(
                tokens_to_plan_preview(greedy_decode(
                    model, torch.tensor(encode_input(s["task"]), device=device)))
                == tokens_to_plan_preview(plan_to_tokens(s["plan"]))
                for s in val
            )
            acc = hit / len(val)
            print(f"ep {ep:4d}  loss {ep_loss:.4f}  val_exact {acc:.3f}")
            if acc >= best_val:
                best_val, best_state = acc, {k: v.detach().cpu().numpy() for k, v in model.state_dict().items()}

    if best_state is None:  # 极端保护
        best_state = {k: v.detach().cpu().numpy() for k, v in model.state_dict().items()}

    NPZ_PATH.parent.mkdir(parents=True, exist_ok=True)
    np.savez(NPZ_PATH, **best_state)
    meta = {
        "dec_tokens": DEC_TOKENS,
        "special": {"pad": PAD, "bos": BOS, "eos": EOS},
        "dec_ops": DEC_OPS, "dec_args": DEC_ARGS, "dec_ids": DEC_IDS,
        "task_types": TASK_TYPES, "param_keys": PARAM_KEYS,
        "axes": AXES, "blockids_onehot": BLOCKIDS,
        "norm_max": {k: v for k, v in NORM_MAX.items() if k != "origin"},
        "dims": {"input": INPUT_DIM, "hid": HID, "emb": EMB},
        "max_len": MAX_LEN,
        "metrics": {"val_exact_match": best_val, "epochs": EPOCHS,
                    "params": int(n_params), "train_n": len(train), "val_n": len(val)},
        "npz": str(NPZ_PATH.relative_to(REPO)),
    }
    META_PATH.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"saved {NPZ_PATH}  val_exact_match={best_val:.3f}  ({time.time()-t0:.1f}s)")
    print(f"saved {META_PATH}")


if __name__ == "__main__":
    main()
