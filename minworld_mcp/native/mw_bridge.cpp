// MiniWorld MCP native bridge (x64, dev-mode only)
// Injected into MiniGameApp.exe to expose a localhost structured IO port:
//   POST /lua      {"code":"..."}        -> run Lua in the game's own LuaJIT state, JSON results
//   GET  /health                          -> status
//   GET  /modules                         -> loaded module list
//   GET  /windows                         -> top-level windows of this process
//   GET  /state                           -> lua_State capture status
//
// The lua_State* is captured by IAT-hooking lua51.dll imports
// (lua_pcall / luaL_loadstring / luaL_loadbuffer / lua_resume / lua_gettop) in every loaded
// module that links the LuaJIT DLL. Execution is marshalled onto the game UI thread through
// a subclassed WndProc (WM_APP message) so Lua is only touched by its owning thread; if no
// window/message pump is available it falls back to a direct call.

#define WIN32_LEAN_AND_MEAN
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <psapi.h>

#include <atomic>
#include <cstdarg>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <mutex>
#include <string>
#include <vector>

// ---------------------------------------------------------------- types
typedef struct lua_State lua_State;

#define LUA_TNIL 0
#define LUA_TBOOLEAN 1
#define LUA_TLIGHTUSERDATA 2
#define LUA_TNUMBER 3
#define LUA_TSTRING 4
#define LUA_TTABLE 5
#define LUA_TFUNCTION 6
#define LUA_TUSERDATA 7
#define LUA_TTHREAD 8

#define LUA_MULTRET (-1)

typedef int (*fn_lua_pcall)(lua_State*, int, int, int);
typedef int (*fn_luaL_loadstring)(lua_State*, const char*);
typedef int (*fn_luaL_loadbuffer)(lua_State*, const char*, size_t, const char*);
typedef int (*fn_lua_resume)(lua_State*, lua_State*, int);
typedef int (*fn_lua_gettop)(lua_State*);
typedef void (*fn_lua_settop)(lua_State*, int);
typedef int (*fn_lua_type)(lua_State*, int);
typedef const char* (*fn_lua_tolstring)(lua_State*, int, size_t*);
typedef double (*fn_lua_tonumber)(lua_State*, int);
typedef int (*fn_lua_toboolean)(lua_State*, int);
typedef void (*fn_lua_pushnil)(lua_State*);
typedef int (*fn_lua_next)(lua_State*, int);
typedef int (*fn_lua_checkstack)(lua_State*, int);
typedef const char* (*fn_lua_typename)(lua_State*, int);

static fn_lua_pcall p_lua_pcall = nullptr;
static fn_luaL_loadstring p_luaL_loadstring = nullptr;
static fn_luaL_loadbuffer p_luaL_loadbuffer = nullptr;
static fn_lua_resume p_lua_resume = nullptr;
static fn_lua_gettop p_lua_gettop = nullptr;
static fn_lua_settop p_lua_settop = nullptr;
static fn_lua_type p_lua_type = nullptr;
static fn_lua_tolstring p_lua_tolstring = nullptr;
static fn_lua_tonumber p_lua_tonumber = nullptr;
static fn_lua_toboolean p_lua_toboolean = nullptr;
static fn_lua_pushnil p_lua_pushnil = nullptr;
static fn_lua_next p_lua_next = nullptr;
static fn_lua_checkstack p_lua_checkstack = nullptr;
static fn_lua_typename p_lua_typename = nullptr;

static HMODULE g_self = nullptr;
static std::atomic<lua_State*> g_L{nullptr};
static std::atomic<int> g_capture_count{0};
static std::atomic<long> g_lua_calls{0};
static unsigned __int64 g_started_ms = 0;
static char g_config_path[MAX_PATH] = {0};
static char g_log_path[MAX_PATH] = {0};

// Optional explicit config path supplied by the injector before the entry point runs.
// Manual-mapped DLLs are absent from the PEB loader list, so GetModuleFileNameA(g_self) fails;
// the injector calls this export (no CRT dependency, safe to run before DllMainCRTStartup).
extern "C" __declspec(dllexport) void MwBridgeSetConfig(const char* path) {
    if (path && *path) lstrcpynA(g_config_path, path, MAX_PATH);
}

static std::mutex g_log_mu;
static void logf(const char* fmt, ...) {
    char line[1024];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(line, sizeof(line), fmt, ap);
    va_end(ap);
    std::lock_guard<std::mutex> lk(g_log_mu);
    if (g_log_path[0]) {
        FILE* f = fopen(g_log_path, "a");
        if (f) {
            SYSTEMTIME st;
            GetLocalTime(&st);
            fprintf(f, "[%02d:%02d:%02d.%03d] %s\n", st.wHour, st.wMinute, st.wSecond, st.wMilliseconds, line);
            fclose(f);
        }
    }
    OutputDebugStringA(line);
    OutputDebugStringA("\n");
}

