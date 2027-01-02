"""Route C pure-API local model import & mount (zero FGUI / file dialog / cloud upload / audit).

Verified pipeline (docs/function_links_registry.md §6.2–6.3, runtime/route_c_stage4_obj_zip_test.json):
  1. Offline normalization of `.obj` (or `.glb` via model_tools.glb_to_obj_and_png) to official
     OBJ package layout: zip root `body.obj` (object/material `body`) + `body.png`.
  2. `UGCMapResourceImport:PrepareImportTask(2)` via `UGCClassList.UGCMapResourceImport.instance()`
     (NOTE: `_G.UGCMapResourceImport` is a boolean feature flag — never index it).
  3. Plain staging zip written to `<stdio_root>/<task.zipDir>/<task.fileName>` (one task at a time,
     because `EncryptFile`/`ZipAssets` cleans `<dir>temp/`).
  4. `mrm:EncryptFile(logicId, dir, fileName, true, 2, name, desc, nil, nil, 1)` -> ZipCrypto-encrypted
     `.uasset` (password `M1N1w;,UGC_aSS5t`, verified offline with Python zipfile `pwd=`).
  5. `curMap:AddNewResource(logicId, 2, {..., fileType=file_type, needUpload=false, serverId=""}, cb)`
     + `curMap:Save()` -> local-only resource (`serverId=""`, never touches `UploadFile`/`UploadFileV3`).
  6. Model string `UGCObj_<logicId>` mounts directly — real geometry verified via the underlying
     Model component `cmp` (`IsLoadModelFinished`/`GetSubmeshNum`/`GetMaterialCount`), never by
     trusting `SetModel` return value alone. Negative control for nonexistent id falls back to
     default mesh (submesh=3); broken `.mesh` zip gives submesh=0.

All Lua snippets run on the native bridge UI-thread Lua state and return `JSON:encode(...)` strings
(`JSON:encode` MUST be called with colon method syntax). No FGUI clicks, no Win32 dialogs, no clipboard.
"""
from __future__ import annotations

import json
import re
import time
import zipfile
from pathlib import Path
from typing import Any

from .config import RUNTIME_DIR, get_config
from .model_tools import _parse_obj_with_texture, glb_to_obj_and_png
from . import asset_registry, native_bridge as nb

# ZipCrypto password constructed in libSandboxGame.dll sub_0x2e4cf70 (verified offline + runtime).
ZIPCRYPTO_PASSWORD = b"M1N1w;,UGC_aSS5t"
UGC_ASSET_TYPE_OBJ = 2


def stdio_root() -> Path:
    """Root directory used by game stdio relative paths ('data/...' lives directly under it)."""
    gd = Path(get_config()["game_data_dir"])
    # game_data_dir defaults to %APPDATA%/miniworddata112/data
    if gd.name.lower() == "data":
        return gd.parent
    if (gd / "data").is_dir():
        return gd
    return gd


def build_body_obj_bytes(obj_path: Path) -> bytes:
    """Normalize an OBJ file to the exact proven official `body.obj` layout (o body + usemtl body)."""
    raw = obj_path.read_text(encoding="utf-8", errors="ignore")
    body_lines: list[str] = []
    usemtl_inserted = False
    header_written = False
    for ln in raw.splitlines():
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        low = s.lower()
        if low.startswith("mtllib") or low.startswith("usemtl") or low.startswith("o ") or low.startswith("g "):
            continue
        if low.startswith("f ") or low.startswith("f\t"):
            if not header_written:
                body_lines.append("o body")
                header_written = True
            if not usemtl_inserted:
                body_lines.append("usemtl body")
                usemtl_inserted = True
        body_lines.append(ln)
    if not header_written:
        body_lines.append("o body")
    if not usemtl_inserted:
        body_lines.append("usemtl body")
    return ("\n".join(body_lines) + "\n").encode("utf-8")


def write_staging_zip(obj_bytes: bytes, png_path: Path, zip_path: Path) -> dict[str, Any]:
    """Write plain (unencrypted) staging zip containing body.obj and body.png at zip root."""
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("body.obj", obj_bytes)
        z.write(str(png_path), "body.png")
    return {"path": str(zip_path), "size": zip_path.stat().st_size, "names": ["body.obj", "body.png"]}


