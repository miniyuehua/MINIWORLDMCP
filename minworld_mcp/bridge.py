"""File-based command bridge between MCP Server (Windows) and in-game Lua bridge."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from .config import get_channel_token, get_config

BEACON_FILE = "mw_mcp_beacon.json"
INDEX_FILE = "cmd_index.json"
PRUNE_DIRS = {"m0", "http", "mods", ".git", ".venv", "venv", "Cache", "GPUCache", "DawnCache", "node_modules", "__pycache__"}

BEACON_FRESH_SEC = 12.0      # status 判定“在线”的新鲜度阈值
BEACON_STALE_SEC = 25.0      # 心跳超过该秒数才判定桥离线（beacon 约 2.5s 一次，容忍 ~10 次卡顿）
STALE_GRACE_SEC = 4.0        # 等待指令开始后的宽限期，避免短指令误判
SCAN_BUDGET_SEC = 1.5        # discover_channels 全盘式扫描的时间预算
SCAN_MAX_DIRS = 2000         # discover_channels 最多检查的目录数
CMD_INDEX_TTL_SEC = 600.0    # cmd_index 中待执行指令的有效期（更早的视为陈旧并剔除）


class BridgeError(RuntimeError):
    pass


class BridgeOfflineError(BridgeError):
    pass


class BridgeTimeoutError(BridgeError):
    """指令等待超时：游戏端可能已经执行、部分执行或完全未执行（outcome=unknown）。"""
    pass


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    unique = f"{os.getpid()}.{threading.get_ident()}.{time.monotonic_ns() % 10_000_000}"
    tmp = path.with_name(path.name + f".{unique}.tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        for attempt in range(30):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                # Lua 侧可能恰好正在 io.open 读取目标文件，短暂重试
                time.sleep(0.01)
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


class FileBridge:
    def __init__(self, bridge_dir: str | Path | None = None, token: str | None = None, timeout: float | None = None):
        cfg = get_config()
        self.bridge_dir = Path(bridge_dir or cfg["bridge_dir"]).resolve()
        self.bridge_dir.mkdir(parents=True, exist_ok=True)
        self.token = token or get_channel_token()
        self.timeout = float(timeout if timeout is not None else cfg.get("command_timeout", 30.0))
        self._cached_dirs: list[Path] = []

    def _candidate_roots(self) -> list[Path]:
        cfg = get_config()
        roots = [self.bridge_dir, Path(cfg["game_data_dir"]), Path(cfg["game_install_dir"])]
        public = Path(os.environ.get("PUBLIC", r"C:\Users\Public"))
        roots.extend([public, Path(os.environ.get("TEMP", str(Path.home())))] )
        out, seen = [], set()
        for r in roots:
            key = str(r).lower()
            if key not in seen:
                seen.add(key)
                out.append(r)
        return out

    def discover_channels(self, max_depth: int = 8) -> list[Path]:
        """Locate directories containing a fresh mw_mcp_beacon.json written by Lua."""
        found: list[Path] = []
        checked: set[str] = set()

        def check_dir(d: Path) -> None:
            key = str(d).lower()
            if key in checked:
                return
            checked.add(key)
            bp = d / BEACON_FILE
            if not bp.is_file():
                return
            try:
                age = time.time() - bp.stat().st_mtime
                if age > BEACON_STALE_SEC:
                    return
                data = json.loads(bp.read_text(encoding="utf-8"))
                if data.get("token") == self.token:
                    found.append(d.resolve())
            except Exception:
                return

        # 快速路径：默认目录与已缓存目录
        for d in [self.bridge_dir, *self._cached_dirs]:
            check_dir(d)

        # 深度受限搜索沙盒重定向目录（带时间与目录数预算，避免全盘扫描拖慢工具调用）
        if not found:
            deadline = time.monotonic() + SCAN_BUDGET_SEC
            visited = 0
            stop = False
            for root in self._candidate_roots():
                if stop or not root.exists():
                    continue
                try:
                    for cur, dirs, _files in os.walk(root):
                        visited += 1
                        if visited > SCAN_MAX_DIRS or time.monotonic() > deadline:
                            stop = True
                            break
                        depth = len(Path(cur).relative_to(root).parts)
                        dirs[:] = [d for d in dirs if d not in PRUNE_DIRS and not d.startswith(".")]
                        if depth >= max_depth:
                            dirs[:] = []
                        check_dir(Path(cur))
                        if found:
                            stop = True
                            break
                except Exception:
                    continue

        # 去重并保持顺序
        uniq: list[Path] = []
        seen = set()
        for d in found:
            if str(d).lower() not in seen:
                seen.add(str(d).lower())
                uniq.append(d)
        self._cached_dirs = uniq
        return uniq

    def status(self) -> dict[str, Any]:
        dirs = self.discover_channels()
        beacons = []
        for d in dirs:
            try:
                b = json.loads((d / BEACON_FILE).read_text(encoding="utf-8"))
                b["beacon_dir"] = str(d)
                b["beacon_age_sec"] = round(time.time() - (d / BEACON_FILE).stat().st_mtime, 2)
                beacons.append(b)
            except Exception as e:
                beacons.append({"beacon_dir": str(d), "error": str(e)})
        fresh = [b for b in beacons if b.get("beacon_age_sec", 999) < BEACON_FRESH_SEC]
        return {
            "online": len(fresh) > 0,
            "bridge_dir": str(self.bridge_dir),
            "channels": beacons,
            "hint": None if fresh else "桥未在线：请先调用 mw_bridge_get_script 获取 Lua 脚本（已自动复制剪贴板），粘贴进 UGC3.0 地图的世界节点脚本并运行地图。",
        }

    def _write_index(self, d: Path, pending_files: list[str]) -> None:
        payload = {"files": sorted(set(pending_files)), "ts": time.time()}
        _atomic_write_text(d / INDEX_FILE, json.dumps(payload, ensure_ascii=False))

    def _cleanup_stale_index(self, d: Path) -> list[str]:
        idx_path = d / INDEX_FILE
        names: list[str] = []
        if idx_path.exists():
            try:
                data = json.loads(idx_path.read_text(encoding="utf-8"))
                for f in data.get("files", []):
                    if not (isinstance(f, str) and f.startswith("cmd_") and f.endswith(".json")):
                        continue
                    cid = f[4:-5]
                    res_p = d / f"res_{cid}.json"
                    cmd_p = d / f
                    # 已有结果的或超过有效期的陈旧指令从索引剔除
                    if res_p.exists():
                        continue
                    if cmd_p.exists() and (time.time() - cmd_p.stat().st_mtime) < CMD_INDEX_TTL_SEC:
                        names.append(f)
            except Exception:
                pass
        return names

    def call(self, action: str, params: dict[str, Any] | None = None, timeout: float | None = None) -> Any:
        dirs = self.discover_channels()
        if not dirs:
            raise BridgeOfflineError(
                "Lua 桥当前未在线（未找到新鲜的 mw_mcp_beacon.json）。"
                "请先调用 mw_bridge_get_script(auto_copy=true)，将剪贴板脚本粘贴到 UGC3.0 地图的‘世界节点脚本’并运行地图。"
            )
        timeout = float(timeout if timeout is not None else self.timeout)
        cmd_id = f"{int(time.time() * 1000)}_{os.getpid() % 10000}_{int(time.monotonic() * 1000) % 1000}"
        fname = f"cmd_{cmd_id}.json"
        payload = {
            "id": cmd_id, "action": action, "params": params or {},
            "deadline_ms": int((time.time() + timeout) * 1000),
        }

        # 指令写入全部活跃通道目录（Lua 端 state.processed 保证即使重复也只会执行一次；
        # 但为避免跨目录重复执行，优先只写到第一个有活跃 beacon 的目录）
        target_dir = dirs[0]
        pending = self._cleanup_stale_index(target_dir)
        _atomic_write_text(target_dir / fname, json.dumps(payload, ensure_ascii=False))
        pending.append(fname)
        self._write_index(target_dir, pending)

        res_path = target_dir / f"res_{cmd_id}.json"
        beacon_path = target_dir / BEACON_FILE
        deadline = time.monotonic() + timeout
        try:
            while time.monotonic() < deadline:
                if res_path.exists():
                    try:
                        data = json.loads(res_path.read_text(encoding="utf-8"))
                        if data.get("done") is True and str(data.get("id")) == str(cmd_id):
                            return data.get("result")
                    except (json.JSONDecodeError, UnicodeDecodeError, OSError):
                        # 文件正在写入或暂时被占用，下一轮再读
                        pass
                # 心跳存活联动：beacon 每 10 tick（默认约 2.5s）刷新一次；连续 BEACON_STALE_SEC 未刷新视为桥已离线，
                # 提前失败（最多能节省一半以上的无效超时等待），同时避免误伤单次几秒内的正常长调用。
                try:
                    age = time.time() - beacon_path.stat().st_mtime
                    if age > BEACON_STALE_SEC and time.monotonic() - (deadline - timeout) > STALE_GRACE_SEC:
                        raise BridgeOfflineError(
                            f"指令 {action} 等待期间 Lua 桥心跳已停止刷新（beacon 已 {age:.1f}s 未更新），脚本或地图可能已停止运行"
                        )
                except OSError:
                    pass
                time.sleep(0.08)
            raise BridgeTimeoutError(f"指令 {action} 在 {timeout:.1f}s 内未收到 Lua 桥响应（游戏可能已执行该指令，重试前请先查询状态避免重复操作）")
        finally:
            # 清理指令，防止超时后游戏恢复突然执行过期指令
            for f in list(pending):
                if f == fname:
                    pending.remove(f)
            self._write_index(target_dir, pending)
            for p in (target_dir / fname, res_path):
                try:
                    if p.exists():
                        p.unlink()
                except OSError:
                    pass

    def copy_lua_to_clipboard(self) -> str:
        from .config import get_lua_script
        from .winops import set_clipboard_text

        script = get_lua_script()
        set_clipboard_text(script)
        return script