// ---------------------------------------------------------------- lua capture (IAT hooks)
extern "C" {
static int __cdecl hook_lua_pcall(lua_State* L, int nargs, int nresults, int errfunc) {
    if (L && g_L.load() != L) { g_L.store(L); g_capture_count++; logf("captured lua_State=%p via lua_pcall", (void*)L); }
    g_lua_calls++;
    return p_lua_pcall(L, nargs, nresults, errfunc);
}
static int __cdecl hook_luaL_loadstring(lua_State* L, const char* s) {
    if (L && g_L.load() != L) { g_L.store(L); g_capture_count++; logf("captured lua_State=%p via luaL_loadstring", (void*)L); }
    g_lua_calls++;
    return p_luaL_loadstring(L, s);
}
static int __cdecl hook_luaL_loadbuffer(lua_State* L, const char* buff, size_t sz, const char* name) {
    if (L && g_L.load() != L) { g_L.store(L); g_capture_count++; logf("captured lua_State=%p via luaL_loadbuffer", (void*)L); }
    g_lua_calls++;
    return p_luaL_loadbuffer(L, buff, sz, name);
}
static int __cdecl hook_lua_resume(lua_State* L, lua_State* from, int nargs) {
    if (L && g_L.load() != L) { g_L.store(L); g_capture_count++; logf("captured lua_State=%p via lua_resume", (void*)L); }
    g_lua_calls++;
    return p_lua_resume(L, from, nargs);
}
static int __cdecl hook_lua_gettop(lua_State* L) {
    if (L && g_L.load() != L) { g_L.store(L); g_capture_count++; logf("captured lua_State=%p via lua_gettop", (void*)L); }
    return p_lua_gettop(L);
}
}

static void patch_module_iat(HMODULE mod) {
    if (!mod) return;
    uint8_t* base = (uint8_t*)mod;
    IMAGE_DOS_HEADER* dos = (IMAGE_DOS_HEADER*)base;
    if (dos->e_magic != IMAGE_DOS_SIGNATURE) return;
    IMAGE_NT_HEADERS64* nt = (IMAGE_NT_HEADERS64*)(base + dos->e_lfanew);
    if (nt->Signature != IMAGE_NT_SIGNATURE) return;
    DWORD imp_rva = nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_IMPORT].VirtualAddress;
    if (!imp_rva) return;
    IMAGE_IMPORT_DESCRIPTOR* imp = (IMAGE_IMPORT_DESCRIPTOR*)(base + imp_rva);
    for (; imp->Name; ++imp) {
        const char* dll = (const char*)(base + imp->Name);
        if (lstrcmpiA(dll, "lua51.dll") != 0 && lstrcmpiA(dll, "luajit.dll") != 0) continue;
        DWORD oft_rva = imp->OriginalFirstThunk ? imp->OriginalFirstThunk : imp->FirstThunk;
        IMAGE_THUNK_DATA64* orig = (IMAGE_THUNK_DATA64*)(base + oft_rva);
        IMAGE_THUNK_DATA64* thunk = (IMAGE_THUNK_DATA64*)(base + imp->FirstThunk);
        for (; orig->u1.AddressOfData; ++orig, ++thunk) {
            if (orig->u1.Ordinal & IMAGE_ORDINAL_FLAG64) continue;
            IMAGE_IMPORT_BY_NAME* ibn = (IMAGE_IMPORT_BY_NAME*)(base + orig->u1.AddressOfData);
            void* repl = nullptr;
            if (!strcmp((const char*)ibn->Name, "lua_pcall")) repl = (void*)&hook_lua_pcall;
            else if (!strcmp((const char*)ibn->Name, "luaL_loadstring")) repl = (void*)&hook_luaL_loadstring;
            else if (!strcmp((const char*)ibn->Name, "luaL_loadbuffer") || !strcmp((const char*)ibn->Name, "luaL_loadbufferx")) repl = (void*)&hook_luaL_loadbuffer;
            else if (!strcmp((const char*)ibn->Name, "lua_resume")) repl = (void*)&hook_lua_resume;
            else if (!strcmp((const char*)ibn->Name, "lua_gettop")) repl = (void*)&hook_lua_gettop;
            if (repl) {
                DWORD old = 0;
                if (VirtualProtect(thunk, sizeof(void*), PAGE_READWRITE, &old)) {
                    thunk->u1.Function = (ULONG_PTR)repl;
                    VirtualProtect(thunk, sizeof(void*), old, &old);
                    logf("IAT patched %s!%s", dll, (const char*)ibn->Name);
                }
            }
        }
    }
}