def inspect_encrypted_uasset(uasset_path: str | Path, password: bytes = ZIPCRYPTO_PASSWORD) -> dict[str, Any]:
    """Offline verify an encrypted .uasset using ZipCrypto password (entries + decrypted body.obj/desc.json)."""
    p = Path(uasset_path)
    if not p.exists():
        return {"ok": False, "error": f"uasset not found: {p}"}
    out: dict[str, Any] = {"ok": False, "path": str(p), "size": p.stat().st_size}
    with zipfile.ZipFile(p) as z:
        out["names"] = z.namelist()
        out["flag_bits"] = sorted({hex(i.flag_bits) for i in z.infolist()})
        if "desc.json" not in z.namelist() or not any(n.lower().endswith(".obj") for n in z.namelist()):
            out["error"] = "missing body .obj or desc.json in archive"
            return out
        out["desc_json"] = json.loads(z.read("desc.json", pwd=password).decode("utf-8"))
        obj_names = [n for n in z.namelist() if n.lower().endswith(".obj")]
        out["obj_size"] = len(z.read(obj_names[0], pwd=password))
        out["ok"] = out["obj_size"] > 0
    return out


def _lua_json(code: str, timeout_ms: int = 12000, http_timeout: float | None = None) -> Any:
    wrapped = (
        "local function __jenc(v)\n"
        "  local ok, s = pcall(function() return JSON:encode(v) end)\n"
        "  if ok and type(s) == 'string' then return s end\n"
        "  return '{\"bridge_ok\":false,\"error\":\"json encode failed\"}'\n"
        "end\n"
        "local ok, res = pcall(function()\n" + code + "\nend)\n"
        "if ok then return __jenc({bridge_ok=true, data=res}) else return __jenc({bridge_ok=false, error=tostring(res)}) end"
    )
    r = nb.lua(wrapped, timeout_ms=timeout_ms, http_timeout=http_timeout or max(6.0, timeout_ms / 1000.0 + 3.0))
    results = r.get("results") or []
    if not r.get("ok") or not results or not isinstance(results[0], str):
        raise RuntimeError(f"native bridge lua failed: {r.get('error') or r}")
    out = json.loads(results[0])
    if not out.get("bridge_ok"):
        raise RuntimeError(f"game Lua error: {out.get('error')}")
    return out.get("data")


def _check_bridge_ready() -> dict[str, Any]:
    st = nb.status() or {}
    br = st.get("bridge") or {}
    if not br.get("ok") or not br.get("lua_state") or not br.get("reachable"):
        raise RuntimeError(f"native bridge not ready: {br}")
    if br.get("lua_tid") and br.get("hwnd_tid") and br.get("lua_tid") != br.get("hwnd_tid"):
        raise RuntimeError(f"native bridge bound to non-UI window thread: lua_tid={br.get('lua_tid')} hwnd_tid={br.get('hwnd_tid')}")
    return br


_LUA_MODEL_HELPERS = r"""
local function findCmpOnObject(obj)
  if not obj then return nil end
  local okMC, mc = pcall(function() return obj:GetComponent('Model') end)
  if not okMC or mc == nil then return nil end
  if type(mc.SetModel) == 'function' then
    for i = 1, 8 do
      local okU, name, val = pcall(debug.getupvalue, mc.SetModel, i)
      if not okU or not name or name == '' then break end
      if name == 'cmp' and type(val) == 'table' then return val end
    end
  end
  return mc
end

local function modelStat(cmp)
  local function numOrNil(fn)
    local ok, v = pcall(fn)
    if ok and type(v) == 'number' then return v end
    return nil
  end
  local function boolOrNil(fn)
    local ok, v = pcall(fn)
    if ok and type(v) == 'boolean' then return v end
    return nil
  end
  local sub = numOrNil(function() return cmp:GetSubmeshNum() end)
  if sub == nil then
    local okA, a = pcall(function() return cmp:GetActor() end)
    if okA and a then
      local okS, smc = pcall(function() return a:SureModelComponent() end)
      if okS and smc then sub = numOrNil(function() return smc:GetSubmeshNum() end) end
    end
  end
  return {
    model = tostring(cmp:GetModel()),
    custom = boolOrNil(function() return cmp:GetCustomModel() end),
    finished = boolOrNil(function() return cmp:IsLoadModelFinished() end),
    submesh = sub,
    matcount = numOrNil(function() return cmp:GetMaterialCount() end),
  }
end

local function resolveTargetObj(targetSpec)
  local GO = package.loaded['luascript.ugc.framework.services.GameObjectService']
  assert(GO, 'GameObjectService not loaded')
  if targetSpec == 'host_player' or targetSpec == '' or targetSpec == nil then
    local uin = AccountManager:getUin()
    return GO:FindObject(uin), uin
  end
  local n = tonumber(targetSpec)
  assert(n, 'target must be host_player or numeric uin/objId: ' .. tostring(targetSpec))
  return GO:FindObject(n), n
end
"""


