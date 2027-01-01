---
name: version_rebase_offline
tier: T3-offline
trigger: 游戏版本更新后，绑定表/槽位/ZipCrypto 密码/锚点 RVA 可能漂移
tools: [mw_brief]   # 离线为主，不碰游戏进程
---

# 前置证据

- 游戏已更新（版本号变化 / `mw_brief.bridge.version` 与台账基线不一致）。
- 先读 `docs/high_value_knowledge.md`（未公开资产总册）与 `docs/version_rebase_playbook.md`，避免重挖。

# 步骤

```bash
# 1) 一键离线重算体检（系统 python，有 capstone；只读，不改游戏）
python tools/version_rebase.py rebase
#    → runtime/version_rebase_report.json：verdict / 锚点命中 / 密码真解密验证 / 绑定 diff

# 2) 核对无误后才写回
python tools/version_rebase.py rebase --apply --update-manifest

# 3) 刷新工具索引与契约
python tools/build_capability_index.py
```

# verdict 处置表

| verdict | 处置 |
|---|---|
| `no_module_change` | 冒烟测试后直接恢复作业 |
| `auto_rebase_ready_review_and_smoke_test` | 人工 review 报告 → 7 步只读冒烟测试 |
| `manual_attention_required` | 按 playbook §4 字符串 xref 手工重锚（如 "body.omod"、"setBlockEx"），绝不盲猜 |

# 验证判据

- 密码 `verified=true`（真解密官方 .uasset 自证）；绑定 0 意外增减；11 锚点全部原址或唯一重定位。
- 7 步只读冒烟测试全绿（playbook §8）。

# 回滚

- `--update-manifest` 之前一切只读；写回后异常可 `git checkout runtime/version_manifest.json` 恢复基线。

# next

- 桥需要重编时按 playbook §6 clang++ 命令；槽位漂移按 §5 用 vtable_disasm.py 重核。