static void install_hooks() {
    HMODULE lua = GetModuleHandleA("lua51.dll");
    if (!lua) lua = GetModuleHandleA("luajit.dll");
    if (!lua) { logf("lua51.dll/luajit.dll not loaded"); return; }
    p_lua_pcall = (fn_lua_pcall)GetProcAddress(lua, "lua_pcall");
    p_luaL_loadstring = (fn_luaL_loadstring)GetProcAddress(lua, "luaL_loadstring");
    p_luaL_loadbuffer = (fn_luaL_loadbuffer)GetProcAddress(lua, "luaL_loadbuffer");
    p_lua_resume = (fn_lua_resume)GetProcAddress(lua, "lua_resume");
    p_lua_gettop = (fn_lua_gettop)GetProcAddress(lua, "lua_gettop");
    p_lua_settop = (fn_lua_settop)GetProcAddress(lua, "lua_settop");
    p_lua_type = (fn_lua_type)GetProcAddress(lua, "lua_type");
    p_lua_tolstring = (fn_lua_tolstring)GetProcAddress(lua, "lua_tolstring");
    p_lua_tonumber = (fn_lua_tonumber)GetProcAddress(lua, "lua_tonumber");
    p_lua_toboolean = (fn_lua_toboolean)GetProcAddress(lua, "lua_toboolean");
    p_lua_pushnil = (fn_lua_pushnil)GetProcAddress(lua, "lua_pushnil");
    p_lua_next = (fn_lua_next)GetProcAddress(lua, "lua_next");
    p_lua_checkstack = (fn_lua_checkstack)GetProcAddress(lua, "lua_checkstack");
    p_lua_typename = (fn_lua_typename)GetProcAddress(lua, "lua_typename");
    logf("lua api resolved: pcall=%p loadstring=%p loadbuffer=%p", (void*)p_lua_pcall, (void*)p_luaL_loadstring, (void*)p_luaL_loadbuffer);
    if (!p_lua_pcall || !p_luaL_loadstring) return;

    HMODULE mods[512];
    DWORD needed = 0;
    if (!EnumProcessModules(GetCurrentProcess(), mods, sizeof(mods), &needed)) { logf("EnumProcessModules failed %lu", GetLastError()); return; }
    int n = (int)(needed / sizeof(HMODULE));
    if (n > 512) n = 512;
    for (int i = 0; i < n; ++i) patch_module_iat(mods[i]);
}

// ---------------------------------------------------------------- json helpers
static std::string json_escape(const std::string& s) {
    std::string out;
    out.reserve(s.size() + 8);
    for (unsigned char c : s) {
        switch (c) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (c < 0x20) { char b[8]; snprintf(b, sizeof(b), "\\u%04x", c); out += b; }
                else out += (char)c;
        }
    }
    return out;
}

static bool json_extract_string(const std::string& body, const std::string& key, std::string& out) {
    std::string pat = "\"" + key + "\"";
    size_t p = body.find(pat);
    if (p == std::string::npos) return false;
    p = body.find(':', p + pat.size());
    if (p == std::string::npos) return false;
    p++;
    while (p < body.size() && (body[p] == ' ' || body[p] == '\t' || body[p] == '\n' || body[p] == '\r')) p++;
    if (p >= body.size() || body[p] != '"') return false;
    p++;
    out.clear();
    while (p < body.size()) {
        char c = body[p++];
        if (c == '"') return true;
        if (c != '\\') { out += c; continue; }
        if (p >= body.size()) break;
        char e = body[p++];
        switch (e) {
            case 'n': out += '\n'; break;
            case 'r': out += '\r'; break;
            case 't': out += '\t'; break;
            case 'b': out += '\b'; break;
            case 'f': out += '\f'; break;
            case '"': out += '"'; break;
            case '\\': out += '\\'; break;
            case '/': out += '/'; break;
            case 'u': {
                if (p + 4 > body.size()) return false;
                unsigned cp = 0;
                for (int i = 0; i < 4; ++i) {
                    char h = body[p + i];
                    cp <<= 4;
                    if (h >= '0' && h <= '9') cp |= (unsigned)(h - '0');
                    else if (h >= 'a' && h <= 'f') cp |= (unsigned)(h - 'a' + 10);
                    else if (h >= 'A' && h <= 'F') cp |= (unsigned)(h - 'A' + 10);
                    else return false;
                }
                p += 4;
                if (cp < 0x80) out += (char)cp;
                else if (cp < 0x800) { out += (char)(0xC0 | (cp >> 6)); out += (char)(0x80 | (cp & 0x3F)); }
                else { out += (char)(0xE0 | (cp >> 12)); out += (char)(0x80 | ((cp >> 6) & 0x3F)); out += (char)(0x80 | (cp & 0x3F)); }
                break;
            }
            default: out += e;
        }
    }
    return false;
}