def import_obj_local(
    input_path: str,
    name: str = "",
    desc: str = "",
    file_type: int = 0,
    apply: bool = True,
    target: str = "host_player",
    restore_after: bool = False,
    texture_path: str = "",
    expected_submesh: int = 0,
    verify_timeout: float = 8.0,
    flip_z: bool = False,
    target_height: float | None = 2.0,
) -> dict[str, Any]:
    """Import `.obj` or `.glb` into current map's local OBJ library via Route C pure APIs and optionally mount.

    Zero FGUI clicks, zero system file dialogs, zero cloud upload, zero audit review.
    """
    t0 = time.monotonic()
    _check_bridge_ready()

    src = Path(input_path)
    if not src.exists():
        raise FileNotFoundError(str(src))
    ext = src.suffix.lower()
    if ext not in (".obj", ".glb"):
        raise ValueError(f"route C OBJ channel supports .obj / .glb, got {ext} (fbx/mesh intermediate not used)")
    if file_type not in (0, 50):
        # Both 0 and 50 verified live; allow other ints for research but document verified ones
        file_type = int(file_type)

    display_name = name.strip() or src.stem
    display_desc = desc.strip() or "Route C local API import"

    work_dir = RUNTIME_DIR / "route_c_build"
    work_dir.mkdir(parents=True, exist_ok=True)

    # 1. Offline normalization to body.obj + body.png
    if ext == ".glb":
        out_obj, out_png, _base, glb_stats = glb_to_obj_and_png(
            src, work_dir, target_height=target_height, ground_origin=True, flip_z=flip_z,
        )
        body_obj_bytes = build_body_obj_bytes(out_obj)
        tex_png = out_png
        offline_meta = {"converter": "model_tools.glb_to_obj_and_png", "stats": glb_stats}
    else:
        out_obj, out_png, _base = _parse_obj_with_texture(src, work_dir)
        body_obj_bytes = build_body_obj_bytes(out_obj)
        tex_png = Path(texture_path) if texture_path and Path(texture_path).exists() else out_png
        offline_meta = {"converter": "obj_direct_body_layout", "source_obj": str(out_obj)}

    # 2. Confirm in map edit context + PrepareImportTask(2) (atomic single-task cycle)
    task = _lua_json(
        """
local mrm = UGCGetInst('UGCMapResourceMgr')
assert(mrm and mrm:GetCurMap(), 'not in UGC map edit context (curMap is nil)')
local impCls = (type(UGCClassList) == 'table' and UGCClassList.UGCMapResourceImport)
            or (type(ClassList) == 'table' and ClassList.UGCMapResourceImport)
if type(impCls) ~= 'table' then
  for _, v in pairs(package.loaded) do
    if type(v) == 'table' and type(rawget(v, 'instance')) == 'function' and type(rawget(v, 'PrepareImportTask')) == 'function' then
      impCls = v; break
    end
  end
end
assert(type(impCls) == 'table', 'UGCMapResourceImport class table not found')
local inst = type(impCls.instance) == 'function' and impCls.instance() or impCls
local t = inst:PrepareImportTask(2)
assert(type(t) == 'table' and t.logicId and t.dir and t.fileName and t.zipDir, 'PrepareImportTask returned invalid task')
return {logicId=t.logicId, dir=t.dir, fileName=t.fileName, zipDir=t.zipDir, assetType=t.assetType}
"""
    )

    lid = task["logicId"]
    rel_uasset = task["dir"] + task["fileName"]
    sroot = stdio_root()
    staging_abs = sroot / Path(task["zipDir"] + task["fileName"])
    uasset_abs = sroot / Path(rel_uasset)
    os_full_uasset = str(uasset_abs).replace("\\", "/")

    # 3. Write staging zip -> EncryptFile -> offline decrypt verify
    staging_info = write_staging_zip(body_obj_bytes, tex_png, staging_abs)
    enc = _lua_json(f"""
local mrm = UGCGetInst('UGCMapResourceMgr')
local okE, outPath = mrm:EncryptFile({json.dumps(lid)}, {json.dumps(task["dir"])}, {json.dumps(task["fileName"])}, true, 2, {json.dumps(display_name, ensure_ascii=False)}, {json.dumps(display_desc, ensure_ascii=False)}, nil, nil, 1)
local ztype, _ = UgcAssetMgr:GetModelZipFileResType({json.dumps(os_full_uasset)}, true)
return {{okE=okE, outPath=tostring(outPath), zipType=ztype}}
""")
    if not enc.get("okE"):
        raise RuntimeError(f"EncryptFile failed for {lid}: {enc}")

    pkg_check = inspect_encrypted_uasset(uasset_abs)
    if not pkg_check.get("ok"):
        raise RuntimeError(f"encrypted uasset offline verification failed: {pkg_check}")
    if enc.get("zipType") != 2:
        raise RuntimeError(f"GetModelZipFileResType expected 2 (OBJ) on full path, got {enc.get('zipType')}")

    # 4. Pure API local registration (needUpload=false, zero cloud upload)
    reg = _lua_json(f"""
local mrm = UGCGetInst('UGCMapResourceMgr')
local curMap = mrm:GetCurMap()
local lid = {json.dumps(lid)}
local fsz = 0
pcall(function() fsz = gFunc_getStdioFileSize({json.dumps(rel_uasset)}) end)
local cbCalled = false
local okA, errA = pcall(function()
  curMap:AddNewResource(lid, 2, {{
    name = {json.dumps(display_name, ensure_ascii=False)}, desc = {json.dumps(display_desc, ensure_ascii=False)},
    fileSize = fsz, fileName = lid, folderIndex = 0,
    fileType = {int(file_type)}, needUpload = false, serverId = "",
  }}, function() cbCalled = true end)
end)
local okS, errS = pcall(function() curMap:Save() end)
local found = nil
for _, r in ipairs(curMap:GetInfosByAssetType(2) or {{}}) do
  if r.id == lid then
    found = {{id=r.id, Type=r.Type, fileType=r.fileType, filePath=r.filePath, isLocal=r.isLocal, serverId=r.serverId, uploadVersion=r.uploadVersion, Status=r.Status}}
  end
end
return {{okA=okA, errA=tostring(errA), okS=okS, errS=tostring(errS), cbCalled=cbCalled, found=found}}
""")

    if not reg.get("okA") or not reg.get("found"):
        raise RuntimeError(f"local AddNewResource failed: {reg}")
    found = reg["found"]
    if found.get("serverId") not in (None, ""):
        raise RuntimeError(f"unexpected serverId on local resource (upload protection triggered): {found}")

    model_str = f"UGCObj_{lid}"
    result: dict[str, Any] = {
        "ok": True,
        "success": True,
        "channel": "route_c_local_api",
        "logic_id": lid,
        "model_str": model_str,
        "asset_type": 2,
        "file_type": int(file_type),
        "name": display_name,
        "uasset_rel_path": rel_uasset,
        "uasset_abs_path": str(uasset_abs),
        "uasset_zip_type": enc.get("zipType"),
        "uasset_entries": pkg_check["names"],
        "offline_verified": True,
        "uploaded": False,
        "cloud_upload_called": False,
        "ui_clicks_used": 0,
        "staging_bytes": staging_info["size"],
        "registration": found,
        "offline": offline_meta,
    }

    # 5. Optional mount & real geometry verification (always restores original model on failure)
    if apply:
        mnt = mount_and_verify(
            model_str=model_str,
            target=target,
            restore_after=restore_after,
            expected_submesh=expected_submesh,
            verify_timeout=verify_timeout,
        )
        result["mount"] = mnt
        if not mnt.get("verified"):
            result["ok"] = False
            result["success"] = False
            result["error"] = f"mounted model failed real geometry verification (submesh={mnt.get('final_stat', {}).get('submesh')}, finished={mnt.get('final_stat', {}).get('finished')}); host/model restored={mnt.get('restored')}"
        elif not restore_after:
            try:
                asset_registry.register(
                    src, model_str=model_str, asset_id=lid, package_format="auto",
                    target_height=target_height, flip_z=flip_z, confidence="verified_geometry",
                    extra={"channel": "route_c_local_api", "file_type": int(file_type), "logic_id": lid},
                )
            except Exception as e:
                result["registry_warning"] = str(e)

    result["elapsed_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
    return result


def mount_and_verify(
    model_str: str,
    target: str = "host_player",
    restore_after: bool = False,
    expected_submesh: int = 0,
    verify_timeout: float = 8.0,
) -> dict[str, Any]:
    """SetModel on target's real Model component and verify real submesh/material/finished metrics.

    Uses reverse-order restore on restore_after=True or on verification failure:
      SetCustomModel(true) -> SetModel(orig_model) -> wait -> SetCustomModel(orig_custom).
    """
    setup = _lua_json(
        _LUA_MODEL_HELPERS
        + f"""
local obj, idn = resolveTargetObj({json.dumps(target)})
assert(obj, 'target object not found: {json.dumps(target)}')
local cmp = findCmpOnObject(obj)
assert(cmp, 'Model component not found on target')
local base = modelStat(cmp)
local mstr = {json.dumps(model_str)}
local origModel = base.model
cmp:SetCustomModel(true)
local okSet, retSet = pcall(function() return cmp:SetModel(mstr) end)
return {{base=base, okSet=okSet, retSet=tostring(retSet), origModel=origModel, id=idn}}
"""
    )

    polls: list[dict[str, Any]] = []
    deadline = time.monotonic() + max(1.0, float(verify_timeout))
    final_stat: dict[str, Any] = {}
    verified = False
    ambiguous_fallback = False
    restored = False

    def stat_once() -> dict[str, Any]:
        return _lua_json(
            _LUA_MODEL_HELPERS
            + f"""
local obj = resolveTargetObj({json.dumps(target)})
local cmp = findCmpOnObject(obj)
assert(cmp, 'Model component lost during poll')
return modelStat(cmp)
"""
        )

    try:
        while True:
            time.sleep(0.85)  # must return to Python so game main loop ticks async mesh loading
            s = stat_once()
            polls.append(s)
            final_stat = s
            sub = s.get("submesh")
            mat = s.get("matcount")
            fin = s.get("finished")
            base = setup.get("base") or {}
            base_sub, base_mat = base.get("submesh"), base.get("matcount")
            # Negative control on nonexistent UGCObj_ falls back to engine default mesh (submesh=3, matcount=3).
            # Guard against falsely passing on that fallback unless caller explicitly expects it.
            looks_like_fallback = (sub == 3 and mat == 3 and base_sub == 3 and base_mat == 3 and int(expected_submesh or 0) != 3)
            ambiguous_fallback = looks_like_fallback
            if fin is True and isinstance(sub, (int, float)) and sub > 0 and not looks_like_fallback:
                if int(expected_submesh or 0) == 0 or int(sub) == int(expected_submesh):
                    if s.get("model") == model_str:
                        verified = True
                        break
            if time.monotonic() >= deadline:
                break
    finally:
        restored = False
        restore_info: dict[str, Any] | None = None
        if restore_after or not verified:
            orig_model = str(setup.get("origModel") or "skin_259")
            orig_custom = setup.get("base", {}).get("custom")
            orig_custom_str = "true" if orig_custom is True else ("false" if orig_custom is False else "nil")
            if orig_custom_str == "nil":
                orig_custom_str = "false"
            _lua_json(
                _LUA_MODEL_HELPERS
                + f"""
local obj = resolveTargetObj({json.dumps(target)})
local cmp = findCmpOnObject(obj)
pcall(function() cmp:SetCustomModel(true) end)
pcall(function() cmp:SetModel({json.dumps(orig_model)}) end)
return 'ok'
"""
            )
            time.sleep(1.2)
            restore_info = _lua_json(
                _LUA_MODEL_HELPERS
                + f"""
local obj = resolveTargetObj({json.dumps(target)})
local cmp = findCmpOnObject(obj)
pcall(function() cmp:SetCustomModel({orig_custom_str}) end)
return modelStat(cmp)
"""
            )
            time.sleep(0.8)
            restore_info = stat_once()
            restored = (
                restore_info.get("model") == orig_model
                and restore_info.get("custom") == orig_custom
                and restore_info.get("finished") is True
            )

    out = {
        "verified": verified,
        "ambiguous_fallback": ambiguous_fallback,
        "model_str": model_str,
        "set_ok": setup.get("okSet"),
        "base_stat": setup.get("base"),
        "final_stat": final_stat,
        "polls_count": len(polls),
        "restored": restored,
    }
    if restore_info is not None:
        out["after_restore_stat"] = restore_info
    return out


def remove_local_resource(
    logic_id: str,
    confirm: bool = False,
    delete_file: bool = True,
) -> dict[str, Any]:
    """Remove a local map resource entry via RemoveResourceInfo + Save.

    Safety guard: only removes resources whose serverId is empty (local-only, never uploaded).
    Files are moved to runtime/quarantine/ instead of permanently deleted.
    """
    if not confirm:
        return {"ok": False, "success": False, "error": "confirm=True required to remove a local resource"}
    lid = logic_id.strip()
    if lid.startswith("UGCObj_"):
        lid = lid[len("UGCObj_"):]
    if not lid or not re.match(r"^[A-Za-z0-9_]+$", lid):
        raise ValueError(f"invalid logic_id: {logic_id!r}")

    sroot = stdio_root()
    check = _lua_json(f"""
local mrm = UGCGetInst('UGCMapResourceMgr')
local curMap = mrm:GetCurMap()
local lid = {json.dumps(lid)}
local info = curMap:GetResourceInfo(lid)
if info == nil then return {{exists=false}} end
local okP, fp = pcall(function() return info:GetFilePath() end)
local okS, srv = pcall(function() return info:GetServerId() end)
return {{exists=true, filePath=okP and tostring(fp) or '', serverId=okS and tostring(srv) or ''}}
""")
    if not check.get("exists"):
        return {"ok": True, "removed": False, "reason": "resource not present in map", "logic_id": lid}
    if check.get("serverId"):
        raise PermissionError(
            f"refusing to remove non-local resource {lid} with serverId={check['serverId']!r} (local-only cleanup)"
        )

    rem = _lua_json(f"""
local mrm = UGCGetInst('UGCMapResourceMgr')
local curMap = mrm:GetCurMap()
local lid = {json.dumps(lid)}
local okR, errR = pcall(function() curMap:RemoveResourceInfo({{lid}}, false) end)
local okS, errS = pcall(function() curMap:Save() end)
local still = false
for _, r in ipairs(curMap:GetInfosByAssetType(2) or {{}}) do
  if r.id == lid then still = true end
end
return {{okR=okR, errR=tostring(errR), okS=okS, errS=tostring(errS), stillInList=still}}
""")
    moved_to = None
    rel_fp = check.get("filePath") or f"data/w/ugc/scene/assets/obj/{lid}.uasset"
    # Only delete/move file inside map obj dir (never arbitrary path from caller)
    abs_fp = (sroot / Path(rel_fp)).resolve()
    try:
        abs_fp.relative_to(sroot.resolve())
    except ValueError:
        abs_fp = sroot  # invalid path -> skip file op
    if delete_file and abs_fp.is_file() and abs_fp.suffix == ".uasset":
        qdir = RUNTIME_DIR / "quarantine"
        qdir.mkdir(parents=True, exist_ok=True)
        dst = qdir / f"{int(time.time())}_{abs_fp.name}"
        abs_fp.replace(dst)
        moved_to = str(dst)

    return {
        "ok": bool(rem.get("okR") and not rem.get("stillInList")),
        "removed": not rem.get("stillInList"),
        "logic_id": lid,
        "removed_detail": rem,
        "file_quarantined_to": moved_to,
    }