// ---------------------------------------------------------------- lua value -> json
static void json_value(lua_State* L, int idx, std::string& out, int depth) {
    int t = p_lua_type(L, idx);
    switch (t) {
        case LUA_TNIL: out += "null"; break;
        case LUA_TBOOLEAN: out += p_lua_toboolean(L, idx) ? "true" : "false"; break;
        case LUA_TNUMBER: {
            double d = (double)p_lua_tonumber(L, idx);
            if (d != d) { out += "null"; break; }
            char buf[64];
            if (d == (double)(long long)d && d < 1e15 && d > -1e15) snprintf(buf, sizeof(buf), "%lld", (long long)d);
            else snprintf(buf, sizeof(buf), "%.17g", d);
            out += buf;
            break;
        }
        case LUA_TSTRING: {
            size_t len = 0;
            const char* s = p_lua_tolstring(L, idx, &len);
            out += "\"";
            out += json_escape(std::string(s ? s : "", len));
            out += "\"";
            break;
        }
        case LUA_TTABLE: {
            if (depth >= 3) { out += "\"<table>\""; break; }
            int absidx = idx < 0 ? (p_lua_gettop(L) + idx + 1) : idx;
            out += "{";
            p_lua_pushnil(L);
            int count = 0;
            bool first = true;
            while (p_lua_next(L, absidx) != 0) {
                if (first) first = false; else out += ",";
                int kt = p_lua_type(L, -2);
                if (kt == LUA_TSTRING) {
                    size_t kl = 0;
                    const char* ks = p_lua_tolstring(L, -2, &kl);
                    out += "\"";
                    out += json_escape(std::string(ks ? ks : "", kl));
                    out += "\":";
                } else if (kt == LUA_TNUMBER) {
                    char kb[64];
                    double kd = (double)p_lua_tonumber(L, -2);
                    if (kd == (double)(long long)kd && kd < 1e15 && kd > -1e15) snprintf(kb, sizeof(kb), "%lld", (long long)kd);
                    else snprintf(kb, sizeof(kb), "%.17g", kd);
                    out += "\"";
                    out += kb;
                    out += "\":";
                } else {
                    out += "\"<key>\":";
                }
                json_value(L, -1, out, depth + 1);
                p_lua_settop(L, -2); // pop value, keep key
                if (++count >= 50) break;
            }
            out += "}";
            break;
        }
        default: {
            const char* tn = p_lua_typename(L, t);
            out += "\"<";
            out += (tn ? tn : "value");
            out += ">\"";
            break;
        }
    }
}

static bool run_lua(lua_State* L, const std::string& code, std::string& out) {
    if (!L || !p_luaL_loadstring || !p_lua_pcall || !p_lua_gettop || !p_lua_settop || !p_lua_type) {
        out = "{\"ok\":false,\"stage\":\"api\",\"error\":\"lua api not resolved\"}";
        return false;
    }
    p_lua_checkstack(L, 32);
    int top = p_lua_gettop(L);
    std::string wrapped = "local __mw_fn = function()\n" + code + "\nend\nreturn __mw_fn()";
    int st = p_luaL_loadstring(L, wrapped.c_str());
    if (st != 0) {
        size_t len = 0;
        const char* e = p_lua_tolstring(L, -1, &len);
        out = "{\"ok\":false,\"stage\":\"load\",\"error\":\"" + json_escape(std::string(e ? e : "load error", len)) + "\"}";
        p_lua_settop(L, top);
        return false;
    }
    st = p_lua_pcall(L, 0, LUA_MULTRET, 0);
    if (st != 0) {
        size_t len = 0;
        const char* e = p_lua_tolstring(L, -1, &len);
        out = "{\"ok\":false,\"stage\":\"runtime\",\"error\":\"" + json_escape(std::string(e ? e : "lua error", len)) + "\"}";
        p_lua_settop(L, top);
        return false;
    }
    int nres = p_lua_gettop(L) - top;
    if (nres < 0) nres = 0;
    char hdr[96];
    snprintf(hdr, sizeof(hdr), "{\"ok\":true,\"count\":%d,\"results\":[", nres);
    out = hdr;
    for (int i = 0; i < nres; ++i) {
        if (i) out += ",";
        json_value(L, top + 1 + i, out, 0);
    }
    out += "]}";
    p_lua_settop(L, top);
    return true;
}

// ---------------------------------------------------------------- main-thread marshalling via WndProc
#define MW_WM_EXEC (WM_APP + 0x4D)

struct ExecSlot {
    std::mutex mu;
    std::string code;
    std::string result;
    HANDLE ev = nullptr;
    bool pending = false;
};
static ExecSlot g_slot;
static HWND g_hwnd = nullptr;
static WNDPROC g_orig_proc = nullptr;

static void pump_requests() {
    std::string code;
    {
        std::lock_guard<std::mutex> lk(g_slot.mu);
        if (!g_slot.pending) return;
        g_slot.pending = false;
        code = g_slot.code;
    }
    lua_State* L = g_L.load();
    std::string out;
    if (!L) out = "{\"ok\":false,\"stage\":\"state\",\"error\":\"no lua state captured yet\"}";
    else run_lua(L, code, out);
    {
        std::lock_guard<std::mutex> lk(g_slot.mu);
        g_slot.result = out;
    }
    if (g_slot.ev) SetEvent(g_slot.ev);
}

static LRESULT CALLBACK wndproc_hook(HWND h, UINT msg, WPARAM wp, LPARAM lp) {
    if (msg == MW_WM_EXEC) {
        pump_requests();
        return 0;
    }
    return CallWindowProcW(g_orig_proc, h, msg, wp, lp);
}

struct EnumCtx { DWORD pid; };
struct WinInfo { HWND hwnd; long long area; DWORD tid; };
static std::vector<WinInfo> g_win_infos;
static BOOL CALLBACK enum_windows_cb(HWND h, LPARAM lp) {
    EnumCtx* ctx = (EnumCtx*)lp;
    DWORD pid = 0;
    DWORD tid = GetWindowThreadProcessId(h, &pid);
    if (pid != ctx->pid) return TRUE;
    if (!IsWindowVisible(h)) return TRUE;
    wchar_t cls[128] = {0};
    GetClassNameW(h, cls, 128);
    RECT r;
    GetWindowRect(h, &r);
    long long area = (long long)(r.right - r.left) * (long long)(r.bottom - r.top);
    wchar_t title[128] = {0};
    GetWindowTextW(h, title, 128);
    logf("window hwnd=%p tid=%lu class=%ls title=%ls area=%lld", (void*)h, (unsigned long)tid, cls, title, area);
    if (area > 200 * 200) g_win_infos.push_back({h, area, tid});
    return TRUE;
}

static void setup_window_hook() {
    EnumCtx ctx{GetCurrentProcessId()};
    EnumWindows(enum_windows_cb, (LPARAM)&ctx);
    // pick the largest visible window (main game window)
    WinInfo best{nullptr, 0, 0};
    for (auto& w : g_win_infos) if (w.area > best.area) best = w;
    if (!best.hwnd) { logf("no suitable window found for main-thread marshalling"); return; }
    LONG_PTR prev = SetWindowLongPtrW(best.hwnd, GWLP_WNDPROC, (LONG_PTR)&wndproc_hook);
    if (prev) {
        g_orig_proc = (WNDPROC)prev;
        g_hwnd = best.hwnd;
        logf("subclassed hwnd=%p tid=%lu area=%lld", (void*)best.hwnd, (unsigned long)best.tid, best.area);
    } else {
        logf("SetWindowLongPtrW failed err=%lu", GetLastError());
    }
}

static std::string exec_lua(const std::string& code, int timeout_ms) {
    lua_State* L = g_L.load();
    if (!L) return "{\"ok\":false,\"stage\":\"state\",\"error\":\"no lua state captured yet\"}";
    if (g_hwnd && g_orig_proc && g_slot.ev) {
        {
            std::lock_guard<std::mutex> lk(g_slot.mu);
            if (g_slot.pending) return "{\"ok\":false,\"stage\":\"busy\",\"error\":\"another request is pending\"}";
            g_slot.pending = true;
            g_slot.code = code;
            g_slot.result.clear();
            ResetEvent(g_slot.ev);
        }
        if (PostMessageW(g_hwnd, MW_WM_EXEC, 0, 0)) {
            DWORD w = WaitForSingleObject(g_slot.ev, (DWORD)(timeout_ms > 0 ? timeout_ms : 5000));
            if (w == WAIT_OBJECT_0) {
                std::lock_guard<std::mutex> lk(g_slot.mu);
                return g_slot.result;
            }
            // timeout: cancel pending if it did not start yet
            std::lock_guard<std::mutex> lk(g_slot.mu);
            g_slot.pending = false;
            return "{\"ok\":false,\"stage\":\"timeout\",\"error\":\"main thread did not process the request in time\"}";
        }
        {
            std::lock_guard<std::mutex> lk(g_slot.mu);
            g_slot.pending = false;
        }
    }
    // fallback: direct call from this thread (documented as risky)
    static std::mutex direct_mu;
    std::lock_guard<std::mutex> lk(direct_mu);
    std::string out;
    run_lua(g_L.load(), code, out);
    return out;
}

// ---------------------------------------------------------------- http server
static uint16_t g_port = 7801;
static std::string g_token;

static std::string http_read_body(SOCKET s, const std::string& headers, size_t content_len) {
    std::string body;
    if (content_len > 0) {
        body.reserve(content_len);
        while (body.size() < content_len) {
            char buf[8192];
            int n = recv(s, buf, (int)((content_len - body.size()) > sizeof(buf) ? sizeof(buf) : (content_len - body.size())), 0);
            if (n <= 0) break;
            body.append(buf, n);
        }
    }
    return body;
}

static void send_all(SOCKET s, const char* data, size_t len) {
    while (len > 0) {
        int n = send(s, data, (int)(len > 65536 ? 65536 : len), 0);
        if (n <= 0) break;
        data += n;
        len -= (size_t)n;
    }
}

static void send_json(SOCKET s, const std::string& body, int status = 200) {
    char hdr[512];
    snprintf(hdr, sizeof(hdr),
             "HTTP/1.1 %d %s\r\n"
             "Content-Type: application/json; charset=utf-8\r\n"
             "Content-Length: %zu\r\n"
             "Connection: close\r\n"
             "Cache-Control: no-store\r\n\r\n",
             status, status == 200 ? "OK" : "Error", body.size());
    send_all(s, hdr, strlen(hdr));
    send_all(s, body.data(), body.size());
}

static std::string list_modules_json() {
    HMODULE mods[512];
    DWORD needed = 0;
    std::string out = "{\"ok\":true,\"modules\":[";
    if (EnumProcessModules(GetCurrentProcess(), mods, sizeof(mods), &needed)) {
        int n = (int)(needed / sizeof(HMODULE));
        if (n > 512) n = 512;
        for (int i = 0; i < n; ++i) {
            char name[MAX_PATH] = {0};
            if (!GetModuleBaseNameA(GetCurrentProcess(), mods[i], name, sizeof(name))) continue;
            MODULEINFO mi;
            if (!GetModuleInformation(GetCurrentProcess(), mods[i], &mi, sizeof(mi))) continue;
            if (i) out += ",";
            char buf[256];
            snprintf(buf, sizeof(buf), "{\"name\":\"%s\",\"base\":\"0x%llx\",\"size\":%lu}",
                     name, (unsigned long long)(uintptr_t)mi.lpBaseOfDll, (unsigned long)mi.SizeOfImage);
            out += buf;
        }
    }
    out += "]}";
    return out;
}

static void handle_client(SOCKET s) {
    std::string raw;
    char buf[8192];
    size_t header_end = std::string::npos;
    while (raw.size() < 1024 * 1024) {
        int n = recv(s, buf, sizeof(buf), 0);
        if (n <= 0) break;
        raw.append(buf, n);
        header_end = raw.find("\r\n\r\n");
        if (header_end != std::string::npos) break;
    }
    if (header_end == std::string::npos) { send_json(s, "{\"ok\":false,\"error\":\"bad request\"}", 400); return; }
    std::string head = raw.substr(0, header_end);
    std::string body_so_far = raw.substr(header_end + 4);

    // request line
    size_t eol = head.find("\r\n");
    std::string reqline = head.substr(0, eol == std::string::npos ? head.size() : eol);
    std::string method, path;
    {
        size_t sp1 = reqline.find(' ');
        size_t sp2 = reqline.find(' ', sp1 == std::string::npos ? 0 : sp1 + 1);
        if (sp1 != std::string::npos) {
            method = reqline.substr(0, sp1);
            path = reqline.substr(sp1 + 1, sp2 == std::string::npos ? std::string::npos : sp2 - sp1 - 1);
        }
    }
    size_t q = path.find('?');
    if (q != std::string::npos) path = path.substr(0, q);

    // headers
    std::string token_hdr;
    size_t content_len = 0;
    size_t pos = (eol == std::string::npos) ? head.size() : eol + 2;
    while (pos < head.size()) {
        size_t next = head.find("\r\n", pos);
        std::string line = head.substr(pos, next == std::string::npos ? std::string::npos : next - pos);
        size_t colon = line.find(':');
        if (colon != std::string::npos) {
            std::string k = line.substr(0, colon);
            std::string v = line.substr(colon + 1);
            while (!v.empty() && (v[0] == ' ' || v[0] == '\t')) v.erase(v.begin());
            for (auto& c : k) c = (char)tolower((unsigned char)c);
            if (k == "x-mw-token") token_hdr = v;
            else if (k == "content-length") content_len = (size_t)strtoull(v.c_str(), nullptr, 10);
        }
        if (next == std::string::npos) break;
        pos = next + 2;
    }
    std::string body = body_so_far;
    if (content_len > body.size()) {
        std::string more = http_read_body(s, head, content_len - body.size());
        body += more;
    }
    if (!g_token.empty() && token_hdr != g_token) {
        send_json(s, "{\"ok\":false,\"error\":\"unauthorized\"}", 401);
        return;
    }

    if (method == "GET" && path == "/health") {
        char b[512];
        snprintf(b, sizeof(b),
                 "{\"ok\":true,\"pid\":%lu,\"port\":%u,\"lua_state\":%s,\"lua_calls\":%ld,"
                 "\"hwnd\":\"0x%llx\",\"uptime_ms\":%llu,\"token_required\":%s}",
                 (unsigned long)GetCurrentProcessId(), (unsigned)g_port,
                 g_L.load() ? "true" : "false", (long)g_lua_calls,
                 (unsigned long long)(uintptr_t)g_hwnd,
                 (unsigned long long)(GetTickCount64() - g_started_ms),
                 g_token.empty() ? "false" : "true");
        send_json(s, b);
        return;
    }
    if (method == "GET" && path == "/modules") { send_json(s, list_modules_json()); return; }
    if (method == "GET" && path == "/state") {
        char b[256];
        snprintf(b, sizeof(b), "{\"ok\":true,\"lua_state\":%s,\"captures\":%d,\"lua_calls\":%ld,\"hwnd\":\"0x%llx\"}",
                 g_L.load() ? "true" : "false", g_capture_count.load(), (long)g_lua_calls,
                 (unsigned long long)(uintptr_t)g_hwnd);
        send_json(s, b);
        return;
    }
    if (method == "POST" && path == "/lua") {
        std::string code;
        if (!json_extract_string(body, "code", code)) {
            send_json(s, "{\"ok\":false,\"stage\":\"request\",\"error\":\"missing code string\"}", 400);
            return;
        }
        int timeout_ms = 5000;
        size_t tp = body.find("\"timeout_ms\"");
        if (tp != std::string::npos) {
            size_t c = body.find(':', tp);
            if (c != std::string::npos) timeout_ms = atoi(body.c_str() + c + 1);
        }
        if (timeout_ms < 200) timeout_ms = 200;
        if (timeout_ms > 60000) timeout_ms = 60000;
        std::string res = exec_lua(code, timeout_ms);
        send_json(s, res);
        return;
    }
    send_json(s, "{\"ok\":false,\"error\":\"not found\"}", 404);
}

static DWORD WINAPI server_thread(LPVOID) {
    WSADATA wsa;
    if (WSAStartup(MAKEWORD(2, 2), &wsa) != 0) { logf("WSAStartup failed"); return 0; }
    SOCKET srv = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (srv == INVALID_SOCKET) { logf("socket failed %d", WSAGetLastError()); WSACleanup(); return 0; }
    int opt = 1;
    setsockopt(srv, SOL_SOCKET, SO_REUSEADDR, (const char*)&opt, sizeof(opt));
    sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons(g_port);
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    if (bind(srv, (sockaddr*)&addr, sizeof(addr)) != 0) {
        logf("bind 127.0.0.1:%u failed %d", (unsigned)g_port, WSAGetLastError());
        closesocket(srv);
        WSACleanup();
        return 0;
    }
    if (listen(srv, 16) != 0) { logf("listen failed %d", WSAGetLastError()); closesocket(srv); WSACleanup(); return 0; }
    logf("http listening on 127.0.0.1:%u", (unsigned)g_port);
    for (;;) {
        SOCKET c = accept(srv, nullptr, nullptr);
        if (c == INVALID_SOCKET) { Sleep(10); continue; }
        DWORD tmo = 15000;
        setsockopt(c, SOL_SOCKET, SO_RCVTIMEO, (const char*)&tmo, sizeof(tmo));
        setsockopt(c, SOL_SOCKET, SO_SNDTIMEO, (const char*)&tmo, sizeof(tmo));
        handle_client(c);
        closesocket(c);
    }
    return 0;
}

// ---------------------------------------------------------------- config / init
static bool file_exists_ansi(const char* p) {
    DWORD a = GetFileAttributesA(p);
    return a != INVALID_FILE_ATTRIBUTES && !(a & FILE_ATTRIBUTE_DIRECTORY);
}

// Portable discovery order (no machine-specific absolute paths baked into the binary):
//   1. explicit path from injector (MwBridgeSetConfig) or MW_BRIDGE_CONFIG env
//   2. next to the DLL (normal LoadLibrary load)
//   3. next to the host EXE (<exe dir>\native_bridge.json, <exe dir>\native\native_bridge.json)
//   4. %LOCALAPPDATA%\MiniWorldMCP\native_bridge.json, %TEMP%\MiniWorldMCP\native_bridge.json
//   5. current working directory
static bool discover_config(char* out, size_t out_sz) {
    char cand[MAX_PATH] = {0};
    if (g_config_path[0] && file_exists_ansi(g_config_path)) { lstrcpynA(out, g_config_path, (int)out_sz); return true; }
    const char* env = getenv("MW_BRIDGE_CONFIG");
    if (env && *env && file_exists_ansi(env)) { lstrcpynA(out, env, (int)out_sz); return true; }
    char dll[MAX_PATH] = {0};
    if (GetModuleFileNameA(g_self, dll, MAX_PATH)) {
        char* slash = strrchr(dll, '\\');
        if (slash) {
            *slash = 0;
            snprintf(cand, sizeof(cand), "%s\\native_bridge.json", dll);
            if (file_exists_ansi(cand)) { lstrcpynA(out, cand, (int)out_sz); return true; }
        }
    }
    char exe[MAX_PATH] = {0};
    if (GetModuleFileNameA(nullptr, exe, MAX_PATH)) {
        char* slash = strrchr(exe, '\\');
        if (slash) {
            *slash = 0;
            const char* rels[] = {"\\native_bridge.json", "\\native\\native_bridge.json"};
            for (const char* rel : rels) {
                snprintf(cand, sizeof(cand), "%s%s", exe, rel);
                if (file_exists_ansi(cand)) { lstrcpynA(out, cand, (int)out_sz); return true; }
            }
        }
    }
    const char* local = getenv("LOCALAPPDATA");
    if (local && *local) {
        snprintf(cand, sizeof(cand), "%s\\MiniWorldMCP\\native_bridge.json", local);
        if (file_exists_ansi(cand)) { lstrcpynA(out, cand, (int)out_sz); return true; }
    }
    const char* temp = getenv("TEMP");
    if (temp && *temp) {
        snprintf(cand, sizeof(cand), "%s\\MiniWorldMCP\\native_bridge.json", temp);
        if (file_exists_ansi(cand)) { lstrcpynA(out, cand, (int)out_sz); return true; }
    }
    if (file_exists_ansi("native_bridge.json")) { lstrcpynA(out, "native_bridge.json", (int)out_sz); return true; }
    return false;
}

static bool read_config() {
    char cfg[MAX_PATH] = {0};
    if (!discover_config(cfg, sizeof(cfg))) {
        if (g_config_path[0]) lstrcpynA(cfg, g_config_path, MAX_PATH);
        else {
            const char* local = getenv("LOCALAPPDATA");
            if (local && *local) snprintf(cfg, sizeof(cfg), "%s\\MiniWorldMCP\\native_bridge.json", local);
            else lstrcpynA(cfg, "native_bridge.json", MAX_PATH);
        }
    }
    FILE* f = fopen(cfg, "rb");
    if (!f) { logf("config not found: %s", cfg); return false; }
    std::string data;
    fseek(f, 0, SEEK_END);
    long sz = ftell(f);
    fseek(f, 0, SEEK_SET);
    if (sz > 0 && sz < 65536) {
        data.resize((size_t)sz);
        fread(&data[0], 1, (size_t)sz, f);
    }
    fclose(f);
    size_t pp = data.find("\"port\"");
    if (pp != std::string::npos) {
        size_t c = data.find(':', pp);
        if (c != std::string::npos) g_port = (uint16_t)atoi(data.c_str() + c + 1);
    }
    size_t tp = data.find("\"token\"");
    if (tp != std::string::npos) {
        size_t q1 = data.find('"', data.find(':', tp) + 1);
        if (q1 != std::string::npos) {
            size_t q2 = data.find('"', q1 + 1);
            if (q2 != std::string::npos) g_token = data.substr(q1 + 1, q2 - q1 - 1);
        }
    }
    size_t lp = data.find("\"log\"");
    if (lp != std::string::npos) {
        size_t q1 = data.find('"', data.find(':', lp) + 1);
        if (q1 != std::string::npos) {
            size_t q2 = data.find('"', q1 + 1);
            if (q2 != std::string::npos) {
                std::string lpth = data.substr(q1 + 1, q2 - q1 - 1);
                lstrcpynA(g_log_path, lpth.c_str(), MAX_PATH);
            }
        }
    }
    return true;
}

static DWORD WINAPI init_thread(LPVOID) {
    read_config();
    g_started_ms = GetTickCount64();
    logf("mw_bridge loaded pid=%lu port=%u", (unsigned long)GetCurrentProcessId(), (unsigned)g_port);
    g_slot.ev = CreateEventW(nullptr, TRUE, FALSE, nullptr);
    install_hooks();
    setup_window_hook();
    server_thread(nullptr);
    return 0;
}

// Exported for SetWindowsHookEx injection: if LoadLibraryW / LdrLoadDll are hooked by the
// game's guard, the helper installs a WH_GETMESSAGE hook; Windows' own loader then maps this
// DLL into the game process and calls this stub from the game's UI thread message pump.
extern "C" __declspec(dllexport) LRESULT CALLBACK MwBridgeHookProc(int nCode, WPARAM wParam, LPARAM lParam) {
    return CallNextHookEx(nullptr, nCode, wParam, lParam);
}

// The helper process LoadLibrary()s this DLL just to get an HMODULE for SetWindowsHookEx, so
// only start the bridge when we are actually inside the game (or explicitly allowed by env).
static bool is_game_process() {
    if (getenv("MW_BRIDGE_ALLOW_ANY")) return true;
    char exe[MAX_PATH] = {0};
    if (!GetModuleFileNameA(nullptr, exe, MAX_PATH)) return false;
    const char* base = strrchr(exe, '\\');
    base = base ? base + 1 : exe;
    return lstrcmpiA(base, "MiniGameApp.exe") == 0;
}

BOOL WINAPI DllMain(HINSTANCE hinst, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_ATTACH) {
        g_self = hinst;
        DisableThreadLibraryCalls(hinst);
        if (!is_game_process()) return TRUE;
        HANDLE th = CreateThread(nullptr, 0, init_thread, nullptr, 0, nullptr);
        if (th) CloseHandle(th);
    }
    return TRUE;
}
