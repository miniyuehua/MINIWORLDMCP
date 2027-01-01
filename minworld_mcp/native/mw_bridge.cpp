// MiniWorld MCP native bridge (x64, dev-mode only) — v2
// Injected into MiniGameApp.exe to expose a localhost structured IO port. Loopback only, token gated.
//
// Endpoints (all JSON):
//   GET  /health                 -> bridge status / counters / features
//   GET  /state                  -> lua_State capture status
//   GET  /modules                -> loaded module list of this process
//   GET  /capabilities           -> protocol + endpoint/feature self-description
//   GET  /logs?since&limit&level&event -> queryable in-memory operation log ring (seq cursor)
//   GET  /stream?since&wait_ms&limit&types&level -> long-poll event stream (watcher state changes included)
//   GET  /api?path=&prefix=&depth=&limit= -> reflect Lua globals/tables (API discovery without 7800)
//   GET  /rtti[?name=X]      -> RTTI class index (vtable RVAs, version-independent; disk-only scan)
//   GET  /objects?name=X     -> heap scan for live instances (vtable-pointer match, SEH-guarded, read-only)
//   GET  /probe?addr=X&read=N -> arbitrary read-only memory read via RPM(self) (crash-safe)
//   GET  /callv?obj=X&name=Class&slot=N[&coord=X,Y,Z][&arg2=..&arg3=..&arg4=..&arg5=..]
//                           -> direct native call func(obj,...) -> rax (L1 payoff, vetted slots only)
//   POST /lua    {"code":"...","session":"repl","timeout_ms":5000}
//   POST /batch  {"items":[{"code":"...","label":".."}],"session":"..","timeout_ms":..}
//   POST /block_write {"obj":"0x..","name":"World","slot":85,"src":3,"items":[...]} -> batched native write
//   POST /session/reset {"session":"name"} | {"all":true}
//   POST /log    {"level":"info","event":"note","msg":"..","detail":".."}  -> append agent log entry
//   GET  /watch  -> list state probes + current snapshots
//   POST /watch  {"name":"player","code":"return {...}","interval_ms":500,"timeout_ms":300}
//   POST /unwatch {"name":"player"} | {"all":true}
//   POST /wait   {"code":"return cond","timeout_ms":8000,"interval_ms":150} -> block until truthy
//
// The lua_State* is captured by IAT-hooking lua51.dll imports (lua_pcall / luaL_loadstring /
// luaL_loadbuffer / lua_resume / lua_gettop) in every loaded module that links the LuaJIT DLL.
// Execution is marshalled onto the game UI thread through a subclassed WndProc (WM_APP message).
// Sessions are isolated Lua environments kept in the Lua registry (metatable __index=_G), never in
// _G, so deployed helper libraries do not leak into map save data. A count hook guards long-running
// snippets with a wall-clock deadline (only while the bridge's own pcall is active).

#define WIN32_LEAN_AND_MEAN
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <psapi.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cctype>
#include <cerrno>
#include <cmath>
#include <cstdarg>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <functional>
#include <map>
#include <memory>
#include <mutex>
#include <set>
#include <string>
#include <utility>
#include <vector>

// ---------------------------------------------------------------- lua types / api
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
#define LUA_REGISTRYINDEX (-10000)
#define LUA_GLOBALSINDEX (-10002)
#define LUA_MASKCALL_ 1
#define LUA_MASKRET_ 2
#define LUA_MASKLINE_ 4
#define LUA_MASKCOUNT_ 8
#define LUA_HOOKCALL_ 0
#define LUA_HOOKRET_ 1
#define LUA_HOOKLINE_ 2
#define LUA_HOOKCOUNT_ 3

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
typedef void (*fn_lua_setfenv)(lua_State*, int);
typedef int (*fn_lua_getfield)(lua_State*, int, const char*);
typedef void (*fn_lua_setfield)(lua_State*, int, const char*);
typedef void (*fn_lua_pushstring)(lua_State*, const char*);
typedef void (*fn_lua_pushvalue)(lua_State*, int);
typedef void (*fn_lua_createtable)(lua_State*, int, int);
typedef void (*fn_lua_setmetatable)(lua_State*, int);
typedef void (*fn_lua_hook)(lua_State*, void*);
typedef void (*fn_lua_sethook)(lua_State*, void*, int, int);
typedef void* (*fn_lua_gethook)(lua_State*);
typedef int (*fn_lua_gethookmask)(lua_State*);
typedef int (*fn_lua_gethookcount)(lua_State*);
typedef int (*fn_lua_error)(lua_State*);
typedef void (*fn_lua_remove)(lua_State*, int);
typedef const void* (*fn_lua_topointer)(lua_State*, int);
typedef void (*fn_lua_rawget)(lua_State*, int);
typedef void (*fn_lua_rawset)(lua_State*, int);
typedef void (*fn_lua_settable)(lua_State*, int);
typedef void (*fn_lua_rawgeti)(lua_State*, int, int);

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
static fn_lua_setfenv p_lua_setfenv = nullptr;
static fn_lua_getfield p_lua_getfield = nullptr;
static fn_lua_setfield p_lua_setfield = nullptr;
static fn_lua_pushstring p_lua_pushstring = nullptr;
static fn_lua_pushvalue p_lua_pushvalue = nullptr;
static fn_lua_createtable p_lua_createtable = nullptr;
static fn_lua_setmetatable p_lua_setmetatable = nullptr;
static fn_lua_sethook p_lua_sethook = nullptr;
static fn_lua_gethook p_lua_gethook = nullptr;
static fn_lua_gethookmask p_lua_gethookmask = nullptr;
static fn_lua_gethookcount p_lua_gethookcount = nullptr;
static fn_lua_error p_lua_error = nullptr;
static fn_lua_remove p_lua_remove = nullptr;
static fn_lua_topointer p_lua_topointer = nullptr;
static fn_lua_rawget p_lua_rawget = nullptr;
static fn_lua_rawset p_lua_rawset = nullptr;
static fn_lua_settable p_lua_settable = nullptr;
static fn_lua_rawgeti p_lua_rawgeti = nullptr;

static const char* BRIDGE_VERSION = "2.7.8";

static HMODULE g_self = nullptr;
static std::atomic<lua_State*> g_L{nullptr};
static std::atomic<DWORD> g_lua_tid{0};  // v2.7.7: thread id that actually executes lua_pcall/lua_resume
static std::atomic<int> g_capture_count{0};
static std::atomic<long> g_lua_calls{0};
static std::atomic<long> g_lua_errors{0};
static std::atomic<long> g_req_count{0};
static unsigned __int64 g_started_ms = 0;
static char g_config_path[MAX_PATH] = {0};
static char g_log_path[MAX_PATH] = {0};
static std::atomic<unsigned long long> g_lua_deadline_ms{0};
// Hook chaining state: while a /lua execution installs the wall-clock guard, the game's own
// hook (if any) is preserved and forwarded so the timeout wall no longer depends on gethook==nullptr.
static std::atomic<void*> g_prev_hook{nullptr};
static std::atomic<int> g_prev_mask{0};
// Distinct lua_States seen by the IAT hooks (bounded to avoid capture-event storms when the game
// switches between multiple Lua states on every lua_gettop call).
#define MW_MAX_SEEN_STATES 8
static std::atomic<lua_State*> g_seen_states[MW_MAX_SEEN_STATES];
static std::atomic<int> g_seen_count{0};
static std::atomic<unsigned long long> g_last_capture_event_ms{0};

// Optional explicit config path supplied by the injector before the entry point runs.
// Manual-mapped DLLs are absent from the PEB loader list, so GetModuleFileNameA(g_self) fails;
// the injector calls this export (no CRT dependency, safe to run before DllMainCRTStartup).
extern "C" __declspec(dllexport) void MwBridgeSetConfig(const char* path) {
    if (path && *path) lstrcpynA(g_config_path, path, MAX_PATH);
}

// Open a path that may contain non-ASCII characters: try UTF-8, then system ANSI codepage.
static FILE* open_file_any(const char* path, const wchar_t* wmode, const char* cmode) {
    if (!path || !*path) return nullptr;
    wchar_t wbuf[MAX_PATH * 2] = {0};
    if (MultiByteToWideChar(CP_UTF8, 0, path, -1, wbuf, MAX_PATH * 2) > 0) {
        FILE* f = _wfopen(wbuf, wmode);
        if (f) return f;
    }
    if (MultiByteToWideChar(CP_ACP, 0, path, -1, wbuf, MAX_PATH * 2) > 0) {
        FILE* f = _wfopen(wbuf, wmode);
        if (f) return f;
    }
    return fopen(path, cmode);
}

// Minimal JSON string field reader with escape handling (\\, \", \/, \n, \r, \t).
static bool json_string_field(const std::string& src, const char* key, std::string& out) {
    std::string pat = std::string("\"") + key + "\"";
    size_t p = src.find(pat);
    if (p == std::string::npos) return false;
    size_t c = src.find(':', p + pat.size());
    if (c == std::string::npos) return false;
    size_t q1 = src.find('"', c + 1);
    if (q1 == std::string::npos) return false;
    std::string val;
    for (size_t i = q1 + 1; i < src.size(); ++i) {
        char ch = src[i];
        if (ch == '"') { out = val; return true; }
        if (ch == '\\' && i + 1 < src.size()) {
            char e = src[++i];
            switch (e) {
                case 'n': val += '\n'; break;
                case 'r': val += '\r'; break;
                case 't': val += '\t'; break;
                case 'b': val += '\b'; break;
                case 'f': val += '\f'; break;
                default: val += e; break;
            }
        } else {
            val += ch;
        }
    }
    return false;
}

// ---------------------------------------------------------------- file log + in-memory event ring
static std::mutex g_log_mu;
static FILE* g_log_fp = nullptr;
static std::string g_log_fp_path;
static void logf(const char* fmt, ...) {
    char line[1024];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(line, sizeof(line), fmt, ap);
    va_end(ap);
    std::lock_guard<std::mutex> lk(g_log_mu);
    if (g_log_path[0]) {
        if (!g_log_fp || g_log_fp_path != g_log_path) {
            if (g_log_fp) { fclose(g_log_fp); g_log_fp = nullptr; }
            g_log_fp = open_file_any(g_log_path, L"ab", "ab");
            g_log_fp_path = g_log_fp ? g_log_path : "";
        }
        if (g_log_fp) {
            SYSTEMTIME st;
            GetLocalTime(&st);
            fprintf(g_log_fp, "[%02d:%02d:%02d.%03d] %s\n", st.wHour, st.wMinute, st.wSecond, st.wMilliseconds, line);
            fflush(g_log_fp);
        }
    }
    OutputDebugStringA(line);
    OutputDebugStringA("\n");
}

enum { LVL_DEBUG = 0, LVL_INFO = 1, LVL_WARN = 2, LVL_ERROR = 3 };
static const size_t MAX_EVENT_RING = 2048;

struct LogEntry {
    long long seq = 0;
    unsigned long long ts_ms = 0;
    int level = LVL_INFO;
    std::string event;
    std::string msg;
    std::string detail;
    double elapsed_ms = -1.0;
    std::string data;  // optional raw JSON payload (state stream samples)
};
static std::mutex g_evt_mu;
static std::condition_variable g_evt_cv;
static std::deque<LogEntry> g_evt;
static long long g_evt_seq = 0;

static unsigned long long now_epoch_ms() {
    FILETIME ft;
    GetSystemTimeAsFileTime(&ft);
    ULARGE_INTEGER u;
    u.LowPart = ft.dwLowDateTime;
    u.HighPart = ft.dwHighDateTime;
    // 100ns ticks since 1601-01-01 -> unix epoch milliseconds
    return (u.QuadPart / 10000ULL) - 11644473600000ULL;
}

static const char* level_name(int lvl) {
    switch (lvl) {
        case LVL_ERROR: return "error";
        case LVL_WARN: return "warn";
        case LVL_DEBUG: return "debug";
        default: return "info";
    }
}

static std::string json_escape(const std::string& s);

static long long record_event(int level, const std::string& event, const std::string& msg,
                              const std::string& detail = "", double elapsed_ms = -1.0,
                              const std::string& data = "") {
    LogEntry e;
    e.ts_ms = now_epoch_ms();
    e.level = level;
    e.event = event;
    e.msg = msg;
    e.detail = detail;
    e.elapsed_ms = elapsed_ms;
    e.data = data;
    long long seq = 0;
    {
        std::lock_guard<std::mutex> lk(g_evt_mu);
        e.seq = ++g_evt_seq;
        seq = e.seq;
        g_evt.push_back(e);
        while (g_evt.size() > MAX_EVENT_RING) g_evt.pop_front();
    }
    g_evt_cv.notify_all();
    std::string line = "[" + event + "/" + level_name(level) + "] " + msg;
    if (!detail.empty()) line += " | " + detail;
    if (line.size() > 900) line.resize(900);
    logf("%s", line.c_str());
    return seq;
}

static std::string log_entry_json(const LogEntry& e) {
    std::string s = "{\"seq\":";
    s += std::to_string(e.seq);
    s += ",\"ts\":";
    s += std::to_string(e.ts_ms);
    s += ",\"level\":\"";
    s += level_name(e.level);
    s += "\",\"event\":\"";
    s += json_escape(e.event);
    s += "\",\"msg\":\"";
    s += json_escape(e.msg);
    s += "\"";
    if (!e.detail.empty()) {
        s += ",\"detail\":\"";
        s += json_escape(e.detail);
        s += "\"";
    }
    if (e.elapsed_ms >= 0) {
        char b[32];
        snprintf(b, sizeof(b), "%.2f", e.elapsed_ms);
        s += ",\"elapsed_ms\":";
        s += b;
    }
    if (!e.data.empty()) {
        s += ",\"data\":";
        s += e.data;  // already valid JSON
    }
    s += "}";
    return s;
}

// ---------------------------------------------------------------- lua capture (IAT hooks)
// The game alternates between several lua_States and calls lua_gettop very frequently. Updating
// g_L on every switch is required for /lua to reach the currently active state, but emitting a
// capture event / incrementing the distinct-state counter each time floods the event ring and disk
// log (155k+ events / 25MB observed). Only newly seen lua_State pointers are counted, and capture
// events are additionally throttled to at most one per second.
static void note_capture(lua_State* L, const char* via) {
    if (!L) return;
    bool seen = false;
    int n = g_seen_count.load();
    if (n > MW_MAX_SEEN_STATES) n = MW_MAX_SEEN_STATES;
    for (int i = 0; i < n; ++i) {
        if (g_seen_states[i].load() == L) { seen = true; break; }
    }
    if (!seen) {
        int idx = g_seen_count.fetch_add(1);
        if (idx < MW_MAX_SEEN_STATES) {
            g_seen_states[idx].store(L);
            g_capture_count++;
            unsigned long long now = GetTickCount64();
            unsigned long long last = g_last_capture_event_ms.load();
            if (now - last >= 1000 && g_last_capture_event_ms.compare_exchange_strong(last, now)) {
                record_event(LVL_INFO, "capture", std::string("lua_State captured via ") + via, "");
            }
        }
    }
}

extern "C" {
static int __cdecl hook_lua_pcall(lua_State* L, int nargs, int nresults, int errfunc) {
    if (L && g_L.load() != L) { g_L.store(L); note_capture(L, "lua_pcall"); }
    g_lua_tid.store(GetCurrentThreadId());
    g_lua_calls++;
    return p_lua_pcall(L, nargs, nresults, errfunc);
}
static int __cdecl hook_luaL_loadstring(lua_State* L, const char* s) {
    if (L && g_L.load() != L) { g_L.store(L); note_capture(L, "luaL_loadstring"); }
    g_lua_calls++;
    return p_luaL_loadstring(L, s);
}
static int __cdecl hook_luaL_loadbuffer(lua_State* L, const char* buff, size_t sz, const char* name) {
    if (L && g_L.load() != L) { g_L.store(L); note_capture(L, "luaL_loadbuffer"); }
    g_lua_calls++;
    return p_luaL_loadbuffer(L, buff, sz, name);
}
static int __cdecl hook_lua_resume(lua_State* L, lua_State* from, int nargs) {
    if (L && g_L.load() != L) { g_L.store(L); note_capture(L, "lua_resume"); }
    g_lua_tid.store(GetCurrentThreadId());
    g_lua_calls++;
    return p_lua_resume(L, from, nargs);
}
static int __cdecl hook_lua_gettop(lua_State* L) {
    if (L && g_L.load() != L) { g_L.store(L); note_capture(L, "lua_gettop"); }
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
            if (!repl) continue;
            if ((void*)thunk->u1.Function == repl) continue;  // already patched
            DWORD old = 0;
            if (VirtualProtect(thunk, sizeof(void*), PAGE_READWRITE, &old)) {
                thunk->u1.Function = (ULONG_PTR)repl;
                VirtualProtect(thunk, sizeof(void*), old, &old);
                logf("IAT patched %s!%s in module %p", dll, (const char*)ibn->Name, (void*)mod);
            }
        }
    }
}

static void install_hooks() {
    HMODULE lua = GetModuleHandleA("lua51.dll");
    if (!lua) lua = GetModuleHandleA("luajit.dll");
    if (!lua) return;  // caller retries from watch_thread
    if (!p_lua_pcall) {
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
        p_lua_setfenv = (fn_lua_setfenv)GetProcAddress(lua, "lua_setfenv");
        p_lua_getfield = (fn_lua_getfield)GetProcAddress(lua, "lua_getfield");
        p_lua_setfield = (fn_lua_setfield)GetProcAddress(lua, "lua_setfield");
        p_lua_pushstring = (fn_lua_pushstring)GetProcAddress(lua, "lua_pushstring");
        p_lua_pushvalue = (fn_lua_pushvalue)GetProcAddress(lua, "lua_pushvalue");
        p_lua_createtable = (fn_lua_createtable)GetProcAddress(lua, "lua_createtable");
        p_lua_setmetatable = (fn_lua_setmetatable)GetProcAddress(lua, "lua_setmetatable");
        p_lua_sethook = (fn_lua_sethook)GetProcAddress(lua, "lua_sethook");
        p_lua_gethook = (fn_lua_gethook)GetProcAddress(lua, "lua_gethook");
        p_lua_gethookmask = (fn_lua_gethookmask)GetProcAddress(lua, "lua_gethookmask");
        p_lua_gethookcount = (fn_lua_gethookcount)GetProcAddress(lua, "lua_gethookcount");
        p_lua_error = (fn_lua_error)GetProcAddress(lua, "lua_error");
        p_lua_remove = (fn_lua_remove)GetProcAddress(lua, "lua_remove");
        p_lua_topointer = (fn_lua_topointer)GetProcAddress(lua, "lua_topointer");
        p_lua_rawget = (fn_lua_rawget)GetProcAddress(lua, "lua_rawget");
        p_lua_rawset = (fn_lua_rawset)GetProcAddress(lua, "lua_rawset");
        p_lua_settable = (fn_lua_settable)GetProcAddress(lua, "lua_settable");
        p_lua_rawgeti = (fn_lua_rawgeti)GetProcAddress(lua, "lua_rawgeti");
        logf("lua api resolved: pcall=%p loadbuffer=%p setfenv=%p sethook=%p",
             (void*)p_lua_pcall, (void*)p_luaL_loadbuffer, (void*)p_lua_setfenv, (void*)p_lua_sethook);
    }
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

static std::string num2(double v) {
    char b[32];
    snprintf(b, sizeof(b), "%.2f", v);
    return b;
}

static int clamp_int(int v, int lo, int hi) { return v < lo ? lo : (v > hi ? hi : v); }

static std::string trunc_str(const std::string& s, size_t max_len) {
    if (s.size() <= max_len) return s;
    return s.substr(0, max_len) + "...";
}

static std::string code_digest(const std::string& code, size_t max_len = 160) {
    std::string out;
    out.reserve(max_len + 4);
    bool prev_space = false;
    for (char c : code) {
        if (c == '\n' || c == '\r' || c == '\t') c = ' ';
        if (c == ' ') {
            if (prev_space) continue;
            prev_space = true;
        } else {
            prev_space = false;
        }
        out += c;
        if (out.size() >= max_len) { out += "..."; break; }
    }
    return out;
}

// ---------------------------------------------------------------- minimal JSON parser (request bodies)
struct JVal {
    enum Type { NUL = 0, BOOL, NUM, STR, ARR, OBJ } type = NUL;
    bool b = false;
    double num = 0;
    std::string str;
    std::vector<JVal> arr;
    std::vector<std::pair<std::string, JVal>> obj;

    const JVal* get(const char* k) const {
        if (type != OBJ) return nullptr;
        for (const auto& kv : obj) if (kv.first == k) return &kv.second;
        return nullptr;
    }
    std::string s(const char* k, const std::string& def = "") const {
        const JVal* v = get(k);
        return (v && v->type == STR) ? v->str : def;
    }
    int i(const char* k, int def = 0) const {
        const JVal* v = get(k);
        return (v && v->type == NUM) ? (int)v->num : def;
    }
    bool flag(const char* k, bool def = false) const {
        const JVal* v = get(k);
        return (v && v->type == BOOL) ? v->b : def;
    }
};

struct JsonParser {
    const std::string& s;
    size_t p = 0;
    explicit JsonParser(const std::string& src) : s(src) {}
    void ws() {
        while (p < s.size() && (s[p] == ' ' || s[p] == '\t' || s[p] == '\n' || s[p] == '\r')) p++;
    }
    static void append_utf8(std::string& out, unsigned cp) {
        if (cp < 0x80) out += (char)cp;
        else if (cp < 0x800) { out += (char)(0xC0 | (cp >> 6)); out += (char)(0x80 | (cp & 0x3F)); }
        else { out += (char)(0xE0 | (cp >> 12)); out += (char)(0x80 | ((cp >> 6) & 0x3F)); out += (char)(0x80 | (cp & 0x3F)); }
    }
    bool parse_string(std::string& out) {
        if (p >= s.size() || s[p] != '"') return false;
        p++;
        out.clear();
        while (p < s.size()) {
            char c = s[p++];
            if (c == '"') return true;
            if (c != '\\') { out += c; continue; }
            if (p >= s.size()) return false;
            char e = s[p++];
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
                    if (p + 4 > s.size()) return false;
                    unsigned cp = 0;
                    for (int i = 0; i < 4; ++i) {
                        char h = s[p + i];
                        cp <<= 4;
                        if (h >= '0' && h <= '9') cp |= (unsigned)(h - '0');
                        else if (h >= 'a' && h <= 'f') cp |= (unsigned)(h - 'a' + 10);
                        else if (h >= 'A' && h <= 'F') cp |= (unsigned)(h - 'A' + 10);
                        else return false;
                    }
                    p += 4;
                    // surrogate pair
                    if (cp >= 0xD800 && cp <= 0xDBFF && p + 6 <= s.size() && s[p] == '\\' && s[p + 1] == 'u') {
                        unsigned lo = 0;
                        for (int i = 0; i < 4; ++i) {
                            char h = s[p + 2 + i];
                            lo <<= 4;
                            if (h >= '0' && h <= '9') lo |= (unsigned)(h - '0');
                            else if (h >= 'a' && h <= 'f') lo |= (unsigned)(h - 'a' + 10);
                            else if (h >= 'A' && h <= 'F') lo |= (unsigned)(h - 'A' + 10);
                            else { lo = 0xFFFFFFFF; break; }
                        }
                        if (lo != 0xFFFFFFFF) {
                            p += 6;
                            cp = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00);
                        }
                    }
                    if (cp >= 0x10000) {
                        append_utf8(out, 0xF0 | ((cp >> 18) & 0x07));
                        out += (char)(0x80 | ((cp >> 12) & 0x3F));
                        out += (char)(0x80 | ((cp >> 6) & 0x3F));
                        out += (char)(0x80 | (cp & 0x3F));
                    } else {
                        append_utf8(out, cp);
                    }
                    break;
                }
                default: out += e;
            }
        }
        return false;
    }
    bool value(JVal& out, int depth) {
        if (depth > 40) return false;
        ws();
        if (p >= s.size()) return false;
        char c = s[p];
        if (c == '{') {
            p++;
            out.type = JVal::OBJ;
            ws();
            if (p < s.size() && s[p] == '}') { p++; return true; }
            for (;;) {
                ws();
                std::string key;
                if (!parse_string(key)) return false;
                ws();
                if (p >= s.size() || s[p] != ':') return false;
                p++;
                JVal v;
                if (!value(v, depth + 1)) return false;
                out.obj.emplace_back(std::move(key), std::move(v));
                ws();
                if (p >= s.size()) return false;
                if (s[p] == ',') { p++; continue; }
                if (s[p] == '}') { p++; return true; }
                return false;
            }
        }
        if (c == '[') {
            p++;
            out.type = JVal::ARR;
            ws();
            if (p < s.size() && s[p] == ']') { p++; return true; }
            for (;;) {
                JVal v;
                if (!value(v, depth + 1)) return false;
                out.arr.push_back(std::move(v));
                ws();
                if (p >= s.size()) return false;
                if (s[p] == ',') { p++; continue; }
                if (s[p] == ']') { p++; return true; }
                return false;
            }
        }
        if (c == '"') {
            out.type = JVal::STR;
            return parse_string(out.str);
        }
        if (s.compare(p, 4, "true") == 0) { p += 4; out.type = JVal::BOOL; out.b = true; return true; }
        if (s.compare(p, 5, "false") == 0) { p += 5; out.type = JVal::BOOL; out.b = false; return true; }
        if (s.compare(p, 4, "null") == 0) { p += 4; out.type = JVal::NUL; return true; }
        if (c == '-' || (c >= '0' && c <= '9')) {
            char* end = nullptr;
            out.num = strtod(s.c_str() + p, &end);
            if (end == s.c_str() + p) return false;
            p = (size_t)(end - s.c_str());
            out.type = JVal::NUM;
            return true;
        }
        return false;
    }
};

static bool parse_json(const std::string& body, JVal& out) {
    JsonParser jp(body);
    if (!jp.value(out, 0)) return false;
    jp.ws();
    return jp.p == body.size();
}

// ---------------------------------------------------------------------------
// Runtime feature flags (v2.4): every controllable endpoint group can be toggled
// live via GET/POST /config and survives bridge reloads through a sidecar file
// (native_bridge_features.json next to the resolved main config).
// /health, /state and /capabilities are diagnostics and always stay enabled.
static std::mutex g_feat_mu;
static std::map<std::string, bool> g_features = {
    {"lua", true}, {"batch", true}, {"wait", true}, {"watch", true}, {"stream", true},
    {"logs", true}, {"api", true}, {"modules", true}, {"session", true}, {"config", true},
    {"rtti", true}, {"objects", true}, {"probe", true}, {"callv", true}, {"block_write", true},
    {"callv_unvetted", false},  // v2.7.6: deny unvetted slots by default (crash-tested)
};
static char g_features_path[MAX_PATH] = {0};  // sidecar persist file (derived from config dir)

static bool feat_enabled(const std::string& name) {
    std::lock_guard<std::mutex> lk(g_feat_mu);
    auto it = g_features.find(name);
    return it == g_features.end() ? true : it->second;
}

static void feat_set(const std::string& name, bool on) {
    std::lock_guard<std::mutex> lk(g_feat_mu);
    g_features[name] = on;
}

// Caller must hold g_feat_mu. APPENDS {"lua":true,...} to out (sorted by map order, stable).
static void features_json_locked(std::string& out) {
    out += "{";
    bool first = true;
    for (const auto& kv : g_features) {
        if (!first) out += ",";
        first = false;
        out += "\"" + kv.first + "\":" + (kv.second ? "true" : "false");
    }
    out += "}";
}

static std::string feature_guard_json(const std::string& name) {
    return "{\"ok\":false,\"error\":\"feature_disabled\",\"feature\":\"" + name +
           "\",\"hint\":\"POST /config {\\\"features\\\":{\\\"" + name + "\\\":true}} to re-enable\",\"version\":\"" +
           BRIDGE_VERSION + "\"}";
}

// Config-dir paths may arrive as UTF-8 (via MwBridgeSetConfig from the injector) or as ANSI/GBK
// (via Win32 discovery). Convert to valid UTF-8 for JSON responses (CP_UTF8 first with strict
// validation, then system ANSI codepage).
static std::string path_json_utf8(const char* p) {
    if (!p || !*p) return "\"\"";
    wchar_t w[MAX_PATH * 2] = {0};
    int n = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, p, -1, w, MAX_PATH * 2);
    if (n <= 0) n = MultiByteToWideChar(CP_ACP, 0, p, -1, w, MAX_PATH * 2);
    if (n <= 0) return "\"" + json_escape(std::string(p)) + "\"";
    char u[MAX_PATH * 4] = {0};
    int m = WideCharToMultiByte(CP_UTF8, 0, w, -1, u, sizeof(u), nullptr, nullptr);
    if (m <= 0) return "\"" + json_escape(std::string(p)) + "\"";
    return "\"" + json_escape(std::string(u)) + "\"";
}

static void persist_features_locked() {
    if (!g_features_path[0]) return;
    std::string body = std::string("{\"ok\":true,\"version\":\"") + BRIDGE_VERSION + "\",\"features\":";
    features_json_locked(body);
    body += "}";
    FILE* f = open_file_any(g_features_path, L"wb", "wb");
    if (!f) { record_event(LVL_WARN, "config", std::string("persist features failed: ") + g_features_path); return; }
    fwrite(body.data(), 1, body.size(), f);
    fclose(f);
}

static void apply_features_json(const std::string& data) {
    JVal j;
    if (!parse_json(data, j) || j.type != JVal::OBJ) return;
    const JVal* feats = j.get("features");
    if (!feats || feats->type != JVal::OBJ) return;
    std::lock_guard<std::mutex> lk(g_feat_mu);
    for (const auto& kv : feats->obj) {
        bool on;
        if (kv.second.type == JVal::BOOL) on = kv.second.b;
        else if (kv.second.type == JVal::NUM) on = kv.second.num != 0;
        else continue;
        g_features[kv.first] = on;
    }
}

// ---------------------------------------------------------------- lua value -> json
static void json_value(lua_State* L, int idx, std::string& out, int depth) {
    int t = p_lua_type(L, idx);
    switch (t) {
        case LUA_TNIL: out += "null"; break;
        case LUA_TBOOLEAN: out += p_lua_toboolean(L, idx) ? "true" : "false"; break;
        case LUA_TNUMBER: {
            double d = (double)p_lua_tonumber(L, idx);
            if (!std::isfinite(d)) {
                if (d != d) out += "null";
                else out += (d > 0 ? "\"inf\"" : "\"-inf\"");
                break;
            }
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
            if (depth >= 4) { out += "\"<table>\""; break; }
            int absidx = idx < 0 ? (p_lua_gettop(L) + idx + 1) : idx;
            // Emit tables whose keys are exactly 1..n as JSON arrays (LLM-friendly for lists).
            // Mixed/keyed tables stay JSON objects so no data is silently dropped.
            int total = 0, maxk = 0;
            bool pure_array = (p_lua_rawgeti != nullptr);
            if (pure_array) {
                int saved_top = p_lua_gettop(L);
                p_lua_pushnil(L);
                while (p_lua_next(L, absidx) != 0) {
                    ++total;
                    int kt = p_lua_type(L, -2);
                    if (kt != LUA_TNUMBER) { pure_array = false; }
                    else {
                        double kd = (double)p_lua_tonumber(L, -2);
                        if (kd == (double)(long long)kd && kd >= 1.0 && kd <= 200.0) {
                            if ((int)kd > maxk) maxk = (int)kd;
                        } else {
                            pure_array = false;
                        }
                    }
                    p_lua_settop(L, -2);  // pop value, keep key
                    if (total > 200) { pure_array = false; break; }
                }
                p_lua_settop(L, saved_top);  // drop any leftover key on early break
                if (maxk != total) pure_array = false;
            }
            if (pure_array && total > 0) {
                out += "[";
                for (int i = 1; i <= total; ++i) {
                    if (i > 1) out += ",";
                    p_lua_rawgeti(L, absidx, i);
                    json_value(L, -1, out, depth + 1);
                    p_lua_settop(L, -2);  // pop rawgeti result
                }
                out += "]";
                break;
            }
            out += "{";
            int obj_top = p_lua_gettop(L);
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
                p_lua_settop(L, -2);  // pop value, keep key
                if (++count >= 80) break;
            }
            p_lua_settop(L, obj_top);  // drop leftover key on early break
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

static std::string make_error_json(const char* stage, const std::string& err) {
    return std::string("{\"ok\":false,\"stage\":\"") + stage + "\",\"error\":\"" + json_escape(err) + "\"}";
}

// ---------------------------------------------------------------- sessions + lua execution
static bool valid_session_name(const std::string& s) {
    if (s.empty() || s.size() > 32) return false;
    for (char c : s) {
        if (!(isalnum((unsigned char)c) || c == '_' || c == '-' || c == '.')) return false;
    }
    return true;
}

// Pushes the session environment table onto the stack. The environment is a fresh table whose
// metatable __index points at _G; it is stored in registry.__MW_SESSIONS[name] (never in _G).
static bool push_session_env(lua_State* L, const std::string& name, std::string& err) {
    if (!p_lua_getfield || !p_lua_setfield || !p_lua_createtable || !p_lua_setmetatable || !p_lua_setfenv ||
        !p_lua_pushvalue || !p_lua_remove) {
        err = "lua session api not available in this build";
        return false;
    }
    if (!valid_session_name(name)) {
        err = "invalid session name (allowed: [A-Za-z0-9_.-]{1,32})";
        return false;
    }
    int base = p_lua_gettop(L);
    p_lua_getfield(L, LUA_REGISTRYINDEX, "__MW_SESSIONS");  // [sessions?] at base+1
    if (p_lua_type(L, -1) != LUA_TTABLE) {
        p_lua_settop(L, base);                              // pop
        p_lua_createtable(L, 0, 4);                         // [sessions]
        p_lua_pushvalue(L, -1);
        p_lua_setfield(L, LUA_REGISTRYINDEX, "__MW_SESSIONS");
    }
    int sess_idx = base + 1;                                // absolute index of the sessions table
    p_lua_getfield(L, sess_idx, name.c_str());              // [sessions, env?]
    if (p_lua_type(L, -1) != LUA_TTABLE) {
        p_lua_settop(L, sess_idx);                          // pop non-table -> [sessions]
        p_lua_createtable(L, 0, 4);                         // [sessions, env]
        p_lua_createtable(L, 0, 1);                         // [sessions, env, meta]
        p_lua_pushvalue(L, LUA_GLOBALSINDEX);               // [sessions, env, meta, _G]
        p_lua_setfield(L, -2, "__index");                   // meta.__index = _G
        p_lua_setmetatable(L, -2);                          // setmetatable(env, meta)
        p_lua_pushvalue(L, -1);                             // [sessions, env, env]
        p_lua_setfield(L, sess_idx, name.c_str());          // sessions[name] = env (pops copy)
    }
    p_lua_remove(L, sess_idx);                              // [env]
    return true;
}

static bool hook_event_matches(int mask, int event) {
    switch (event) {
        case LUA_HOOKCALL_: return (mask & LUA_MASKCALL_) != 0;
        case LUA_HOOKRET_: return (mask & LUA_MASKRET_) != 0;
        case LUA_HOOKLINE_: return (mask & LUA_MASKLINE_) != 0;
        case LUA_HOOKCOUNT_: return (mask & LUA_MASKCOUNT_) != 0;
        default: return (mask & (LUA_MASKCALL_ | LUA_MASKRET_)) != 0;  // tailcall/tailret
    }
}

// Wall-clock guard chained with the game's existing debug hook (if any): forwards the original
// hook for its own events and only raises a Lua error once the deadline has passed.
static void __cdecl lua_timeout_hook(lua_State* L, void* ar) {
    unsigned long long dl = g_lua_deadline_ms.load();
    if (dl && GetTickCount64() > dl) {
        g_lua_deadline_ms.store(0);
        if (p_lua_pushstring && p_lua_error) {
            p_lua_pushstring(L, "mw_bridge: lua execution timeout");
            p_lua_error(L);
        }
        return;
    }
    void* prev = g_prev_hook.load();
    int mask = g_prev_mask.load();
    if (prev && ar) {
        int event = *(const int*)ar;  // lua_Debug.event is the first field in Lua 5.1 / LuaJIT
        if (hook_event_matches(mask, event)) {
            ((fn_lua_hook)prev)(L, ar);
        }
    }
}

// Extract the line number from Lua error messages. LuaJIT renders the "=mw_bridge" chunkname
// short ("mw_bridge:2: msg"); Lua 5.1 keeps the full form ("[string \"=mw_bridge\"]:2: msg").
static int parse_error_line(const std::string& msg) {
    size_t p = std::string::npos;
    size_t a1 = msg.find("\"]:");
    if (a1 != std::string::npos) p = a1 + 3;
    else {
        size_t a2 = msg.find("mw_bridge:");
        if (a2 != std::string::npos) p = a2 + 10;
    }
    if (p == std::string::npos || p >= msg.size()) return 0;
    int val = 0, n = 0;
    while (p < msg.size() && msg[p] >= '0' && msg[p] <= '9') { val = val * 10 + (msg[p] - '0'); ++p; ++n; }
    return n ? val : 0;
}

struct ExecOutcome {
    std::string json;
    bool ok = false;
    bool truthy = false;  // first return value is truthy (used by /wait)
    std::string summary;
    // High-density metadata (v2.4): surfaced by /lua and /batch when detail=full.
    int count = -1;             // number of returned values
    bool hooked = false;        // wall-clock timeout guard was armed
    long long lua_mem_kb = -1;  // collectgarbage("count") after execution
    int error_line = 0;         // parsed from "[string \"=mw_bridge\"]:N:" messages
    std::string session;        // session name used for this execution
};

static ExecOutcome run_lua_ex(lua_State* L, const std::string& code, const std::string& session, int timeout_ms) {
    ExecOutcome oc;
    if (!L) {
        oc.json = make_error_json("state", "no lua state captured yet");
        oc.summary = "no lua state captured";
        g_lua_errors++;
        return oc;
    }
    if (!p_luaL_loadbuffer || !p_lua_pcall || !p_lua_gettop || !p_lua_settop || !p_lua_type) {
        oc.json = make_error_json("api", "lua api not resolved");
        oc.summary = "lua api not resolved";
        g_lua_errors++;
        return oc;
    }
    p_lua_checkstack(L, 48);
    int top = p_lua_gettop(L);
    std::string wrapped = "local __mw_fn = function()\n" + code + "\nend\nreturn __mw_fn()";
    int st = p_luaL_loadbuffer(L, wrapped.data(), wrapped.size(), "=mw_bridge");
    if (st != 0) {
        size_t len = 0;
        const char* e = p_lua_tolstring(L, -1, &len);
        std::string msg = e ? std::string(e, len) : "load error";
        p_lua_settop(L, top);
        oc.json = make_error_json("load", msg);
        oc.summary = trunc_str("load: " + msg, 220);
        oc.session = session;
        oc.error_line = parse_error_line(msg);
        g_lua_errors++;
        return oc;
    }
    if (!session.empty()) {
        std::string serr;
        if (!push_session_env(L, session, serr)) {  // [chunk, env]
            p_lua_settop(L, top);
            oc.json = make_error_json("session", serr);
            oc.summary = trunc_str("session: " + serr, 220);
            oc.session = session;
            g_lua_errors++;
            return oc;
        }
        p_lua_setfenv(L, -2);  // pops env, sets chunk environment
    }
    oc.session = session;
    bool hook_set = false;
    void* prev_hook = nullptr;
    int prev_mask = 0, prev_count = 0;
    bool can_chain = false;
    if (timeout_ms > 0 && p_lua_sethook && p_lua_gethook) {
        prev_hook = p_lua_gethook(L);
        can_chain = prev_hook && p_lua_gethookmask && p_lua_gethookcount;
        if (can_chain) {
            prev_mask = p_lua_gethookmask(L);
            prev_count = p_lua_gethookcount(L);
        }
        int mask = LUA_MASKCOUNT_;
        int count = 20000;
        if (can_chain) {
            mask |= prev_mask;
            if ((prev_mask & LUA_MASKCOUNT_) && prev_count > 0 && prev_count < count) count = prev_count;
        }
        g_prev_hook.store(can_chain ? prev_hook : nullptr);
        g_prev_mask.store(can_chain ? prev_mask : 0);
        g_lua_deadline_ms.store(GetTickCount64() + (unsigned long long)timeout_ms);
        p_lua_sethook(L, (void*)&lua_timeout_hook, mask, count);
        hook_set = true;
    }
    oc.hooked = hook_set && timeout_ms > 0;
    st = p_lua_pcall(L, 0, LUA_MULTRET, 0);
    if (hook_set) {
        p_lua_sethook(L, can_chain ? prev_hook : nullptr, can_chain ? prev_mask : 0,
                      can_chain ? prev_count : 0);
        g_lua_deadline_ms.store(0);
        g_prev_hook.store(nullptr);
        g_prev_mask.store(0);
    }
    if (st != 0) {
        size_t len = 0;
        const char* e = p_lua_tolstring(L, -1, &len);
        std::string msg = e ? std::string(e, len) : "lua error";
        p_lua_settop(L, top);
        bool timed_out = msg.find("mw_bridge: lua execution timeout") != std::string::npos;
        oc.json = make_error_json(timed_out ? "timeout" : "runtime", msg);
        oc.summary = trunc_str((timed_out ? "timeout: " : "runtime: ") + msg, 220);
        oc.error_line = parse_error_line(msg);
        g_lua_errors++;
        return oc;
    }
    int nres = p_lua_gettop(L) - top;
    if (nres < 0) nres = 0;
    oc.truthy = nres > 0 && p_lua_toboolean(L, top + 1) != 0;
    oc.count = nres;
    char hdr[96];
    snprintf(hdr, sizeof(hdr), "{\"ok\":true,\"count\":%d,\"results\":[", nres);
    std::string out = hdr;
    for (int i = 0; i < nres; ++i) {
        if (i) out += ",";
        json_value(L, top + 1 + i, out, 0);
    }
    out += "]}";
    p_lua_settop(L, top);
    // Best-effort Lua memory probe for detail=full (failures are silent).
    if (p_lua_getfield && p_lua_pushstring && p_lua_pcall && p_lua_tonumber && p_lua_type) {
        int top2 = p_lua_gettop(L);
        p_lua_getfield(L, LUA_GLOBALSINDEX, "collectgarbage");
        p_lua_pushstring(L, "count");
        if (p_lua_pcall(L, 1, 1, 0) == 0 && p_lua_type(L, -1) == LUA_TNUMBER)
            oc.lua_mem_kb = (long long)p_lua_tonumber(L, -1);
        p_lua_settop(L, top2);
    }
    oc.ok = true;
    oc.json = out;
    char sb[48];
    snprintf(sb, sizeof(sb), "ok count=%d", nres);
    oc.summary = sb;
    return oc;
}

// ---------------------------------------------------------------- main-thread marshalling (WndProc jobs)
#define MW_WM_EXEC (WM_APP + 0x4D)

struct ExecJob {
    std::function<std::string(lua_State*)> task;
    HANDLE ev = nullptr;
    std::string result;
    std::atomic<bool> cancelled{false};
    ~ExecJob() {
        if (ev) CloseHandle(ev);
    }
};
static std::mutex g_jobs_mu;
static std::deque<std::shared_ptr<ExecJob>> g_jobs;
static std::mutex g_exec_mu;  // serializes callers (one UI-marshalled task at a time)
static std::atomic<HWND> g_hwnd{nullptr};
static WNDPROC g_orig_proc = nullptr;
static std::atomic<bool> g_rehook_needed{false};  // v2.7.7: set on WM_APP timeout to re-bind a responsive window
static std::atomic<int> g_ui_timeouts{0};

static const char* TIMEOUT_JSON = "{\"ok\":false,\"stage\":\"timeout\",\"error\":\"main thread did not process the request in time\"}";
static const char* POSTFAIL_JSON = "{\"ok\":false,\"stage\":\"post\",\"error\":\"PostMessage to game window failed\"}";

static std::atomic<DWORD> g_pump_tid{0};
static std::atomic<int> g_active_conns{0};
static const int MAX_ACTIVE_CONNS = 64;

static void pump_requests() {
    DWORD self = GetCurrentThreadId();
    DWORD expected = 0;
    if (!g_pump_tid.compare_exchange_strong(expected, self)) {
        if (expected == self) {
            // Re-entered from inside a running Lua task (e.g. the game pumped messages): defer.
            HWND h = g_hwnd.load();
            if (h) PostMessageW(h, MW_WM_EXEC, 1, 0);
        }
        // Another thread is already draining the queue; it will pick up any newly queued job.
        return;
    }
    for (;;) {
        std::shared_ptr<ExecJob> job;
        {
            std::lock_guard<std::mutex> lk(g_jobs_mu);
            if (g_jobs.empty()) break;
            job = g_jobs.front();
            g_jobs.pop_front();
        }
        if (!job || job->cancelled.load()) continue;
        lua_State* L = g_L.load();
        std::string out;
        if (job->task) out = job->task(L);
        else out = make_error_json("internal", "empty task");
        job->result = out;
        if (!job->cancelled.load() && job->ev) SetEvent(job->ev);
    }
    g_pump_tid.store(0);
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
    RECT r;
    GetWindowRect(h, &r);
    long long area = (long long)(r.right - r.left) * (long long)(r.bottom - r.top);
    if (area < 0) area = 0;
    // v2.7.8: no hard area rejection — minimized windows (area ~160x27) stay candidates;
    // area is a sort key only, Lua-thread ownership (setup_window_hook score_of) dominates.
    g_win_infos.push_back({h, area, tid});
    return TRUE;
}

static void unhook_window() {
    HWND old = g_hwnd.exchange(nullptr);
    WNDPROC orig = g_orig_proc;
    g_orig_proc = nullptr;
    if (old && orig && IsWindow(old)) {
        if ((WNDPROC)GetWindowLongPtrW(old, GWLP_WNDPROC) == &wndproc_hook) {
            SetWindowLongPtrW(old, GWLP_WNDPROC, (LONG_PTR)orig);
        }
    }
}

static bool window_pumps_messages(HWND h) {
    DWORD_PTR res = 0;
    LRESULT ok = SendMessageTimeoutW(h, WM_NULL, 0, 0, SMTO_ABORTIFHUNG | SMTO_BLOCK, 250, &res);
    return ok != 0;
}

static void setup_window_hook() {
    unhook_window();
    g_win_infos.clear();
    EnumCtx ctx{GetCurrentProcessId()};
    EnumWindows(enum_windows_cb, (LPARAM)&ctx);
    if (g_win_infos.empty()) { logf("no suitable window found for main-thread marshalling"); return; }
    DWORD ltid = g_lua_tid.load();
    // v2.7.7: prefer windows owned by the thread that actually executes Lua, then largest area.
    // v2.7.8: minimized windows remain candidates (no area cutoff) so the first hook / rehook
    // succeeds while minimized — PostMessage to a minimized window still pumps fine.
    auto score_of = [ltid](const WinInfo& w) -> long long {
        return w.area + (ltid && w.tid == ltid ? 100000000000LL : 0LL);
    };
    std::vector<WinInfo> sorted = g_win_infos;
    std::sort(sorted.begin(), sorted.end(), [&](const WinInfo& a, const WinInfo& b) { return score_of(a) > score_of(b); });
    WinInfo best{nullptr, 0, 0};
    bool responsive = false;
    for (auto& w : sorted) {
        if (window_pumps_messages(w.hwnd)) { best = w; responsive = true; break; }
    }
    if (!best.hwnd) best = sorted.front();  // all temporarily busy (e.g. loading): take best candidate
    LONG_PTR prev = SetWindowLongPtrW(best.hwnd, GWLP_WNDPROC, (LONG_PTR)&wndproc_hook);
    if (prev) {
        g_orig_proc = (WNDPROC)prev;
        g_hwnd.store(best.hwnd);
        logf("subclassed hwnd=%p tid=%lu lua_tid=%lu responsive=%d area=%lld", (void*)best.hwnd,
             (unsigned long)best.tid, (unsigned long)ltid, responsive ? 1 : 0, best.area);
    } else {
        logf("SetWindowLongPtrW failed err=%lu", GetLastError());
    }
}

static std::string exec_on_ui(const std::function<std::string(lua_State*)>& task, int timeout_ms) {
    std::lock_guard<std::mutex> lk(g_exec_mu);
    if (g_rehook_needed.exchange(false) || (g_hwnd.load() && !IsWindow(g_hwnd.load()))) {
        logf("re-binding window hook (rehook_needed or hwnd destroyed)");
        setup_window_hook();
    }
    if (!g_hwnd.load() || !g_orig_proc) setup_window_hook();  // self-heal if the main window appeared late
    HWND hw = g_hwnd.load();
    if (hw && g_orig_proc) {
        auto job = std::make_shared<ExecJob>();
        job->task = task;
        job->ev = CreateEventW(nullptr, TRUE, FALSE, nullptr);
        {
            std::lock_guard<std::mutex> jl(g_jobs_mu);
            g_jobs.push_back(job);
        }
        if (PostMessageW(hw, MW_WM_EXEC, 0, 0)) {
            DWORD w = WaitForSingleObject(job->ev, (DWORD)(timeout_ms > 0 ? timeout_ms : 5000));
            if (w == WAIT_OBJECT_0) { g_ui_timeouts.store(0); return job->result; }
            job->cancelled.store(true);
            g_ui_timeouts.fetch_add(1);
            g_rehook_needed.store(true);  // v2.7.7: next /lua picks a responsive / Lua-thread window instead of spinning on a dead HWND
            return TIMEOUT_JSON;
        }
        job->cancelled.store(true);
        g_rehook_needed.store(true);
        return POSTFAIL_JSON;
    }
    // Never run Lua on a worker thread: the game's LuaJIT state is not thread-safe.
    return make_error_json("nowindow", "no game window found for UI-thread marshalling");
}

static ExecOutcome exec_lua(const std::string& code, const std::string& session, int timeout_ms) {
    if (!g_L.load()) {
        ExecOutcome oc;
        oc.json = make_error_json("state", "no lua state captured yet");
        oc.summary = "no lua state captured";
        return oc;
    }
    auto holder = std::make_shared<ExecOutcome>();
    std::string res = exec_on_ui([code, session, timeout_ms, holder](lua_State* L) -> std::string {
        *holder = run_lua_ex(L, code, session, timeout_ms);
        return holder->json;
    }, timeout_ms + 2500);
    if (holder->json == res) return *holder;
    ExecOutcome oc;
    oc.ok = false;
    oc.json = res;
    oc.summary = (res == TIMEOUT_JSON) ? "ui thread wait timeout" : "exec failed";
    return oc;
}

// ---------------------------------------------------------------- state stream (watchers + long-poll)
static int query_int(const std::map<std::string, std::string>& q, const char* k, int def);
static std::string query_str(const std::map<std::string, std::string>& q, const char* k, const std::string& def = "");

struct WatchDef {
    std::string name;
    std::string code;
    int interval_ms = 500;
    int timeout_ms = 300;
    bool builtin = false;
    unsigned long long last_run_ms = 0;
    unsigned long long last_ts_ms = 0;
    unsigned long long last_change_ms = 0;
    long long samples = 0;
    long long changes = 0;
    long long last_seq = 0;
    bool ok = false;
    std::string last_data;   // last probe payload (unwrapped value, truncated for transport)
    std::string last_snap;   // untruncated copy used for change detection
    std::string last_error;
};
static std::mutex g_watch_mu;
static std::vector<std::shared_ptr<WatchDef>> g_watches;
static const size_t MAX_WATCHES = 32;
static const size_t MAX_WATCH_DATA = 16000;
static const size_t MAX_WATCH_NAME = 24;

static bool valid_watch_name(const std::string& s) {
    if (s.empty() || s.size() > MAX_WATCH_NAME) return false;
    for (char c : s) {
        if (!(isalnum((unsigned char)c) || c == '_' || c == '-')) return false;
    }
    return true;
}

static const char* DEFAULT_GAME_WATCH_CODE =
    "local function T(f) local ok, r = pcall(f); if ok then return r end; return nil end\n"
    "local st = {}\n"
    "st.lobby = T(function() return IsMiniLobbyShown() end) and true or false\n"
    "st.edit = T(function() return IsUGCEditMode() end) and true or false\n"
    "st.editing = T(function() return IsUGCEditing() end) and true or false\n"
    "st.running = T(function() return IsUGCRunning() end) and true or false\n"
    "st.cur_world = T(function() return WorldArchiveMgr:getCurWorldId() end)\n"
    "st.world = type(rawget(_G, 'World'))\n"
    "st.player = type(rawget(_G, 'Player'))\n"
    "local g = rawget(_G, 'ClientGameMgr')\n"
    "if g then local lg = T(function() return g:getLoadingGame() end); st.loading = (type(lg) == 'userdata') end\n"
    "return st\n";

static void ensure_default_watch() {
    std::lock_guard<std::mutex> lk(g_watch_mu);
    for (auto& w : g_watches) if (w->name == "game") return;
    if (g_watches.size() >= MAX_WATCHES) return;
    auto w = std::make_shared<WatchDef>();
    w->name = "game";
    w->code = DEFAULT_GAME_WATCH_CODE;
    w->interval_ms = 500;
    w->timeout_ms = 300;
    w->builtin = true;
    g_watches.push_back(w);
}

// Registers (or replaces) a named state probe. Caller must validate.
static bool register_watch(const std::string& name, const std::string& code, int interval_ms,
                           int timeout_ms, bool builtin, bool& replaced) {
    replaced = false;
    if (!valid_watch_name(name) || code.empty()) return false;
    std::lock_guard<std::mutex> lk(g_watch_mu);
    for (auto& w : g_watches) {
        if (w->name == name) {
            w->code = code;
            w->interval_ms = interval_ms;
            w->timeout_ms = timeout_ms;
            w->builtin = builtin;
            w->last_data.clear();
            w->last_snap.clear();
            w->last_error.clear();
            w->last_change_ms = 0;
            w->last_run_ms = 0;
            w->samples = 0;
            w->changes = 0;
            w->last_seq = 0;
            w->ok = false;
            replaced = true;
            return true;
        }
    }
    if (g_watches.size() >= MAX_WATCHES) return false;
    auto w = std::make_shared<WatchDef>();
    w->name = name;
    w->code = code;
    w->interval_ms = interval_ms;
    w->timeout_ms = timeout_ms;
    w->builtin = builtin;
    g_watches.push_back(w);
    return true;
}

// A probe returns a single value; unwrap the {ok,count,results} envelope so `data` is the value itself.
static std::string unwrap_probe_snapshot(const ExecOutcome& oc) {
    if (!oc.ok) return oc.json;
    static const std::string kPre = "{\"ok\":true,\"count\":1,\"results\":[";
    const std::string& j = oc.json;
    if (j.size() > kPre.size() + 2 && j.compare(0, kPre.size(), kPre) == 0 &&
        j[j.size() - 2] == ']' && j[j.size() - 1] == '}') {
        return j.substr(kPre.size(), j.size() - kPre.size() - 2);
    }
    return j;
}

static void probe_watch(const std::shared_ptr<WatchDef>& w) {
    if (!w || !g_L.load()) return;
    auto holder = std::make_shared<ExecOutcome>();
    std::string res = exec_on_ui([w, holder](lua_State* L) -> std::string {
        *holder = run_lua_ex(L, w->code, "__watch", w->timeout_ms);
        return holder->json;
    }, w->timeout_ms + 2500);
    std::string payload = holder->json.empty() ? res : holder->json;
    bool ok = holder->json.empty() ? false : holder->ok;
    std::string snap = holder->json.empty() ? res : unwrap_probe_snapshot(*holder);
    bool changed = false;
    std::string emit_data;
    unsigned long long now = now_epoch_ms();
    {
        std::lock_guard<std::mutex> lk(g_watch_mu);
        bool active = false;
        for (auto& x : g_watches) if (x.get() == w.get()) { active = true; break; }
        if (!active) return;
        w->last_ts_ms = now;
        w->samples++;
        w->ok = ok;
        if (snap != w->last_snap) {
            w->last_snap = snap.size() <= 65536 ? snap : snap.substr(0, 65536);
            if (snap.size() <= MAX_WATCH_DATA) w->last_data = snap;
            else w->last_data = "{\"truncated\":true,\"bytes\":" + std::to_string(snap.size()) + "}";
            w->last_error = ok ? "" : trunc_str(payload, 500);
            w->last_change_ms = now;
            w->changes++;
            changed = true;
            emit_data = w->last_data;
        }
    }
    if (changed) {
        std::string msg = "watch '" + w->name + "' " + (ok ? "changed" : "probe error");
        long long seq = record_event(ok ? LVL_INFO : LVL_WARN, "state", msg, "", -1.0, emit_data);
        std::lock_guard<std::mutex> lk(g_watch_mu);
        for (auto& x : g_watches) if (x.get() == w.get()) { w->last_seq = seq; break; }
    }
}

static DWORD WINAPI state_watch_thread(LPVOID) {
    ensure_default_watch();
    for (;;) {
        Sleep(40);
        if (!g_L.load()) continue;
        std::vector<std::shared_ptr<WatchDef>> due;
        unsigned long long now = GetTickCount64();
        {
            std::lock_guard<std::mutex> lk(g_watch_mu);
            for (auto& w : g_watches) {
                if (w->last_run_ms == 0 || now - w->last_run_ms >= (unsigned long long)w->interval_ms) {
                    w->last_run_ms = now;
                    due.push_back(w);
                }
            }
        }
        for (auto& w : due) probe_watch(w);
    }
    return 0;
}

static std::string watch_list_json() {
    std::vector<std::shared_ptr<WatchDef>> snap;
    {
        std::lock_guard<std::mutex> lk(g_watch_mu);
        snap = g_watches;
    }
    std::string s = "{\"ok\":true,\"count\":" + std::to_string(snap.size()) + ",\"watches\":[";
    for (size_t i = 0; i < snap.size(); ++i) {
        if (i) s += ",";
        const WatchDef& w = *snap[i];
        std::lock_guard<std::mutex> lk(g_watch_mu);
        s += "{\"name\":\"" + json_escape(w.name) + "\",\"builtin\":";
        s += w.builtin ? "true" : "false";
        s += ",\"interval_ms\":" + std::to_string(w.interval_ms);
        s += ",\"timeout_ms\":" + std::to_string(w.timeout_ms);
        s += ",\"samples\":" + std::to_string(w.samples);
        s += ",\"changes\":" + std::to_string(w.changes);
        s += ",\"last_ts\":" + std::to_string(w.last_ts_ms);
        s += ",\"last_change_ts\":" + std::to_string(w.last_change_ms);
        s += ",\"last_seq\":" + std::to_string(w.last_seq);
        s += ",\"ok\":" + std::string(w.ok ? "true" : "false");
        if (!w.last_error.empty()) s += ",\"error\":\"" + json_escape(w.last_error) + "\"";
        s += ",\"data\":";
        if (w.last_data.empty()) s += "null"; else s += w.last_data;
        s += "}";
    }
    s += "]}";
    return s;
}

static void handle_watch_post(const std::string& body, std::string& out, int& status) {
    JVal j;
    if (!parse_json(body, j) || j.type != JVal::OBJ) {
        status = 400;
        out = make_error_json("request", "invalid json body");
        return;
    }
    std::string name = j.s("name");
    std::string code = j.s("code");
    int interval_ms = clamp_int(j.i("interval_ms", 500), 50, 60000);
    int timeout_ms = clamp_int(j.i("timeout_ms", 300), 50, 5000);
    if (!valid_watch_name(name)) {
        status = 400;
        out = make_error_json("request", "invalid watch name (allowed: [A-Za-z0-9_-]{1,24})");
        return;
    }
    if (code.empty()) {
        status = 400;
        out = make_error_json("request", "missing code string");
        return;
    }
    if (code.size() > 64 * 1024) {
        status = 400;
        out = make_error_json("request", "code too large (max 64KB)");
        return;
    }
    bool replaced = false;
    if (!register_watch(name, code, interval_ms, timeout_ms, false, replaced)) {
        status = 400;
        out = make_error_json("request", "watch limit reached (max 32)");
        return;
    }
    out = std::string("{\"ok\":true,\"name\":\"") + json_escape(name) + "\",\"interval_ms\":" + std::to_string(interval_ms) +
          ",\"timeout_ms\":" + std::to_string(timeout_ms) + ",\"replaced\":" + (replaced ? "true" : "false") + "}";
    record_event(LVL_INFO, "watch", "registered watch '" + name + "' interval_ms=" + std::to_string(interval_ms));
}

static void handle_unwatch(const std::string& body, std::string& out, int& status) {
    JVal j;
    if (!parse_json(body, j) || j.type != JVal::OBJ) {
        status = 400;
        out = make_error_json("request", "invalid json body");
        return;
    }
    std::string name = j.s("name");
    bool all = j.flag("all", false);
    if (!all && name.empty()) {
        status = 400;
        out = make_error_json("request", "provide name or all=true");
        return;
    }
    int removed = 0;
    {
        std::lock_guard<std::mutex> lk(g_watch_mu);
        for (auto it = g_watches.begin(); it != g_watches.end();) {
            if (all || (*it)->name == name) { it = g_watches.erase(it); removed++; }
            else ++it;
        }
    }
    out = "{\"ok\":true,\"removed\":" + std::to_string(removed) + "}";
    if (removed > 0) {
        record_event(LVL_INFO, "watch", all ? "all watches removed" : ("watch '" + name + "' removed"));
    }
}

static bool stream_has_match_locked(long long since, const std::set<std::string>& types, int min_lvl) {
    for (const auto& e : g_evt) {
        if (e.seq <= since) continue;
        if (e.level < min_lvl) continue;
        if (!types.empty() && !types.count(e.event)) continue;
        return true;
    }
    return false;
}

static void handle_stream(const std::map<std::string, std::string>& q, std::string& out) {
    long long since = 0;
    auto si = q.find("since");
    if (si != q.end() && !si->second.empty()) since = atoll(si->second.c_str());
    if (since < 0) since = 0;
    int wait_ms = clamp_int(query_int(q, "wait_ms", 0), 0, 30000);
    int limit = clamp_int(query_int(q, "limit", 100), 1, 500);
    std::string level = query_str(q, "level");
    int min_lvl = LVL_DEBUG;
    if (level == "warn") min_lvl = LVL_WARN;
    else if (level == "error") min_lvl = LVL_ERROR;
    std::set<std::string> types;
    auto ti = q.find("types");
    if (ti != q.end() && !ti->second.empty()) {
        std::string raw = ti->second;
        size_t pos = 0;
        while (pos <= raw.size()) {
            size_t comma = raw.find(',', pos);
            std::string t = raw.substr(pos, comma == std::string::npos ? std::string::npos : comma - pos);
            while (!t.empty() && (t.front() == ' ' || t.front() == '\t')) t.erase(t.begin());
            while (!t.empty() && (t.back() == ' ' || t.back() == '\t')) t.pop_back();
            if (!t.empty()) types.insert(t);
            if (comma == std::string::npos) break;
            pos = comma + 1;
        }
    }
    unsigned long long t0 = GetTickCount64();
    std::vector<LogEntry> picked;
    long long cursor = since, oldest = 0, next_seq = 0;
    bool truncated = false, more = false;
    {
        std::unique_lock<std::mutex> lk(g_evt_mu);
        if (wait_ms > 0) {
            bool already_lost = !g_evt.empty() && since > 0 && since < g_evt.front().seq - 1;
            if (!already_lost) {
                auto pred = [&]() {
                    if (stream_has_match_locked(since, types, min_lvl)) return true;
                    if (!g_evt.empty() && since > 0 && since < g_evt.front().seq - 1) return true;
                    return false;
                };
                g_evt_cv.wait_until(lk, std::chrono::steady_clock::now() + std::chrono::milliseconds(wait_ms), pred);
            }
        }
        next_seq = g_evt_seq;
        if (!g_evt.empty()) oldest = g_evt.front().seq;
        if (!g_evt.empty() && since > 0 && since < oldest - 1) truncated = true;
        for (const auto& e : g_evt) {
            if (e.seq <= since) continue;
            bool match = e.level >= min_lvl && (types.empty() || types.count(e.event));
            if (!match) { cursor = e.seq; continue; }
            if ((int)picked.size() >= limit) { more = true; break; }
            picked.push_back(e);
            cursor = e.seq;
        }
        if (!more) cursor = g_evt_seq;
    }
    unsigned long long waited = GetTickCount64() - t0;
    std::string s = "{\"ok\":true,\"next\":" + std::to_string(more ? cursor : next_seq);
    s += ",\"oldest\":" + std::to_string(oldest);
    s += ",\"count\":" + std::to_string(picked.size());
    s += ",\"truncated\":" + std::string(truncated ? "true" : "false");
    s += ",\"more\":" + std::string(more ? "true" : "false");
    s += ",\"waited_ms\":" + std::to_string(waited);
    s += ",\"events\":[";
    for (size_t i = 0; i < picked.size(); ++i) {
        if (i) s += ",";
        s += log_entry_json(picked[i]);
    }
    s += "]}";
    out = s;
}

static void handle_wait(const std::string& body, std::string& out, int& status) {
    JVal j;
    if (!parse_json(body, j) || j.type != JVal::OBJ) {
        status = 400;
        out = make_error_json("request", "invalid json body");
        return;
    }
    std::string code = j.s("code");
    if (code.empty()) {
        status = 400;
        out = make_error_json("request", "missing code string");
        return;
    }
    if (code.size() > 64 * 1024) {
        status = 400;
        out = make_error_json("request", "code too large (max 64KB)");
        return;
    }
    std::string session = j.s("session");
    if (!session.empty() && !valid_session_name(session)) {
        status = 400;
        out = make_error_json("request", "invalid session name");
        return;
    }
    int timeout_ms = clamp_int(j.i("timeout_ms", 8000), 100, 60000);
    int interval_ms = clamp_int(j.i("interval_ms", 150), 20, 5000);
    unsigned long long t0 = GetTickCount64();
    unsigned long long deadline = t0 + (unsigned long long)timeout_ms;
    int attempts = 0;
    ExecOutcome last;
    for (;;) {
        attempts++;
        unsigned long long now = GetTickCount64();
        int remaining = now >= deadline ? 0 : (int)(deadline - now);
        int budget = clamp_int(remaining > 1000 ? 1000 : remaining, 100, 1000);
        last = exec_lua(code, session, budget);
        if (!last.ok) {
            // load / runtime / timeout error: surface it instead of pretending "not satisfied"
            record_event(LVL_WARN, "wait", "condition error after " + std::to_string(attempts) + " attempt(s)",
                         code_digest(code, 120), (double)(GetTickCount64() - t0));
            out = last.json;
            return;
        }
        now = GetTickCount64();
        if (last.truthy) {
            std::string s = last.json;
            if (!s.empty() && s.back() == '}') s.pop_back();
            s += ",\"satisfied\":true,\"waited_ms\":" + std::to_string(now - t0) +
                 ",\"attempts\":" + std::to_string(attempts) + "}";
            out = s;
            record_event(LVL_INFO, "wait", "condition satisfied after " + std::to_string(attempts) + " attempt(s)",
                         code_digest(code, 120), (double)(now - t0));
            return;
        }
        if (now >= deadline) break;
        int nap = (int)(deadline - now);
        if (nap > interval_ms) nap = interval_ms;
        if (nap > 0) Sleep((DWORD)nap);
    }
    long long waited = (long long)(GetTickCount64() - t0);
    out = "{\"ok\":true,\"satisfied\":false,\"timeout\":true,\"waited_ms\":" + std::to_string(waited) +
          ",\"attempts\":" + std::to_string(attempts) + ",\"last\":" + last.json + "}";
}

// ---------------------------------------------------------------- lua API reflection
struct ApiItem {
    std::string path;
    std::string type;
};

static void enum_table(lua_State* L, int abs_idx, const std::string& base, const std::string& prefix, int depth,
                       int limit, std::vector<ApiItem>& out, bool& truncated, std::vector<const void*>& seen) {
    int frame_top = p_lua_gettop(L);
    std::vector<std::pair<std::string, int>> keys;
    p_lua_pushnil(L);
    while (p_lua_next(L, abs_idx) != 0) {
        int kt = p_lua_type(L, -2);
        std::string kn;
        if (kt == LUA_TSTRING) {
            size_t l = 0;
            const char* s = p_lua_tolstring(L, -2, &l);
            kn.assign(s ? s : "", l);
        } else if (kt == LUA_TNUMBER) {
            char kb[48];
            double d = (double)p_lua_tonumber(L, -2);
            snprintf(kb, sizeof(kb), "%lld", (long long)d);
            kn = kb;
        }
        if (!kn.empty() && kn[0] != '_') keys.emplace_back(kn, p_lua_type(L, -1));
        p_lua_settop(L, -2);  // pop value, keep key
    }
    p_lua_settop(L, frame_top);
    std::sort(keys.begin(), keys.end(), [](const std::pair<std::string, int>& a, const std::pair<std::string, int>& b) {
        return a.first < b.first;
    });
    for (const auto& kv : keys) {
        std::string full = base.empty() ? kv.first : base + "." + kv.first;
        bool matches = prefix.empty() || full.compare(0, prefix.size(), prefix) == 0;
        // A table on the path to the prefix (e.g. "string" for prefix "string.") must still be
        // expanded so its matching children can be reported.
        bool ancestor = !prefix.empty() && prefix.size() > full.size() && prefix.compare(0, full.size(), full) == 0
                        && prefix[full.size()] == '.';
        if (matches) {
            if ((int)out.size() >= limit) { truncated = true; return; }
            const char* tn = p_lua_typename(L, kv.second);
            out.push_back({full, tn ? tn : "value"});
        }
        if (!matches && !ancestor) continue;
        if (depth > 0 && kv.second == LUA_TTABLE) {
            p_lua_getfield(L, abs_idx, kv.first.c_str());
            if (p_lua_type(L, -1) == LUA_TTABLE) {
                const void* ptr = p_lua_topointer ? p_lua_topointer(L, -1) : nullptr;
                bool in_seen = false;
                for (const void* s : seen) if (s == ptr) { in_seen = true; break; }
                if (!in_seen) {
                    seen.push_back(ptr);
                    int child_idx = p_lua_gettop(L);
                    enum_table(L, child_idx, full, prefix, depth - 1, limit, out, truncated, seen);
                    seen.pop_back();
                }
            }
            p_lua_settop(L, frame_top);
        }
    }
}

static bool valid_api_path(const std::string& p, std::vector<std::string>& segs) {
    segs.clear();
    if (p.empty() || p.size() > 128) return false;
    size_t pos = 0;
    while (pos <= p.size()) {
        size_t dot = p.find('.', pos);
        std::string s = p.substr(pos, dot == std::string::npos ? std::string::npos : dot - pos);
        if (s.empty() || s.size() > 64) return false;
        for (char c : s) {
            if (!(isalnum((unsigned char)c) || c == '_')) return false;
        }
        segs.push_back(s);
        if (dot == std::string::npos) break;
        pos = dot + 1;
    }
    return !segs.empty();
}

static std::string join_dot(const std::vector<std::string>& segs) {
    std::string out;
    for (size_t i = 0; i < segs.size(); ++i) {
        if (i) out += ".";
        out += segs[i];
    }
    return out;
}

static std::string api_enum(lua_State* L, const std::vector<std::string>& segs, const std::string& base,
                            const std::string& prefix, int depth, int limit) {
    if (!L) return make_error_json("state", "no lua state captured yet");
    if (!p_lua_getfield || !p_lua_rawget || !p_lua_pushstring) return make_error_json("api", "lua reflection api unavailable");
    int top = p_lua_gettop(L);
    p_lua_pushstring(L, segs[0].c_str());
    p_lua_rawget(L, LUA_GLOBALSINDEX);
    for (size_t i = 1; i < segs.size(); ++i) {
        if (p_lua_type(L, -1) != LUA_TTABLE) break;
        p_lua_pushstring(L, segs[i].c_str());
        p_lua_rawget(L, -2);
        if (p_lua_type(L, -1) != LUA_TTABLE) break;
        p_lua_remove(L, -2);
    }
    if (p_lua_type(L, -1) != LUA_TTABLE) {
        p_lua_settop(L, top);
        return make_error_json("api", "not a table: " + base);
    }
    std::vector<ApiItem> out;
    bool truncated = false;
    std::vector<const void*> seen;
    if (p_lua_topointer) seen.push_back(p_lua_topointer(L, -1));
    int base_idx = p_lua_gettop(L);
    enum_table(L, base_idx, base, prefix, depth, limit, out, truncated, seen);
    p_lua_settop(L, top);

    std::string disp = base.empty() ? std::string("_G") : base;
    std::string json = "{\"ok\":true,\"path\":\"" + json_escape(disp) + "\",\"count\":" + std::to_string(out.size());
    json += ",\"truncated\":";
    json += truncated ? "true" : "false";
    json += ",\"items\":[";
    for (size_t i = 0; i < out.size(); ++i) {
        if (i) json += ",";
        json += "{\"path\":\"" + json_escape(out[i].path) + "\",\"type\":\"" + json_escape(out[i].type) + "\"}";
    }
    json += "]}";
    return json;
}

// ---------------------------------------------------------------- http server
static uint16_t g_port = 7801;
static std::string g_token;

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

// ---------------------------------------------------------------------------
// v2.5 RTTI scanning (L1 foundation): build a class-name -> vtable map from a
// PE module's MSVC x64 RTTI. Layout-independent — everything is re-derived
// from the module file itself (same algorithm as tools/sdk_verify.py, itself
// ported from DumpSDK SRC/main.cpp), so it keeps working after game updates
// rearrange sections or rename classes. Read-only: the DLL is mapped from disk;
// game memory is never touched. Query: GET /rtti[?name=X&module=Y].
struct RttiVt { unsigned long long rva; int funcs; };
struct RttiClass { std::string name; std::string qualified; std::vector<RttiVt> vts; };

static std::mutex g_rtti_mu;
static bool g_rtti_ready = false;
static std::string g_rtti_module;
static unsigned long long g_rtti_image_base = 0;
static std::map<std::string, size_t> g_rtti_index;   // last-component key -> class idx
static std::vector<RttiClass> g_rtti_classes;
static int g_rtti_td_count = 0, g_rtti_col_count = 0, g_rtti_vt_count = 0;
static double g_rtti_elapsed_ms = 0;
static std::string g_rtti_error;

struct RttiSec { unsigned long long va, raw, rawsz, vsize; bool exec; char name[9]; };

struct RttiBlob { uint8_t* p = nullptr; size_t n = 0; HANDLE f = nullptr, m = nullptr; };

static bool rtti_blob_open(const char* path, RttiBlob& b) {
    b.f = CreateFileA(path, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE, nullptr,
                      OPEN_EXISTING, 0, nullptr);
    if (b.f == INVALID_HANDLE_VALUE) { b.f = nullptr; return false; }
    LARGE_INTEGER sz;
    if (!GetFileSizeEx(b.f, &sz) || sz.QuadPart < 0x400) { CloseHandle(b.f); b.f = nullptr; return false; }
    b.n = (size_t)sz.QuadPart;
    b.m = CreateFileMappingA(b.f, nullptr, PAGE_READONLY, 0, 0, nullptr);
    if (!b.m) { CloseHandle(b.f); b.f = nullptr; b.n = 0; return false; }
    b.p = (uint8_t*)MapViewOfFile(b.m, FILE_MAP_READ, 0, 0, 0);
    if (!b.p) { CloseHandle(b.m); b.m = nullptr; CloseHandle(b.f); b.f = nullptr; b.n = 0; return false; }
    return true;  // file & mapping handles may be closed by caller after use
}

static void rtti_blob_close(RttiBlob& b) {
    if (b.p) { UnmapViewOfFile(b.p); b.p = nullptr; }
    if (b.m) { CloseHandle(b.m); b.m = nullptr; }
    if (b.f) { CloseHandle(b.f); b.f = nullptr; }
    b.n = 0;
}

static unsigned short rtti_u16(const uint8_t* p) { unsigned short v; memcpy(&v, p, 2); return v; }
static unsigned int rtti_u32(const uint8_t* p) { unsigned int v; memcpy(&v, p, 4); return v; }
static unsigned long long rtti_u64(const uint8_t* p) { unsigned long long v; memcpy(&v, p, 8); return v; }

static bool rtti_parse_pe(const RttiBlob& b, unsigned long long& image_base, std::vector<RttiSec>& secs) {
    if (b.n < 0x400) return false;
    unsigned e = rtti_u32(b.p + 0x3C);
    if (e + 264 > b.n || memcmp(b.p + e, "PE\0\0", 4)) return false;
    unsigned coff = e + 4;
    unsigned short nsec = rtti_u16(b.p + coff + 2);
    unsigned short opt_size = rtti_u16(b.p + coff + 16);
    unsigned opt = coff + 20;
    if (rtti_u16(b.p + opt) != 0x20B) return false;  // PE32+ only
    image_base = rtti_u64(b.p + opt + 24);
    unsigned so = opt + opt_size;
    if (so + (unsigned)nsec * 40 > b.n) return false;
    for (unsigned short i = 0; i < nsec; ++i) {
        const uint8_t* s = b.p + so + (unsigned)i * 40;
        RttiSec ps;
        memcpy(ps.name, s, 8); ps.name[8] = 0;
        ps.vsize = rtti_u32(s + 8);
        ps.va = rtti_u32(s + 12);
        ps.rawsz = rtti_u32(s + 16);
        ps.raw = rtti_u32(s + 20);
        ps.exec = (rtti_u32(s + 36) & 0x20000000) != 0;
        if (ps.raw && ps.raw + ps.rawsz <= b.n) secs.push_back(ps);
    }
    return !secs.empty();
}

static const RttiSec* rtti_sec_of(const std::vector<RttiSec>& secs, unsigned long long rva) {
    for (const auto& s : secs)
        if (s.va <= rva && rva < s.va + (s.vsize > s.rawsz ? s.vsize : s.rawsz)) return &s;
    return nullptr;
}

static const uint8_t* rtti_at(const RttiBlob& b, const std::vector<RttiSec>& secs,
                              unsigned long long rva, size_t bytes) {
    const RttiSec* s = rtti_sec_of(secs, rva);
    if (!s || rva - s->va + bytes > s->rawsz) return nullptr;
    return b.p + s->raw + (size_t)(rva - s->va);
}

static bool rtti_is_exec_rva(const std::vector<RttiSec>& secs, unsigned long long rva) {
    const RttiSec* s = rtti_sec_of(secs, rva);
    return s && s->exec;
}

// ".?AVScriptBridge@MNSandbox@@" -> qualified "MNSandbox::ScriptBridge", last "ScriptBridge".
static void rtti_class_name(const char* raw, size_t rawlen, std::string& qualified, std::string& last) {
    const char* prefixes[] = { ".?AW4", ".?AV", ".?AU" };
    const char* p = nullptr; size_t plen = 0;
    for (const char* pf : prefixes) {
        size_t l = strlen(pf);
        const char* hit = nullptr;
        // find prefix anywhere in the first 16 chars (defensive; normally at offset 0)
        for (size_t i = 0; i + l < rawlen && i < 16; ++i)
            if (!memcmp(raw + i, pf, l)) { hit = raw + i; plen = l; break; }
        if (hit) { p = hit; break; }
    }
    std::string m;
    if (p) m.assign(p + plen, rawlen - (size_t)(p - raw) - plen);
    else m.assign(raw, rawlen);
    if (m.size() >= 2 && m.compare(m.size() - 2, 2, "@@") == 0) m.resize(m.size() - 2);
    // MSVC: name@namespace@@ reversed; split on '@' keeping non-empty segments
    std::vector<std::string> parts;
    size_t i = 0;
    while (i < m.size()) {
        size_t j = m.find('@', i);
        if (j == std::string::npos) j = m.size();
        if (j > i) parts.push_back(m.substr(i, j - i));
        i = j + 1;
    }
    for (auto& seg : parts)
        for (auto& c : seg)
            if (!isalnum((unsigned char)c) && c != '_') c = '_';
    std::string out;
    for (size_t k = parts.size(); k-- > 0;) {
        if (!out.empty()) out += "::";
        out += parts[k];
    }
    qualified = out.empty() ? "Unknown" : out;
    last = parts.empty() ? "Unknown" : parts[0];
}

// Cross-version match key: strip legacy obfuscation "V" class prefix (VScriptBridge -> ScriptBridge).
static std::string rtti_match_key(const std::string& n) {
    if (n.size() > 1 && n[0] == 'V' && ((n[1] >= 'A' && n[1] <= 'Z') || n[1] == '?')) return n.substr(1);
    return n;
}

static int rtti_count_funcs(const RttiBlob& b, const std::vector<RttiSec>& secs,
                            unsigned long long base, unsigned long long vtable_rva) {
    for (int i = 0; i < 512; ++i) {
        const uint8_t* q = rtti_at(b, secs, vtable_rva + (unsigned long long)i * 8, 8);
        if (!q) return i;
        unsigned long long frva = rtti_u64(q) - base;
        if (frva > 0xFFFFFFFull || !rtti_is_exec_rva(secs, frva)) return i;
    }
    return 512;
}

static bool rtti_build_locked(const char* module_hint) {
    g_rtti_ready = false;
    g_rtti_error.clear();
    g_rtti_classes.clear();
    g_rtti_index.clear();
    char path[MAX_PATH] = { 0 };
#ifdef MW_STANDALONE_CLI
    // CLI mode: the argument is a file path on disk (no game process involved).
    if (!module_hint || !module_hint[0]) { g_rtti_error = "no dll path given"; return false; }
    lstrcpynA(path, module_hint, MAX_PATH);
#else
    if (module_hint && module_hint[0]) {
        HMODULE hm = GetModuleHandleA(module_hint);
        if (!hm || !GetModuleFileNameA(hm, path, MAX_PATH)) {
            g_rtti_error = std::string("module not found: ") + module_hint;
            return false;
        }
    } else {
        // Default: the engine core module (RTTI lives in libSandboxGame.dll).
        HMODULE hm = GetModuleHandleA("libSandboxGame.dll");
        if (!hm) {
            // Fallback: scan loaded modules for *SandboxGame*.
            HMODULE mods[512]; DWORD needed = 0;
            if (EnumProcessModules(GetCurrentProcess(), mods, sizeof(mods), &needed)) {
                DWORD cnt = needed / sizeof(HMODULE);
                if (cnt > 512) cnt = 512;
                for (DWORD i = 0; i < cnt; ++i) {
                    char nm[MAX_PATH] = { 0 };
                    if (GetModuleFileNameA(mods[i], nm, MAX_PATH)) {
                        const char* base = strrchr(nm, '\\');
                        base = base ? base + 1 : nm;
                        if (strstr(base, "SandboxGame")) { hm = mods[i]; break; }
                    }
                }
            }
        }
        if (!hm) { g_rtti_error = "libSandboxGame.dll not loaded in this process"; return false; }
        if (!GetModuleFileNameA(hm, path, MAX_PATH)) { g_rtti_error = "GetModuleFileNameA failed"; return false; }
    }
#endif

    unsigned long long t0 = GetTickCount64();
    RttiBlob blob;
    if (!rtti_blob_open(path, blob)) {
        g_rtti_error = std::string("cannot open for read: ") + path;
        return false;
    }
    std::vector<RttiSec> secs;
    unsigned long long base = 0;
    if (!rtti_parse_pe(blob, base, secs)) {
        rtti_blob_close(blob);
        g_rtti_error = "not a PE32+ image";
        return false;
    }
    g_rtti_image_base = base;

    // TD scan on initialized, non-exec sections: ".?A..." at TD+0x10, spare(TD+8)==0, 8-aligned.
    std::map<unsigned long long, std::string> tds;
    for (const auto& s : secs) {
        if (s.exec || s.rawsz < 0x20 || s.raw + s.rawsz > blob.n) continue;
        const uint8_t* data = blob.p + s.raw;
        for (unsigned long long pos = 0; pos + 3 < s.rawsz; ++pos) {
            if (data[pos] != '.' || memcmp(data + pos, ".?A", 3)) continue;
            if (pos < 0x10 || (pos - 0x10) % 8) continue;
            unsigned long long td_off = pos - 0x10;
            if (td_off + 0x20 > s.rawsz) continue;
            if (rtti_u64(data + td_off + 8) != 0) continue;
            unsigned long long end = pos;
            while (end < s.rawsz && end - pos < 512 && data[end]) ++end;
            if (end >= s.rawsz || end == pos || end - pos > 512) continue;
            tds[s.va + td_off] = std::string((const char*)data + pos, (size_t)(end - pos));
        }
    }
    g_rtti_td_count = (int)tds.size();

    // COL scan on .rdata: sig=1, off/cd<=0x1000, pTD/pCHD set, pSelf==self (x64 24-byte COL,
    // all pointer fields are 32-bit RVAs: sig(0) off(4) cd(8) pTD(12) pCHD(16) pSelf(20)).
    std::map<unsigned long long, unsigned long long> cols;  // col_rva -> td_rva
    for (const auto& s : secs) {
        if (s.exec || !strstr(s.name, ".rdata") || s.rawsz < 24 || s.raw + s.rawsz > blob.n) continue;
        const uint8_t* data = blob.p + s.raw;
        for (unsigned long long pos = 0; pos + 24 <= s.rawsz; pos += 4) {
            if (data[pos] != 1 || rtti_u32(data + pos) != 1) continue;
            unsigned int off = rtti_u32(data + pos + 4), cd = rtti_u32(data + pos + 8);
            unsigned int ptd = rtti_u32(data + pos + 12), pchd = rtti_u32(data + pos + 16);
            if (off > 0x1000 || cd > 0x1000 || !ptd || !pchd) continue;
            if (rtti_u32(data + pos + 20) != (unsigned int)(s.va + pos)) continue;  // pSelf == self RVA
            cols[s.va + pos] = ptd;
        }
    }
    g_rtti_col_count = (int)cols.size();

    // vtable[-1] reverse lookup: .rdata qword whose value lands on a COL.
    std::map<unsigned long long, unsigned long long> vmap;  // col_rva -> vtable_rva
    for (const auto& s : secs) {
        if (s.exec || !strstr(s.name, ".rdata") || s.rawsz < 16 || s.raw + s.rawsz > blob.n) continue;
        const uint8_t* data = blob.p + s.raw;
        for (unsigned long long i = 0; i + 8 <= s.rawsz; i += 8) {
            unsigned long long c = rtti_u64(data + i) - base;
            auto it = cols.find(c);
            if (it != cols.end()) vmap[c] = s.va + i + 8;
        }
    }
    g_rtti_vt_count = (int)vmap.size();

    // td_rva -> vtables
    std::map<unsigned long long, std::vector<RttiVt>> td_vts;
    for (const auto& kv : vmap) {
        auto it = cols.find(kv.first);
        if (it == cols.end()) continue;
        RttiVt vt;
        vt.rva = kv.second;
        vt.funcs = rtti_count_funcs(blob, secs, base, kv.second);
        td_vts[it->second].push_back(vt);
    }

    // Class index (keep insertion order via tds map for determinism).
    for (const auto& kv : tds) {
        auto vt_it = td_vts.find(kv.first);
        if (vt_it == td_vts.end() || vt_it->second.empty()) continue;
        RttiClass c;
        rtti_class_name(kv.second.c_str(), kv.second.size(), c.qualified, c.name);
        c.vts = vt_it->second;
        std::string key = rtti_match_key(c.name);
        if (key.size() > 1 && g_rtti_index.find(key) == g_rtti_index.end()) g_rtti_index[key] = g_rtti_classes.size();
        if (g_rtti_index.find(c.name) == g_rtti_index.end()) g_rtti_index[c.name] = g_rtti_classes.size();
        g_rtti_classes.push_back(std::move(c));
    }
    g_rtti_module = path;
    g_rtti_elapsed_ms = (double)(GetTickCount64() - t0);
    g_rtti_ready = true;
    rtti_blob_close(blob);
    record_event(LVL_INFO, "rtti", "rtti index built: " + std::to_string(g_rtti_classes.size()) + " classes",
                 "", g_rtti_elapsed_ms);
    return true;
}

// Builds JSON for GET /rtti. name= empty -> summary; else class detail (match key aware).
static std::string rtti_json(const std::string& name, const std::string& module) {
    std::lock_guard<std::mutex> lk(g_rtti_mu);
    if (!g_rtti_ready || (!module.empty() && module != g_rtti_module)) {
        if (!rtti_build_locked(module.c_str()) && !g_rtti_ready)
            return std::string("{\"ok\":false,\"error\":\"rtti_scan_failed\",\"detail\":\"") + json_escape(g_rtti_error) +
                   "\",\"version\":\"" + BRIDGE_VERSION + "\"}";
    }
    if (name.empty()) {
        std::string s = std::string("{\"ok\":true,\"version\":\"") + BRIDGE_VERSION + "\",\"module\":" +
                        path_json_utf8(g_rtti_module.c_str()) +
                        ",\"image_base\":" + std::to_string(g_rtti_image_base) +
                        ",\"td_count\":" + std::to_string(g_rtti_td_count) +
                        ",\"col_count\":" + std::to_string(g_rtti_col_count) +
                        ",\"vtable_count\":" + std::to_string(g_rtti_vt_count) +
                        ",\"classes\":" + std::to_string(g_rtti_classes.size()) +
                        ",\"build_ms\":" + num2(g_rtti_elapsed_ms) +
                        ",\"note\":\"RTTI 类索引：类身份与虚表槽数跨版本稳定；GET /rtti?name=X 查询具体类（支持剥 V 前缀匹配）\"}";
        return s;
    }
    std::string key = rtti_match_key(name);
    auto it = g_rtti_index.find(key);
    if (it == g_rtti_index.end()) it = g_rtti_index.find(name);
    if (it == g_rtti_index.end())
        return std::string("{\"ok\":false,\"error\":\"class_not_found\",\"name\":\"") + json_escape(name) +
               "\",\"classes\":" + std::to_string(g_rtti_classes.size()) +
               ",\"hint\":\"名称按末段匹配，支持旧版 V 前缀自动剥离\",\"version\":\"" + BRIDGE_VERSION + "\"}";
    const RttiClass& c = g_rtti_classes[it->second];
    std::string s = std::string("{\"ok\":true,\"version\":\"") + BRIDGE_VERSION + "\",\"name\":\"" + json_escape(c.name) +
                    "\",\"qualified\":\"" + json_escape(c.qualified) +
                    "\",\"vtable_count\":" + std::to_string(c.vts.size()) + ",\"vtables\":[";
    for (size_t i = 0; i < c.vts.size(); ++i) {
        if (i) s += ",";
        s += "{\"rva\":" + std::to_string(c.vts[i].rva) +
             ",\"funcs\":" + std::to_string(c.vts[i].funcs) + "}";
    }
    s += "],\"module\":" + path_json_utf8(g_rtti_module.c_str()) + "}";
    return s;
}

// ---------------------------------------------------------------------------
// /objects (v2.6): heap scan for live instances of an RTTI-known class.
// Strategy: the RTTI index already yields the vtable RVA(s); a constructed C++
// object stores a pointer to its vtable at offset 0, so scanning every committed
// readable region for qwords == (module_runtime_base + vtable_rva) finds live
// instances. Read-only: VirtualQuery enumeration; all memory access goes through
// ReadProcessMemory(self) so a bad/freed page fails the copy instead of crashing
// the game (SEH was avoided on purpose: -fms-exceptions broke Lua marshalling).
// ---------------------------------------------------------------------------

// Chunked region read into a reusable buffer; returns bytes read (0 on failure).
static size_t obj_read_region(HANDLE proc, const unsigned char* addr, size_t want,
                              unsigned char* buf, size_t bufsz) {
    if (want > bufsz) want = bufsz;
    SIZE_T got = 0;
    if (!ReadProcessMemory(proc, (LPCVOID)addr, buf, want, &got)) return 0;
    return (size_t)got;
}

static bool obj_region_readable(DWORD p) {
    if (p & PAGE_GUARD) return false;
    return p == PAGE_READWRITE || p == PAGE_READONLY || p == PAGE_EXECUTE_READ ||
           p == PAGE_EXECUTE_READWRITE || p == PAGE_WRITECOPY || p == PAGE_EXECUTE_WRITECOPY;
}

static HMODULE obj_find_sandbox_module() {
    HMODULE hm = GetModuleHandleA("libSandboxGame.dll");
    if (hm) return hm;
    HMODULE mods[512];
    DWORD needed = 0;
    if (EnumProcessModules(GetCurrentProcess(), mods, sizeof(mods), &needed)) {
        DWORD cnt = needed / sizeof(HMODULE);
        if (cnt > 512) cnt = 512;
        for (DWORD i = 0; i < cnt; ++i) {
            char nm[MAX_PATH] = {0};
            if (GetModuleFileNameA(mods[i], nm, MAX_PATH)) {
                const char* base = strrchr(nm, '\\');
                base = base ? base + 1 : nm;
                if (strstr(base, "SandboxGame")) return mods[i];
            }
        }
    }
    return nullptr;
}

static const char* obj_region_type(DWORD t) {
    switch (t) {
        case MEM_PRIVATE: return "private";
        case MEM_MAPPED: return "mapped";
        case MEM_IMAGE: return "image";
        default: return "other";
    }
}

static std::string obj_protect_json(DWORD p) {
    switch (p & 0xFF) {
        case PAGE_READONLY: return "R";
        case PAGE_READWRITE: return "RW";
        case PAGE_WRITECOPY: return "WC";
        case PAGE_EXECUTE_READ: return "XR";
        case PAGE_EXECUTE_READWRITE: return "XRW";
        case PAGE_EXECUTE_WRITECOPY: return "XWC";
        default: return "other";
    }
}

// Builds JSON for GET /objects. name -> class via RTTI index; optional module=.
static std::string objects_json(const std::string& name, int read_bytes, int max_results,
                                unsigned long long scan_cap_mb, const std::string& module) {
    if (name.empty())
        return std::string("{\"ok\":false,\"error\":\"missing_name\",\"hint\":\"GET /objects?name=ClassName&read=64&max=20\",\"version\":\"") +
               BRIDGE_VERSION + "\"}";
    // Resolve class -> vtable RVA(s) under the RTTI lock, then scan unlocked.
    std::vector<unsigned long long> vt_rvas;
    std::string cname, cqualified;
    {
        std::lock_guard<std::mutex> lk(g_rtti_mu);
        if (!g_rtti_ready || (!module.empty() && module != g_rtti_module)) {
            if (!rtti_build_locked(module.c_str()) && !g_rtti_ready)
                return std::string("{\"ok\":false,\"error\":\"rtti_scan_failed\",\"detail\":\"") +
                       json_escape(g_rtti_error) + "\",\"version\":\"" + BRIDGE_VERSION + "\"}";
        }
        std::string key = rtti_match_key(name);
        auto it = g_rtti_index.find(key);
        if (it == g_rtti_index.end()) it = g_rtti_index.find(name);
        if (it == g_rtti_index.end())
            return std::string("{\"ok\":false,\"error\":\"class_not_found\",\"name\":\"") +
                   json_escape(name) + "\",\"hint\":\"matches the last name segment; strips legacy V prefix\",\"version\":\"" +
                   BRIDGE_VERSION + "\"}";
        const RttiClass& c = g_rtti_classes[it->second];
        cname = c.name;
        cqualified = c.qualified;
        for (const auto& vt : c.vts) vt_rvas.push_back(vt.rva);
    }
    HMODULE hm = obj_find_sandbox_module();
    if (!hm)
        return std::string("{\"ok\":false,\"error\":\"module_not_loaded\",\"detail\":\"libSandboxGame.dll not in this process\",\"version\":\"") +
               BRIDGE_VERSION + "\"}";
    const unsigned long long mbase = (unsigned long long)(uintptr_t)hm;
    // Runtime vtable VAs = runtime module base + RVA (RTTI rvas come from the file image).
    unsigned long long targets[8];
    int nvals = 0;
    for (unsigned long long rva : vt_rvas) {
        if (nvals >= 8) break;
        targets[nvals++] = mbase + rva;
    }
    if (read_bytes < 0) read_bytes = 0;
    if (read_bytes > 512) read_bytes = 512;
    if (max_results < 1) max_results = 1;
    if (max_results > 200) max_results = 200;
    unsigned long long scan_cap = scan_cap_mb * 1024ull * 1024ull;
    if (scan_cap < 64ull * 1024ull * 1024ull) scan_cap = 64ull * 1024ull * 1024ull;      // >= 64 MB
    if (scan_cap > 64ull * 1024ull * 1024ull * 1024ull) scan_cap = 64ull * 1024ull * 1024ull * 1024ull;  // <= 64 GB

    unsigned long long t0 = GetTickCount64();
    SYSTEM_INFO si;
    GetSystemInfo(&si);
    HANDLE proc = GetCurrentProcess();
    std::vector<unsigned char> chunk(4u * 1024u * 1024u);  // 4 MB reusable scan buffer
    // Self-exclusion ranges: this request thread's stack (holds targets[]/tmp[],
    // both of which contain runtime vtable values that would self-match) and the
    // chunk buffer (holds copies of scanned game memory, same problem).
    uintptr_t stack_lo = 0, stack_hi = 0;
    {
        MEMORY_BASIC_INFORMATION smb;
        if (VirtualQuery((LPCVOID)&targets, &smb, sizeof(smb))) {
            stack_lo = (uintptr_t)smb.BaseAddress;
            stack_hi = stack_lo + smb.RegionSize;
        }
    }
    const uintptr_t chunk_lo = (uintptr_t)chunk.data();
    const uintptr_t chunk_hi = chunk_lo + chunk.size();
    std::string inst_json;
    int found_total = 0;
    bool truncated = false;
    bool scan_capped = false;
    unsigned long long scanned = 0;
    uintptr_t addr = 0;
    const uintptr_t max_addr = (uintptr_t)si.lpMaximumApplicationAddress;
    while (addr < max_addr) {
        MEMORY_BASIC_INFORMATION mbi;
        if (!VirtualQuery((LPCVOID)addr, &mbi, sizeof(mbi))) break;
        if (mbi.State == MEM_COMMIT && obj_region_readable(mbi.Protect) && mbi.RegionSize >= 8) {
            if (scanned + mbi.RegionSize > scan_cap) { scan_capped = true; break; }
            scanned += mbi.RegionSize;
            // Chunked ReadProcessMemory(self): bad/freed pages fail the copy, never crash.
            const unsigned char* rbase = (const unsigned char*)mbi.BaseAddress;
            size_t remaining = mbi.RegionSize;
            while (remaining >= 8 && found_total < max_results) {
                size_t take = remaining < chunk.size() ? remaining : chunk.size();
                size_t got = obj_read_region(proc, rbase, take, chunk.data(), chunk.size());
                if (got < 8) break;  // unreadable tail: skip the rest of this region
                size_t n = got / 8;
                unsigned long long hits[64];
                int nh = 0;
                for (size_t i = 0; i < n; ++i) {
                    unsigned long long v = ((const unsigned long long*)chunk.data())[i];
                    for (int k = 0; k < nvals; ++k) {
                        if (v == targets[k]) {
                            uintptr_t ha = (uintptr_t)(rbase + i * 8);
                            // skip self-matches: our own stack and scan buffer
                            if ((ha >= stack_lo && ha < stack_hi) || (ha >= chunk_lo && ha < chunk_hi))
                                break;
                            if (nh < 64) hits[nh++] = (unsigned long long)ha;
                            break;
                        }
                    }
                    if (found_total + nh >= max_results) break;
                }
                for (int i = 0; i < nh && found_total < max_results; ++i) {
                    if (!inst_json.empty()) inst_json += ",";
                    inst_json += "{\"addr\":\"0x";
                    char hbuf[64];
                    snprintf(hbuf, sizeof(hbuf), "%llx", hits[i]);
                    inst_json += hbuf;
                    inst_json += "\",\"region_type\":\"";
                    inst_json += obj_region_type(mbi.Type);
                    inst_json += "\",\"protect\":\"";
                    inst_json += obj_protect_json(mbi.Protect);
                    inst_json += "\"";
                    if (read_bytes > 0) {
                        const uintptr_t hend = (uintptr_t)mbi.BaseAddress + mbi.RegionSize;
                        size_t want = (size_t)read_bytes;
                        if ((uintptr_t)hits[i] + want > hend) want = (size_t)(hend - (uintptr_t)hits[i]);
                        unsigned char tmp[512];
                        SIZE_T rgot = 0;
                        if (want > 0 && ReadProcessMemory(proc, (LPCVOID)hits[i], tmp, want, &rgot) && rgot > 0) {
                            inst_json += ",\"hex\":\"";
                            static const char* HX = "0123456789abcdef";
                            for (SIZE_T b = 0; b < rgot; ++b) {
                                inst_json += HX[tmp[b] >> 4];
                                inst_json += HX[tmp[b] & 0xF];
                            }
                            inst_json += "\"";
                        } else {
                            inst_json += ",\"hex_read_failed\":true";
                        }
                    }
                    inst_json += "}";
                    ++found_total;
                }
                rbase += got;
                remaining -= got;
            }
            if (found_total >= max_results) { truncated = true; break; }
        }
        addr = (uintptr_t)mbi.BaseAddress + mbi.RegionSize;
    }
    double elapsed = (double)(GetTickCount64() - t0);
    record_event(LVL_INFO, "objects",
                 "heap scan '" + cname + "': " + std::to_string(found_total) + " instance(s)",
                 "", elapsed);

    std::string s = std::string("{\"ok\":true,\"version\":\"") + BRIDGE_VERSION + "\",\"name\":\"" +
                    json_escape(cname) + "\",\"qualified\":\"" + json_escape(cqualified) +
                    "\",\"module_base\":\"0x";
    char buf[64];
    snprintf(buf, sizeof(buf), "%llx", mbase);
    s += buf;
    s += "\",\"vtables\":[";
    for (int i = 0; i < nvals; ++i) {
        if (i) s += ",";
        snprintf(buf, sizeof(buf), "\"0x%llx\"", targets[i]);
        s += buf;
    }
    s += "],\"instances\":[";
    s += inst_json;
    s += "],\"instances_found\":" + std::to_string(found_total) +
         ",\"truncated\":" + std::string(truncated ? "true" : "false") +
         ",\"scan_capped\":" + std::string(scan_capped ? "true" : "false") +
         ",\"scanned_mb\":" + std::to_string(scanned / (1024ull * 1024ull)) +
         ",\"elapsed_ms\":" + num2(elapsed) + "}";
    return s;
}

// Builds JSON for GET /probe (v2.7): arbitrary-address read-only memory read via
// ReadProcessMemory(self). Crash-safe: bad/freed pages just fail the copy. Output
// includes raw hex, the first qwords decoded for pointer inspection, and, when the
// address lands inside the sandbox module, its file-image RVA (for offline class
// cross-reference via sdk_verify/vtable_disasm).
static std::string probe_json(const std::string& addr_str, int read_bytes) {
    if (addr_str.empty())
        return std::string("{\"ok\":false,\"error\":\"missing_addr\",\"hint\":\"GET /probe?addr=0x1A2B3C4D&read=64\",\"version\":\"") +
               BRIDGE_VERSION + "\"}";
    const unsigned long long addr = strtoull(addr_str.c_str(), nullptr, 16);
    if (addr == 0)
        return std::string("{\"ok\":false,\"error\":\"bad_addr\",\"addr\":\"") + addr_str +
               "\",\"version\":\"" + BRIDGE_VERSION + "\"}";
    if (read_bytes < 1) read_bytes = 1;
    if (read_bytes > 512) read_bytes = 512;
    unsigned char buf[512];
    SIZE_T got = 0;
    if (!ReadProcessMemory(GetCurrentProcess(), (LPCVOID)(uintptr_t)addr, buf,
                           (SIZE_T)read_bytes, &got) || got == 0)
        return std::string("{\"ok\":false,\"error\":\"read_failed\",\"addr\":\"0x") +
               [](unsigned long long a){ char b[32]; snprintf(b, sizeof(b), "%llx", a); return std::string(b); }(addr) +
               "\",\"want\":" + std::to_string(read_bytes) +
               ",\"hint\":\"page not committed/readable, or addr unmapped\",\"version\":\"" +
               BRIDGE_VERSION + "\"}";
    static const char* HX = "0123456789abcdef";
    std::string hex;
    hex.reserve(got * 2);
    for (SIZE_T b = 0; b < got; ++b) {
        hex += HX[buf[b] >> 4];
        hex += HX[buf[b] & 0xF];
    }
    // qword decode (complete qwords only, max 8) for fast pointer/vtable inspection
    std::string qw;
    const size_t nq = got / 8 < 8 ? got / 8 : 8;
    for (size_t i = 0; i < nq; ++i) {
        unsigned long long v = ((const unsigned long long*)buf)[i];
        if (!qw.empty()) qw += ",";
        char b[32];
        snprintf(b, sizeof(b), "\"0x%llx\"", v);
        qw += b;
    }
    // module-relative RVA when the address is inside the sandbox module image
    std::string rva_json;
    if (HMODULE hm = obj_find_sandbox_module()) {
        MODULEINFO mi;
        if (GetModuleInformation(GetCurrentProcess(), hm, &mi, sizeof(mi)) &&
            addr >= (unsigned long long)(uintptr_t)mi.lpBaseOfDll &&
            addr < (unsigned long long)(uintptr_t)mi.lpBaseOfDll + mi.SizeOfImage) {
            char b[32];
            snprintf(b, sizeof(b), "%llx", addr - (unsigned long long)(uintptr_t)mi.lpBaseOfDll);
            rva_json = std::string(",\"module_rva\":\"0x") + b + "\"";
        }
    }
    double elapsed = 0.0;  // single RPM call: negligible, skip timing
    record_event(LVL_DEBUG, "probe", "probe 0x" + [&]{ char b[32]; snprintf(b, sizeof(b), "%llx", addr); return std::string(b); }() +
                 " read " + std::to_string(got) + "B", "", elapsed);
    std::string s = std::string("{\"ok\":true,\"version\":\"") + BRIDGE_VERSION + "\",\"addr\":\"0x" +
                    [&]{ char b[32]; snprintf(b, sizeof(b), "%llx", addr); return std::string(b); }() +
                    "\",\"read\":" + std::to_string(got) + ",\"hex\":\"" + hex + "\"";
    if (!qw.empty()) s += ",\"qwords\":[" + qw + "]";
    s += rva_json + "}";
    return s;
}

// WCoord: engine coordinate triple {int32 x, y, z} passed by pointer (rdx) to
// World::slot85 / slot128-style native methods. Constructed on the calling thread
// stack so no arbitrary memory write is ever needed.
struct MWCoord3 { int32_t x, y, z; };

// Parse "X,Y,Z" (decimal or 0x hex) into an int32 triple. Strict: exactly 3 fields.
static bool parse_coord3(const std::string& s, MWCoord3& out) {
    if (s.empty()) return false;
    int32_t v[3];
    size_t pos = 0;
    for (int i = 0; i < 3; ++i) {
        if (pos >= s.size()) return false;
        size_t start = pos;
        while (pos < s.size() && s[pos] != ',') ++pos;
        if (i < 2) {
            if (pos >= s.size() || s[pos] != ',') return false;
        } else if (pos != s.size()) {
            return false;
        }
        std::string tok = s.substr(start, pos - start);
        if (tok.empty()) return false;
        const bool hex = tok.size() > 2 && tok[0] == '0' && (tok[1] == 'x' || tok[1] == 'X');
        errno = 0;
        char* end = nullptr;
        long long n = strtoll(tok.c_str(), &end, hex ? 16 : 10);
        if (errno || !end || *end != '\0' || n < -2147483648LL || n > 2147483647LL)
            return false;
        v[i] = (int32_t)n;
        if (i < 2) ++pos;
    }
    out = {v[0], v[1], v[2]};
    return true;
}

// ---------------------------------------------------------------------------
// v2.7.6 function admission guard (crash #2 lesson encoded in C++, not just docs).
// Only vetted pure-engine slots are callable by default; composite functions that
// reference lua51 imports or concatenate Lua callback names are blacklisted.
struct VettedSlot { const char* cls; int slot; const char* desc; };
static const VettedSlot kVettedSlots[] = {
    {"MainWorldProxy", 25, "pure getter: returns inner object (+0x08)"},
    {"World", 85, "pure block write: bool(World*, WCoord*, blockid, state, src=3)"},
    {"World", 128, "state conversion: int(World*, blockid), read-only"},
};
static const unsigned long long kForbiddenRvas[] = {
    0x1bf5560ULL,  // setBlockEx composite: writes + OnCreate/Block.Add Lua callbacks (crash #2)
};

static bool slot_vetted(const std::string& name, int slot) {
    for (const auto& v : kVettedSlots) {
        if (slot == v.slot && _stricmp(name.c_str(), v.cls) == 0) return true;
    }
    return false;
}

static bool rva_forbidden(unsigned long long rva) {
    for (unsigned long long f : kForbiddenRvas) if (rva == f) return true;
    return false;
}

// Shared tail for /callv: module guard, obj readability check, MS x64 call, JSON.
// v2.7.3: x4/x5 are passed as STACK args (5th/6th params).
// v2.7.4: optional coord replaces arg1 with a stack-allocated MWCoord3 pointer.
static std::string callv_exec_json(unsigned long long obj, unsigned long long func,
                                   unsigned long long x1, unsigned long long x2, unsigned long long x3,
                                   unsigned long long x4, unsigned long long x5,
                                   const MWCoord3* coord = nullptr) {
    HMODULE hm = obj_find_sandbox_module();
    if (!hm)
        return std::string("{\"ok\":false,\"error\":\"module_not_loaded\",\"version\":\"") + BRIDGE_VERSION + "\"}";
    MODULEINFO mi;
    if (!GetModuleInformation(GetCurrentProcess(), hm, &mi, sizeof(mi)))
        return std::string("{\"ok\":false,\"error\":\"module_info_failed\",\"version\":\"") + BRIDGE_VERSION + "\"}";
    const unsigned long long base = (unsigned long long)(uintptr_t)mi.lpBaseOfDll;
    const unsigned long long limit = base + mi.SizeOfImage;
    char buf[64];
    if (func < base || func >= limit)
        return std::string("{\"ok\":false,\"error\":\"func_outside_module\",\"func\":\"0x") +
               [](unsigned long long v){ char b[32]; snprintf(b, sizeof(b), "%llx", v); return std::string(b); }(func) +
               "\",\"hint\":\"func must be inside libSandboxGame.dll image\",\"version\":\"" +
               BRIDGE_VERSION + "\"}";
    if (rva_forbidden(func - base))
        return std::string("{\"ok\":false,\"error\":\"func_blacklisted\",\"func_rva\":\"0x") +
               [](unsigned long long v){ char b[32]; snprintf(b, sizeof(b), "%llx", v); return std::string(b); }(func - base) +
               "\",\"hint\":\"composite function invokes Lua VM callbacks; use its pure-engine vtable slot instead\",\"version\":\"" +
               BRIDGE_VERSION + "\"}";
    unsigned char probe8[8];
    SIZE_T got8 = 0;
    if (!ReadProcessMemory(GetCurrentProcess(), (LPCVOID)(uintptr_t)obj, probe8, 8, &got8))
        return std::string("{\"ok\":false,\"error\":\"obj_not_readable\",\"obj\":\"0x") +
               [](unsigned long long v){ char b[32]; snprintf(b, sizeof(b), "%llx", v); return std::string(b); }(obj) +
               "\",\"version\":\"" + BRIDGE_VERSION + "\"}";
    using fn5 = unsigned long long (*)(void*, unsigned long long, unsigned long long,
                                       unsigned long long, unsigned long long, unsigned long long);
    LARGE_INTEGER c0, c1;
    QueryPerformanceCounter(&c0);
    unsigned long long ret;
    ret = ((fn5)(uintptr_t)func)((void*)(uintptr_t)obj, x1, x2, x3, x4, x5);
    QueryPerformanceCounter(&c1);
    LARGE_INTEGER freq;
    QueryPerformanceFrequency(&freq);
    const double us = (double)(c1.QuadPart - c0.QuadPart) * 1000000.0 / (double)freq.QuadPart;
    std::string s = std::string("{\"ok\":true,\"version\":\"") + BRIDGE_VERSION + "\",\"obj\":\"0x";
    snprintf(buf, sizeof(buf), "%llx", obj);
    s += buf;
    s += "\",\"func\":\"0x";
    snprintf(buf, sizeof(buf), "%llx", func);
    s += buf;
    s += "\",\"ret\":\"0x";
    snprintf(buf, sizeof(buf), "%llx", ret);
    s += buf;
    s += "\",\"elapsed_us\":" + std::to_string(us).substr(0, 8);
    if (coord) {
        s += ",\"coord\":[" + std::to_string(coord->x) + "," + std::to_string(coord->y) +
             "," + std::to_string(coord->z) + "]";
    }
    if (x4 || x5) {
        s += ",\"args\":[\"0x";
        snprintf(buf, sizeof(buf), "%llx", x1); s += buf;
        s += "\",\"0x";
        snprintf(buf, sizeof(buf), "%llx", x2); s += buf;
        s += "\",\"0x";
        snprintf(buf, sizeof(buf), "%llx", x3); s += buf;
        s += "\",\"0x";
        snprintf(buf, sizeof(buf), "%llx", x4); s += buf;
        s += "\",\"0x";
        snprintf(buf, sizeof(buf), "%llx", x5); s += buf;
        s += "\"]";
    }
    s += "}";
    return s;
}

// Resolve a vtable slot target with RTTI instance-of guard. Returns "" on success,
// otherwise a complete JSON error response. Shared by /callv and /block_write.
static std::string resolve_slot_target(const std::string& obj_str, const std::string& name,
                                       int slot, unsigned long long& obj,
                                       unsigned long long& fva, std::string& cname) {
    if (slot < 0)
        return std::string("{\"ok\":false,\"error\":\"bad_slot\",\"slot\":") + std::to_string(slot) +
               ",\"version\":\"" + BRIDGE_VERSION + "\"}";
    std::vector<unsigned long long> vt_rvas;
    {
        std::lock_guard<std::mutex> lk(g_rtti_mu);
        if (!g_rtti_ready && !rtti_build_locked(nullptr) && !g_rtti_ready)
            return std::string("{\"ok\":false,\"error\":\"rtti_scan_failed\",\"version\":\"") + BRIDGE_VERSION + "\"}";
        std::string key = rtti_match_key(name);
        auto it = g_rtti_index.find(key);
        if (it == g_rtti_index.end()) it = g_rtti_index.find(name);
        if (it == g_rtti_index.end())
            return std::string("{\"ok\":false,\"error\":\"class_not_found\",\"name\":\"") +
                   json_escape(name) + "\",\"version\":\"" + BRIDGE_VERSION + "\"}";
        for (const auto& vt : g_rtti_classes[it->second].vts) vt_rvas.push_back(vt.rva);
        cname = g_rtti_classes[it->second].name;
    }
    HMODULE hm = obj_find_sandbox_module();
    if (!hm)
        return std::string("{\"ok\":false,\"error\":\"module_not_loaded\",\"version\":\"") + BRIDGE_VERSION + "\"}";
    const unsigned long long mbase = (unsigned long long)(uintptr_t)hm;
    obj = strtoull(obj_str.c_str(), nullptr, 16);
    unsigned long long obj_vt = 0;
    unsigned char hdr[8];
    SIZE_T hg = 0;
    if (ReadProcessMemory(GetCurrentProcess(), (LPCVOID)(uintptr_t)obj, hdr, 8, &hg))
        obj_vt = *(unsigned long long*)hdr;
    bool owned = false;
    for (unsigned long long rva : vt_rvas) {
        if (obj_vt == mbase + rva) owned = true;
    }
    auto hexstr = [](unsigned long long v) { char b[32]; snprintf(b, sizeof(b), "%llx", v); return std::string(b); };
    if (!owned)
        return std::string("{\"ok\":false,\"error\":\"not_instance\",\"name\":\"") +
               json_escape(cname) + "\",\"obj_vtable\":\"0x" + hexstr(obj_vt) +
               "\",\"hint\":\"obj->vtable does not match any vtable of this class\",\"version\":\"" +
               BRIDGE_VERSION + "\"}";
    MODULEINFO mi;
    if (!GetModuleInformation(GetCurrentProcess(), hm, &mi, sizeof(mi)))
        return std::string("{\"ok\":false,\"error\":\"module_info_failed\",\"version\":\"") + BRIDGE_VERSION + "\"}";
    const unsigned long long base = (unsigned long long)(uintptr_t)mi.lpBaseOfDll;
    const unsigned long long limit = base + mi.SizeOfImage;
    if (!ReadProcessMemory(GetCurrentProcess(), (LPCVOID)(uintptr_t)(obj_vt + (unsigned long long)slot * 8),
                           &fva, 8, &hg) || fva < base || fva >= limit)
        return std::string("{\"ok\":false,\"error\":\"slot_out_of_range\",\"name\":\"") +
               json_escape(cname) + "\",\"slot\":" + std::to_string(slot) +
               ",\"version\":\"" + BRIDGE_VERSION + "\"}";
    if (rva_forbidden(fva - base))
        return std::string("{\"ok\":false,\"error\":\"func_blacklisted\",\"name\":\"") +
               json_escape(cname) + "\",\"slot\":" + std::to_string(slot) +
               ",\"hint\":\"resolved slot hits a blacklisted Lua composite function\",\"version\":\"" +
               BRIDGE_VERSION + "\"}";
    // v2.7.6: default-deny unvetted slots; opt in via /config {features:{callv_unvetted:true}}
    if (!slot_vetted(cname, slot) && !slot_vetted(name, slot) && !feat_enabled("callv_unvetted"))
        return std::string("{\"ok\":false,\"error\":\"slot_not_vetted\",\"name\":\"") +
               json_escape(cname) + "\",\"slot\":" + std::to_string(slot) +
               ",\"hint\":\"slot is not in the vetted pure-engine whitelist; verify offline with tools/vtable_disasm.py, then enable callv_unvetted via /config\",\"version\":\"" +
               BRIDGE_VERSION + "\"}";
    return "";
}

// Builds JSON for GET /callv (v2.7.1): direct native method call — the L1 payoff
// endpoint. Calls func(obj, arg1..arg5) with the MS x64 convention (rcx=obj,
// arg4/arg5 passed on the stack, v2.7.3) on the calling (HTTP) thread and
// returns rax. Safety rails:
//   - func must lie inside the sandbox module image (prevents calling wild pointers);
//   - obj is RPM-validated readable (8 bytes) before the call;
//   - no floating-point args: up to 5 integer params (rdx/r8/r9 + 2 stack);
//   - feature group "callv" toggleable via /config; slot semantics must be vetted
//     offline (vtable_disasm) before use — start with proven pure getters.
//
// v2.7.4: coord=X,Y,Z constructs MWCoord3 on the calling thread stack and passes
// its pointer as arg1 (rdx) — enables World slot 85 (pure block write) without
// arbitrary memory writes.
//
// PREFERRED slot mode (v2.7.2): ?obj=..&name=Class&slot=N resolves the function
// address from the live vtable memory (RTTI-validated) and additionally checks
// that obj->vtable == class vtable (instance-of guard). Never hand-derive func
// addresses — a mid-instruction address crashed the game once (2027-01-01).
static std::string callv_json(const std::string& obj_str, const std::string& func_str,
                              const std::string& name, int slot,
                              const std::string& a1, const std::string& a2, const std::string& a3,
                              const std::string& a4, const std::string& a5,
                              const std::string& coord_str) {
    if (obj_str.empty())
        return std::string("{\"ok\":false,\"error\":\"missing_args\",\"hint\":\"GET /callv?obj=0x..&name=Class&slot=N (preferred) or &func=0x.., [&arg1=&arg2=&arg3=&arg4=&arg5=] (hex, arg4/arg5 passed on stack), [&coord=X,Y,Z] (replaces arg1 with stack WCoord*)\",\"version\":\"") +
               BRIDGE_VERSION + "\"}";
    MWCoord3 coord;
    const bool has_coord = !coord_str.empty();
    if (has_coord && !parse_coord3(coord_str, coord))
        return std::string("{\"ok\":false,\"error\":\"bad_coord\",\"hint\":\"coord must be X,Y,Z (three int32, decimal or 0x hex)\",\"coord\":\"") +
               json_escape(coord_str) + "\",\"version\":\"" + BRIDGE_VERSION + "\"}";
    const unsigned long long x1 = has_coord ? (unsigned long long)(uintptr_t)&coord
                                            : strtoull(a1.c_str(), nullptr, 16);
    const unsigned long long x2 = strtoull(a2.c_str(), nullptr, 16);
    const unsigned long long x3 = strtoull(a3.c_str(), nullptr, 16);
    const unsigned long long x4 = strtoull(a4.c_str(), nullptr, 16);
    const unsigned long long x5 = strtoull(a5.c_str(), nullptr, 16);
    // Slot mode: resolve func from live vtable memory; guard obj's identity.
    if (!name.empty()) {
        unsigned long long obj = 0, fva = 0;
        std::string cname;
        std::string err = resolve_slot_target(obj_str, name, slot, obj, fva, cname);
        if (!err.empty()) return err;
        return callv_exec_json(obj, fva, x1, x2, x3, x4, x5, has_coord ? &coord : nullptr);
    }
    // Raw-func mode (kept for cross-verification; use slot mode in production)
    if (func_str.empty())
        return std::string("{\"ok\":false,\"error\":\"missing_args\",\"hint\":\"GET /callv?obj=0x..&name=Class&slot=N (preferred) or &func=0x..\",\"version\":\"") +
               BRIDGE_VERSION + "\"}";
    const unsigned long long obj = strtoull(obj_str.c_str(), nullptr, 16);
    const unsigned long long func = strtoull(func_str.c_str(), nullptr, 16);
    return callv_exec_json(obj, func, x1, x2, x3, x4, x5, has_coord ? &coord : nullptr);
}

// ---------------------------------------------------------------------------
// POST /block_write (v2.7.5): batched native block write in one HTTP round trip.
// Body: {"obj":"0x..","name":"World","slot":85,"src":3,
//        "items":[{"x":10,"y":60,"z":8,"blockid":605,"state":0}, ...]}
//       items may also be compact 5-element arrays [x,y,z,blockid,state].
// Loop calls fn5(obj, &coord, blockid, state, src, 0) on the HTTP thread —
// resolved via RTTI instance-of guard, no Lua VM / callback chain involvement.
static constexpr size_t MAX_BLOCK_WRITE_ITEMS = 20000;

static void handle_block_write(const std::string& body, std::string& out, int& status) {
    JVal j;
    if (!parse_json(body, j) || j.type != JVal::OBJ) {
        status = 400;
        out = make_error_json("request", "invalid json body");
        return;
    }
    const std::string obj_str = j.s("obj");
    const std::string name = j.s("name", "World");
    const int slot = j.i("slot", 85);
    const unsigned long long src = (unsigned long long)j.i("src", 3);
    const JVal* items = j.get("items");
    if (obj_str.empty() || !items || items->type != JVal::ARR || items->arr.empty()) {
        status = 400;
        out = make_error_json("request", "obj and non-empty items array required");
        return;
    }
    if (items->arr.size() > MAX_BLOCK_WRITE_ITEMS) {
        status = 400;
        out = make_error_json("request", "too many items (max 20000)");
        return;
    }
    unsigned long long obj = 0, fva = 0;
    std::string cname;
    std::string err = resolve_slot_target(obj_str, name, slot, obj, fva, cname);
    if (!err.empty()) { status = 400; out = err; return; }
    unsigned char probe8[8];
    SIZE_T got8 = 0;
    if (!ReadProcessMemory(GetCurrentProcess(), (LPCVOID)(uintptr_t)obj, probe8, 8, &got8)) {
        status = 400;
        out = std::string("{\"ok\":false,\"error\":\"obj_not_readable\",\"obj\":\"") + json_escape(obj_str) +
              "\",\"version\":\"" + BRIDGE_VERSION + "\"}";
        return;
    }
    using fn5 = unsigned long long (*)(void*, unsigned long long, unsigned long long,
                                       unsigned long long, unsigned long long, unsigned long long);
    auto fn = (fn5)(uintptr_t)fva;
    size_t done = 0, failed = 0, skipped = 0;
    unsigned long long last_ret = 0;
    LARGE_INTEGER c0, c1;
    QueryPerformanceCounter(&c0);
    for (const auto& it : items->arr) {
        int x = 0, y = 0, z = 0, bid = 0, st = 0;
        if (it.type == JVal::ARR && it.arr.size() >= 5) {
            x = (int)it.arr[0].num; y = (int)it.arr[1].num; z = (int)it.arr[2].num;
            bid = (int)it.arr[3].num; st = (int)it.arr[4].num;
        } else if (it.type == JVal::OBJ) {
            x = it.i("x"); y = it.i("y"); z = it.i("z");
            bid = it.i("blockid"); st = it.i("state", 0);
        } else {
            ++skipped;
            continue;
        }
        MWCoord3 coord = {(int32_t)x, (int32_t)y, (int32_t)z};
        last_ret = fn((void*)(uintptr_t)obj, (unsigned long long)(uintptr_t)&coord,
                      (unsigned long long)(uint32_t)bid, (unsigned long long)(uint32_t)st, src, 0);
        ++done;
        if (!last_ret) ++failed;
    }
    QueryPerformanceCounter(&c1);
    LARGE_INTEGER freq;
    QueryPerformanceFrequency(&freq);
    const double us = (double)(c1.QuadPart - c0.QuadPart) * 1000000.0 / (double)freq.QuadPart;
    char buf[64];
    out = std::string("{\"ok\":true,\"version\":\"") + BRIDGE_VERSION + "\",\"obj\":\"";
    snprintf(buf, sizeof(buf), "%llx", obj);
    out += buf;
    out += "\",\"name\":\"" + json_escape(cname) + "\",\"slot\":" + std::to_string(slot) +
           ",\"done\":" + std::to_string(done) +
           ",\"failed\":" + std::to_string(failed) +
           ",\"skipped\":" + std::to_string(skipped) +
           ",\"elapsed_us\":" + std::to_string(us).substr(0, 8) +
           ",\"per_us\":" + (done ? std::to_string(us / (double)done).substr(0, 8) : std::string("0")) +
           ",\"last_ret\":\"";
    snprintf(buf, sizeof(buf), "0x%llx", last_ret);
    out += std::string(buf) + "\"}";
}

// GET /slot_policy: self-describing admission guard (always enabled diagnostic).
static std::string slot_policy_json() {
    std::string s = std::string("{\"ok\":true,\"version\":\"") + BRIDGE_VERSION +
                    "\",\"allow_unvetted\":" + (feat_enabled("callv_unvetted") ? "true" : "false") +
                    ",\"vetted\":[";
    bool first = true;
    for (const auto& v : kVettedSlots) {
        if (!first) s += ",";
        first = false;
        s += "{\"class\":\"" + json_escape(v.cls) + "\",\"slot\":" + std::to_string(v.slot) +
             ",\"desc\":\"" + json_escape(v.desc) + "\"}";
    }
    s += "],\"forbidden_rvas\":[";
    first = true;
    for (unsigned long long r : kForbiddenRvas) {
        if (!first) s += ",";
        first = false;
        char b[32]; snprintf(b, sizeof(b), "\"0x%llx\"", r);
        s += b;
    }
    s += "]}";
    return s;
}

#ifdef MW_STANDALONE_CLI
// CLI mode (offline verification, no injection): mw_bridge_cli.exe <dll> [class ...]
// Prints the same JSON as GET /rtti so results can be cross-checked against sdk_verify.py.
static int rtti_cli_main(int argc, char** argv) {
    if (argc < 2) { fprintf(stderr, "usage: %s <dll> [class ...]\n", argv[0]); return 2; }
    std::lock_guard<std::mutex> lk(g_rtti_mu);
    if (!rtti_build_locked(argv[1]) && !g_rtti_ready) {
        printf("{\"ok\":false,\"error\":\"rtti_scan_failed\",\"detail\":\"%s\"}\n", g_rtti_error.c_str());
        return 1;
    }
    printf("{\"ok\":true,\"module\":\"%s\",\"classes\":%d,\"td_count\":%d,\"col_count\":%d,"
           "\"vtable_count\":%d,\"build_ms\":%.1f",
           g_rtti_module.c_str(), (int)g_rtti_classes.size(), g_rtti_td_count, g_rtti_col_count,
           g_rtti_vt_count, g_rtti_elapsed_ms);
    for (int a = 2; a < argc; ++a) {
        std::string key = rtti_match_key(argv[a]);
        auto it = g_rtti_index.find(key);
        if (it == g_rtti_index.end()) it = g_rtti_index.find(argv[a]);
        if (it == g_rtti_index.end()) {
            printf(",\"%s\":{\"ok\":false,\"error\":\"class_not_found\"}", argv[a]);
            continue;
        }
        const RttiClass& c = g_rtti_classes[it->second];
        printf(",\"%s\":{\"ok\":true,\"qualified\":\"%s\",\"vtables\":[", c.name.c_str(), c.qualified.c_str());
        for (size_t i = 0; i < c.vts.size(); ++i)
            printf("%s{\"rva\":%llu,\"funcs\":%d}", i ? "," : "", c.vts[i].rva, c.vts[i].funcs);
        printf("]}");
    }
    printf("}\n");
    return 0;
}

int main(int argc, char** argv) { return rtti_cli_main(argc, argv); }
#endif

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

static std::string capabilities_json() {
    bool sessions = p_lua_setfenv && p_lua_getfield && p_lua_setfield && p_lua_createtable && p_lua_setmetatable && p_lua_remove && p_lua_pushvalue;
    bool timeout_guard = p_lua_sethook && p_lua_gethook && p_lua_pushstring && p_lua_error;
    bool reflect = p_lua_rawget && p_lua_getfield && p_lua_topointer;
    std::string s = "{\"ok\":true,\"name\":\"mw_bridge\",\"version\":\"";
    s += BRIDGE_VERSION;
    s += "\",\"protocol\":2,\"pid\":";
    s += std::to_string((unsigned long)GetCurrentProcessId());
    s += ",\"port\":";
    s += std::to_string((unsigned)g_port);
    s += ",\"features\":{\"sessions\":";
    s += sessions ? "true" : "false";
    s += ",\"batch\":true,\"api_reflect\":";
    s += reflect ? "true" : "false";
    s += ",\"logs\":true,\"lua_timeout\":";
    s += timeout_guard ? "true" : "false";
    s += ",\"stream\":true,\"watch\":true,\"wait\":true,\"stdio\":false,\"config\":true";
    s += ",\"runtime\":";
    {
        std::lock_guard<std::mutex> lk(g_feat_mu);
        features_json_locked(s);
    }
    s += "}";
    s += ",\"limits\":{\"log_events\":" + std::to_string((int)MAX_EVENT_RING);
    s += ",\"batch_items\":32,\"lua_timeout_ms_max\":120000,\"lua_result_depth\":4,\"lua_result_items_per_table\":80";
    s += ",\"watches\":32,\"watch_interval_ms_min\":50,\"watch_timeout_ms_max\":5000";
    s += ",\"stream_wait_ms_max\":30000,\"wait_timeout_ms_max\":60000}";
    s += ",\"endpoints\":[";
    s += "{\"method\":\"GET\",\"path\":\"/health\",\"desc\":\"service status, counters and features\"},";
    s += "{\"method\":\"GET\",\"path\":\"/state\",\"desc\":\"lua_State capture status\"},";
    s += "{\"method\":\"GET\",\"path\":\"/modules\",\"desc\":\"loaded modules of the game process\"},";
    s += "{\"method\":\"GET\",\"path\":\"/rtti\",\"desc\":\"RTTI class index: GET summary; ?name=X -> vtable RVAs+func slots (L1 foundation, version-independent)\"},";
    s += "{\"method\":\"GET\",\"path\":\"/objects\",\"desc\":\"heap scan for live instances: ?name=Class&read=64&max=20&scan_mb=4096 -> instance addresses (+hex preview); read-only, SEH-guarded\"},";
    s += "{\"method\":\"GET\",\"path\":\"/probe\",\"desc\":\"arbitrary read-only memory read: ?addr=0x1A2B3C&read=64 -> hex + first qwords + module_rva (crash-safe via ReadProcessMemory)\"},";
    s += "{\"method\":\"GET\",\"path\":\"/callv\",\"desc\":\"L1 direct native call: ?obj=0x..&name=Class&slot=N (preferred) or &func=0x.., [&arg1=&arg2=&arg3=&arg4=&arg5=] (hex, arg4/arg5 on stack), [&coord=X,Y,Z] (stack WCoord* as arg1) -> rax; func must be inside module image; vet slots offline first\"},";
    s += "{\"method\":\"POST\",\"path\":\"/block_write\",\"desc\":\"Batched native block write: {obj,name,slot,src,items:[{x,y,z,blockid,state}]} (or [x,y,z,blockid,state]); loops pure-engine slot in one HTTP round trip (max 20000 items)\"},";
    s += "{\"method\":\"GET\",\"path\":\"/slot_policy\",\"desc\":\"Function admission guard: vetted slots, blacklisted RVAs, callv_unvetted feature state\"},";
    s += "{\"method\":\"GET\",\"path\":\"/capabilities\",\"desc\":\"this self-description\"},";
    s += "{\"method\":\"GET\",\"path\":\"/config\",\"desc\":\"runtime feature switches (read live map)\"},";
    s += "{\"method\":\"POST\",\"path\":\"/config\",\"desc\":\"toggle endpoint groups: {features:{lua:false,...}, persist?}\"},";
    s += "{\"method\":\"GET\",\"path\":\"/logs\",\"desc\":\"query operation log ring: since, limit, level, event\"},";
    s += "{\"method\":\"GET\",\"path\":\"/stream\",\"desc\":\"long-poll event stream: since, wait_ms, limit, types, level\"},";
    s += "{\"method\":\"GET\",\"path\":\"/watch\",\"desc\":\"list state probes and their current snapshots\"},";
    s += "{\"method\":\"GET\",\"path\":\"/api\",\"desc\":\"reflect lua globals/tables: path, prefix, depth, limit\"},";
    s += "{\"method\":\"POST\",\"path\":\"/lua\",\"desc\":\"run lua: {code, session?, timeout_ms?} -> {ok, count, results}\"},";
    s += "{\"method\":\"POST\",\"path\":\"/batch\",\"desc\":\"run many snippets in one round trip: {items:[{code,label?,session?}]}\"},";
    s += "{\"method\":\"POST\",\"path\":\"/session/reset\",\"desc\":\"drop session environments: {session} or {all:true}\"},";
    s += "{\"method\":\"POST\",\"path\":\"/log\",\"desc\":\"append an agent log entry: {level, event, msg, detail}\"},";
    s += "{\"method\":\"POST\",\"path\":\"/logs/clear\",\"desc\":\"clear the in-memory operation log ring\"},";
    s += "{\"method\":\"POST\",\"path\":\"/watch\",\"desc\":\"register/replace a state probe: {name, code, interval_ms, timeout_ms}\"},";
    s += "{\"method\":\"POST\",\"path\":\"/unwatch\",\"desc\":\"remove a state probe: {name} or {all:true}\"},";
    s += "{\"method\":\"POST\",\"path\":\"/wait\",\"desc\":\"block until lua code returns truthy: {code, timeout_ms, interval_ms, session?}\"}";
    s += "]}";
    return s;
}

static std::string health_json() {
    bool sessions = p_lua_setfenv && p_lua_getfield && p_lua_setfield && p_lua_createtable && p_lua_setmetatable && p_lua_remove && p_lua_pushvalue;
    bool timeout_guard = p_lua_sethook && p_lua_gethook && p_lua_pushstring && p_lua_error;
    std::string s = "{\"ok\":true,\"version\":\"";
    s += BRIDGE_VERSION;
    s += "\",\"protocol\":2,\"pid\":";
    s += std::to_string((unsigned long)GetCurrentProcessId());
    s += ",\"port\":" + std::to_string((unsigned)g_port);
    s += ",\"lua_state\":";
    s += g_L.load() ? "true" : "false";
    s += ",\"lua_calls\":" + std::to_string((long)g_lua_calls);
    s += ",\"lua_errors\":" + std::to_string((long)g_lua_errors);
    s += ",\"requests\":" + std::to_string((long)g_req_count);
    char b[224];
    DWORD hwnd_tid = g_hwnd.load() ? GetWindowThreadProcessId(g_hwnd.load(), nullptr) : 0;
    snprintf(b, sizeof(b), ",\"hwnd\":\"0x%llx\",\"uptime_ms\":%llu,\"lua_tid\":%lu,\"hwnd_tid\":%lu,\"ui_timeouts\":%d",
             (unsigned long long)(uintptr_t)g_hwnd.load(),
             (unsigned long long)(GetTickCount64() - g_started_ms), (unsigned long)g_lua_tid.load(),
             (unsigned long)hwnd_tid, g_ui_timeouts.load());
    s += b;
    s += ",\"log_seq\":";
    {
        std::lock_guard<std::mutex> lk(g_evt_mu);
        s += std::to_string(g_evt_seq);
    }
    s += ",\"token_required\":";
    s += g_token.empty() ? "false" : "true";
    s += ",\"features\":{\"sessions\":";
    s += sessions ? "true" : "false";
    s += ",\"batch\":true,\"api_reflect\":true,\"logs\":true,\"lua_timeout\":";
    s += timeout_guard ? "true" : "false";
    s += ",\"stream\":true,\"watch\":true,\"wait\":true}}";
    return s;
}

static std::string state_json() {
    size_t wn = 0;
    {
        std::lock_guard<std::mutex> lk(g_watch_mu);
        wn = g_watches.size();
    }
    char b[320];
    snprintf(b, sizeof(b), "{\"ok\":true,\"lua_state\":%s,\"captures\":%d,\"lua_calls\":%ld,\"hwnd\":\"0x%llx\",\"log_seq\":%lld,\"watches\":%d,\"stream\":true}",
             g_L.load() ? "true" : "false", g_capture_count.load(), (long)g_lua_calls,
             (unsigned long long)(uintptr_t)g_hwnd.load(), g_evt_seq, (int)wn);
    return b;
}

static std::map<std::string, std::string> parse_query(const std::string& qs) {
    std::map<std::string, std::string> out;
    size_t pos = 0;
    while (pos < qs.size()) {
        size_t amp = qs.find('&', pos);
        std::string part = qs.substr(pos, amp == std::string::npos ? std::string::npos : amp - pos);
        size_t eq = part.find('=');
        std::string k = eq == std::string::npos ? part : part.substr(0, eq);
        std::string v = eq == std::string::npos ? "" : part.substr(eq + 1);
        // url-decode
        std::string dv;
        for (size_t i = 0; i < v.size(); ++i) {
            char c = v[i];
            if (c == '+') dv += ' ';
            else if (c == '%' && i + 2 < v.size() && isxdigit((unsigned char)v[i + 1]) && isxdigit((unsigned char)v[i + 2])) {
                char hx[3] = {v[i + 1], v[i + 2], 0};
                dv += (char)strtol(hx, nullptr, 16);
                i += 2;
            } else dv += c;
        }
        if (!k.empty()) out[k] = dv;
        if (amp == std::string::npos) break;
        pos = amp + 1;
    }
    return out;
}

static int query_int(const std::map<std::string, std::string>& q, const char* k, int def) {
    auto it = q.find(k);
    if (it == q.end() || it->second.empty()) return def;
    return atoi(it->second.c_str());
}

static std::string query_str(const std::map<std::string, std::string>& q, const char* k, const std::string& def) {
    auto it = q.find(k);
    return it == q.end() ? def : it->second;
}

static void handle_logs(const std::map<std::string, std::string>& q, std::string& out) {
    long long since = 0;
    auto si = q.find("since");
    if (si != q.end() && !si->second.empty()) since = atoll(si->second.c_str());
    if (since < 0) since = 0;
    int limit = clamp_int(query_int(q, "limit", 100), 1, 500);
    std::string level = query_str(q, "level");
    std::string event = query_str(q, "event");
    int min_lvl = LVL_DEBUG;
    if (level == "warn") min_lvl = LVL_WARN;
    else if (level == "error") min_lvl = LVL_ERROR;
    else if (level == "debug") min_lvl = LVL_DEBUG;

    std::vector<LogEntry> picked;
    long long next_seq = 0;
    long long oldest = 0;
    bool truncated = false;
    {
        std::lock_guard<std::mutex> lk(g_evt_mu);
        next_seq = g_evt_seq;
        if (!g_evt.empty()) oldest = g_evt.front().seq;
        if (!g_evt.empty() && since > 0 && since < oldest - 1) truncated = true;
        for (const auto& e : g_evt) {
            if (e.seq <= since) continue;
            if (e.level < min_lvl) continue;
            if (!event.empty() && e.event != event) continue;
            if ((int)picked.size() >= limit) { truncated = true; break; }
            picked.push_back(e);
        }
    }
    std::string s = "{\"ok\":true,\"next\":" + std::to_string(next_seq) + ",\"oldest\":" + std::to_string(oldest);
    s += ",\"count\":" + std::to_string(picked.size()) + ",\"truncated\":";
    s += truncated ? "true" : "false";
    s += ",\"logs\":[";
    for (size_t i = 0; i < picked.size(); ++i) {
        if (i) s += ",";
        s += log_entry_json(picked[i]);
    }
    s += "]}";
    out = s;
}

static void handle_lua(const std::string& body, std::string& out, int& status) {
    JVal j;
    if (!parse_json(body, j) || j.type != JVal::OBJ) {
        status = 400;
        out = make_error_json("request", "invalid json body");
        return;
    }
    std::string code = j.s("code");
    if (code.empty()) {
        status = 400;
        out = make_error_json("request", "missing code string");
        return;
    }
    if (code.size() > 512 * 1024) {
        status = 400;
        out = make_error_json("request", "code too large (max 512KB)");
        return;
    }
    std::string session = j.s("session");
    int timeout_ms = clamp_int(j.i("timeout_ms", 5000), 200, 120000);
    std::string detail = j.s("detail");
    unsigned long long t0 = GetTickCount64();
    ExecOutcome oc = exec_lua(code, session, timeout_ms);
    double el = (double)(GetTickCount64() - t0);
    record_event(oc.ok ? LVL_INFO : LVL_ERROR, "lua", oc.summary, code_digest(code), el);
    out = oc.json;
    // Append metadata (safe string surgery: ok and error responses are flat objects).
    if (out.size() >= 2 && out.back() == '}') {
        out.pop_back();
        char ex[256];
        if (detail == "full") {
            snprintf(ex, sizeof(ex), ",\"elapsed_ms\":%.1f,\"timeout_ms\":%d,\"hook\":%s,\"lua_mem_kb\":%lld",
                     el, timeout_ms, oc.hooked ? "true" : "false", oc.lua_mem_kb);
            out += ex;
            if (!oc.session.empty()) out += ",\"session\":\"" + json_escape(oc.session) + "\"";
            if (!oc.ok && oc.error_line > 0) out += ",\"error_line\":" + std::to_string(oc.error_line);
        } else {
            snprintf(ex, sizeof(ex), ",\"elapsed_ms\":%.1f", el);
            out += ex;
        }
        out += "}";
    }
}

static void handle_batch(const std::string& body, std::string& out, int& status) {
    JVal j;
    if (!parse_json(body, j) || j.type != JVal::OBJ) {
        status = 400;
        out = make_error_json("request", "invalid json body");
        return;
    }
    const JVal* items = j.get("items");
    if (!items || items->type != JVal::ARR || items->arr.empty()) {
        status = 400;
        out = make_error_json("request", "items must be a non-empty array");
        return;
    }
    if (items->arr.size() > 32) {
        status = 400;
        out = make_error_json("request", "too many items (max 32)");
        return;
    }
    std::string default_session = j.s("session");
    int default_timeout = clamp_int(j.i("timeout_ms", 5000), 200, 60000);
    struct Item {
        std::string code;
        std::string session;
        std::string label;
        int timeout_ms;
    };
    std::vector<Item> list;
    for (const auto& it : items->arr) {
        Item x;
        x.timeout_ms = default_timeout;
        if (it.type == JVal::STR) {
            x.code = it.str;
        } else if (it.type == JVal::OBJ) {
            x.code = it.s("code");
            x.session = it.s("session");
            x.label = it.s("label");
            x.timeout_ms = clamp_int(it.i("timeout_ms", default_timeout), 200, 60000);
        } else {
            continue;
        }
        if (x.session.empty()) x.session = default_session;
        if (x.code.empty()) continue;
        list.push_back(x);
    }
    if (list.empty()) {
        status = 400;
        out = make_error_json("request", "no runnable items");
        return;
    }
    unsigned long long t0 = GetTickCount64();
    std::string res = exec_on_ui([list, t0](lua_State* L) -> std::string {
        if (!L) return make_error_json("state", "no lua state captured yet");
        std::string body_out = ",\"count\":" + std::to_string(list.size()) + ",\"results\":[";
        bool all_ok = true;
        int ok_n = 0;
        for (size_t i = 0; i < list.size(); ++i) {
            unsigned long long t0 = GetTickCount64();
            ExecOutcome oc = run_lua_ex(L, list[i].code, list[i].session, list[i].timeout_ms);
            double el = (double)(GetTickCount64() - t0);
            record_event(oc.ok ? LVL_INFO : LVL_ERROR, "lua", oc.summary + " (batch)",
                         (list[i].label.empty() ? "" : ("[" + list[i].label + "] ")) + code_digest(list[i].code), el);
            if (!oc.ok) all_ok = false; else ++ok_n;
            if (i) body_out += ",";
            body_out += "{";
            if (!list[i].label.empty()) body_out += "\"label\":\"" + json_escape(list[i].label) + "\",";
            if (oc.json.size() >= 2 && oc.json.front() == '{' && oc.json.back() == '}') {
                body_out += oc.json.substr(1, oc.json.size() - 2);
            } else {
                body_out += "\"ok\":false,\"error\":\"bad exec result\"";
            }
            body_out += ",\"elapsed_ms\":" + num2(el);
            body_out += "}";
        }
        body_out += "]";
        char totals[128];
        snprintf(totals, sizeof(totals), ",\"ok_count\":%d,\"error_count\":%d,\"elapsed_ms\":%.1f",
                 ok_n, (int)list.size() - ok_n, (double)(GetTickCount64() - t0));
        return std::string("{\"ok\":") + (all_ok ? "true" : "false") + body_out + totals + "}";
    }, default_timeout * (int)list.size() + 3000);
    out = res;
}

static void handle_session_reset(const std::string& body, std::string& out, int& status) {
    JVal j;
    if (!parse_json(body, j) || j.type != JVal::OBJ) {
        status = 400;
        out = make_error_json("request", "invalid json body");
        return;
    }
    std::string name = j.s("session");
    bool all = j.flag("all", false);
    if (!all && name.empty()) {
        status = 400;
        out = make_error_json("request", "provide session name or all=true");
        return;
    }
    if (!all && !valid_session_name(name)) {
        status = 400;
        out = make_error_json("request", "invalid session name");
        return;
    }
    std::string res = exec_on_ui([name, all](lua_State* L) -> std::string {
        if (!L) return make_error_json("state", "no lua state captured yet");
        if (!p_lua_getfield || !p_lua_setfield || !p_lua_createtable || !p_lua_pushstring || !p_lua_pushnil) {
            return make_error_json("session", "lua session api not available");
        }
        int top = p_lua_gettop(L);
        p_lua_getfield(L, LUA_REGISTRYINDEX, "__MW_SESSIONS");  // at top+1
        if (p_lua_type(L, -1) != LUA_TTABLE) {
            p_lua_settop(L, top);
            return "{\"ok\":true,\"cleared\":false,\"note\":\"no sessions exist\"}";
        }
        int sess_idx = top + 1;  // absolute
        bool cleared = false;
        if (all) {
            p_lua_settop(L, top);
            p_lua_createtable(L, 0, 4);
            p_lua_pushvalue(L, -1);
            p_lua_setfield(L, LUA_REGISTRYINDEX, "__MW_SESSIONS");
            cleared = true;
        } else if (p_lua_settable) {
            p_lua_getfield(L, sess_idx, name.c_str());
            cleared = p_lua_type(L, -1) == LUA_TTABLE;
            p_lua_settop(L, sess_idx);                    // pop value, keep sessions
            if (cleared) {
                p_lua_pushstring(L, name.c_str());        // key
                p_lua_pushnil(L);                         // value
                p_lua_settable(L, sess_idx);              // sessions[name] = nil
            }
        }
        p_lua_settop(L, top);
        return std::string("{\"ok\":true,\"cleared\":") + (cleared ? "true" : "false") + "}";
    }, 3000);
    out = res;
}

// ---------------------------------------------------------------------------
// /config (v2.4): runtime feature switches. GET returns the live map; POST
// {"features":{...},"persist":true} applies and persists to the sidecar file
// so the flags survive game/bridge restarts.
static void handle_config(const std::string& method, const std::string& body, std::string& out, int& status) {
    if (method == "POST") {
        JVal j;
        if (!parse_json(body, j) || j.type != JVal::OBJ) {
            status = 400;
            out = make_error_json("request", "invalid json body");
            return;
        }
        const JVal* feats = j.get("features");
        if (!feats || feats->type != JVal::OBJ || feats->obj.empty()) {
            status = 400;
            out = make_error_json("request", "missing features object");
            return;
        }
        std::string applied;
        {
            std::lock_guard<std::mutex> lk(g_feat_mu);
            for (const auto& kv : feats->obj) {
                bool on;
                if (kv.second.type == JVal::BOOL) on = kv.second.b;
                else if (kv.second.type == JVal::NUM) on = kv.second.num != 0;
                else continue;
                if (g_features.find(kv.first) == g_features.end()) continue;  // unknown -> ignore
                g_features[kv.first] = on;
                if (!applied.empty()) applied += ",";
                applied += "\"" + kv.first + "\":" + (on ? "true" : "false");
            }
            persist_features_locked();
        }
        record_event(LVL_INFO, "config", "features updated via POST /config: {" + applied + "}");
    }
    std::string feats;
    {
        std::lock_guard<std::mutex> lk(g_feat_mu);
        features_json_locked(feats);
    }
    out = std::string("{\"ok\":true,\"version\":\"") + BRIDGE_VERSION + "\",\"features\":";
    out += feats;
    out += ",\"persist_file\":" + path_json_utf8(g_features_path);
    out += ",\"always_on\":[\"/health\",\"/state\",\"/capabilities\"]";
    out += "}";
}

static void handle_log_post(const std::string& body, std::string& out, int& status) {
    JVal j;
    if (!parse_json(body, j) || j.type != JVal::OBJ) {
        status = 400;
        out = make_error_json("request", "invalid json body");
        return;
    }
    std::string lvl = j.s("level", "info");
    int l = lvl == "error" ? LVL_ERROR : lvl == "warn" ? LVL_WARN : lvl == "debug" ? LVL_DEBUG : LVL_INFO;
    std::string ev = j.s("event", "note");
    std::string msg = j.s("msg");
    std::string det = j.s("detail");
    if (ev.empty()) ev = "note";
    if (ev.size() > 64) ev.resize(64);
    if (msg.size() > 4000) msg.resize(4000);
    if (det.size() > 8000) det.resize(8000);
    long long seq = record_event(l, ev, msg, det);
    out = "{\"ok\":true,\"seq\":" + std::to_string(seq) + "}";
}

static void handle_api(const std::map<std::string, std::string>& q, std::string& out, int& status) {
    std::string path = query_str(q, "path", "_G");
    std::string prefix = query_str(q, "prefix");
    int depth = clamp_int(query_int(q, "depth", 1), 0, 3);
    int limit = clamp_int(query_int(q, "limit", 200), 1, 1000);
    std::vector<std::string> segs;
    if (!valid_api_path(path, segs)) {
        status = 400;
        out = make_error_json("request", "invalid path (use dotted identifiers like _G or World)");
        return;
    }
    std::string raw_base = join_dot(segs);
    // _G itself is the root: report members as "print", "World", ... instead of "_G.print".
    std::string base = (raw_base == "_G") ? std::string() : raw_base;
    unsigned long long t0 = GetTickCount64();
    std::string res = exec_on_ui([segs, base, prefix, depth, limit](lua_State* L) -> std::string {
        return api_enum(L, segs, base, prefix, depth, limit);
    }, 4000);
    record_event(LVL_INFO, "api", "path=" + raw_base + " depth=" + std::to_string(depth) + " prefix=" + prefix, "",
                 (double)(GetTickCount64() - t0));
    out = res;
}

static const size_t MAX_HEADER_BYTES = 64 * 1024;
static const size_t MAX_BODY_BYTES = 4 * 1024 * 1024;

static void handle_client(SOCKET s) {
    std::string raw;
    char buf[8192];
    size_t header_end = std::string::npos;
    while (raw.size() < MAX_HEADER_BYTES) {
        int n = recv(s, buf, sizeof(buf), 0);
        if (n <= 0) break;
        raw.append(buf, n);
        header_end = raw.find("\r\n\r\n");
        if (header_end != std::string::npos) break;
    }
    if (header_end == std::string::npos) {
        send_json(s, "{\"ok\":false,\"error\":\"bad request\"}", 400);
        return;
    }
    std::string head = raw.substr(0, header_end);
    std::string body = raw.substr(header_end + 4);

    size_t eol = head.find("\r\n");
    std::string reqline = head.substr(0, eol == std::string::npos ? head.size() : eol);
    std::string method, target;
    {
        size_t sp1 = reqline.find(' ');
        size_t sp2 = reqline.find(' ', sp1 == std::string::npos ? 0 : sp1 + 1);
        if (sp1 != std::string::npos) {
            method = reqline.substr(0, sp1);
            target = reqline.substr(sp1 + 1, sp2 == std::string::npos ? std::string::npos : sp2 - sp1 - 1);
        }
    }
    std::string path = target, qs;
    size_t q = target.find('?');
    if (q != std::string::npos) {
        path = target.substr(0, q);
        qs = target.substr(q + 1);
    }
    std::map<std::string, std::string> query = parse_query(qs);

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
    if (content_len > MAX_BODY_BYTES) {
        send_json(s, "{\"ok\":false,\"error\":\"payload too large (max 4 MiB)\"}", 413);
        return;
    }
    // Authenticate before reading any body so unauthenticated local peers cannot make us allocate/read.
    if (!g_token.empty() && token_hdr != g_token) {
        g_req_count++;
        send_json(s, "{\"ok\":false,\"error\":\"unauthorized\"}", 401);
        return;
    }
    if (content_len > body.size()) {
        size_t need = content_len - body.size();
        body.reserve(content_len);
        while (body.size() < content_len) {
            int n = recv(s, buf, (int)(need > sizeof(buf) ? sizeof(buf) : need), 0);
            if (n <= 0) break;
            body.append(buf, n);
            need -= (size_t)n;
        }
    }
    g_req_count++;

    // v2.4 runtime feature guard: controllable endpoint groups can be toggled via /config.
    std::string feat_req;
    if (path == "/lua") feat_req = "lua";
    else if (path == "/batch") feat_req = "batch";
    else if (path == "/wait") feat_req = "wait";
    else if (path == "/watch" || path == "/unwatch") feat_req = "watch";
    else if (path == "/stream") feat_req = "stream";
    else if (path == "/logs" || path == "/logs/clear" || path == "/log") feat_req = "logs";
    else if (path == "/api") feat_req = "api";
    else if (path == "/modules") feat_req = "modules";
    else if (path == "/rtti") feat_req = "rtti";
    else if (path == "/objects") feat_req = "objects";
    else if (path == "/probe") feat_req = "probe";
    else if (path == "/callv") feat_req = "callv";
    else if (path == "/block_write") feat_req = "block_write";
    else if (path == "/session/reset") feat_req = "session";
    else if (path == "/config") feat_req = "config";
    if (!feat_req.empty() && !feat_enabled(feat_req)) {
        send_json(s, feature_guard_json(feat_req), 403);
        return;
    }

    std::string out;
    int status = 200;
    if (method == "GET" && path == "/health") {
        out = health_json();
    } else if (method == "GET" && path == "/state") {
        out = state_json();
    } else if (method == "GET" && path == "/modules") {
        out = list_modules_json();
    } else if (method == "GET" && path == "/rtti") {
        out = rtti_json(query_str(query, "name"), query_str(query, "module"));
    } else if (method == "GET" && path == "/objects") {
        int rb = atoi(query_str(query, "read").c_str());
        int mr = atoi(query_str(query, "max").c_str());
        unsigned long long sm = strtoull(query_str(query, "scan_mb").c_str(), nullptr, 10);
        if (rb <= 0) rb = 64;
        if (mr <= 0) mr = 20;
        if (!sm) sm = 4096;
        out = objects_json(query_str(query, "name"), rb, mr, sm, query_str(query, "module"));
    } else if (method == "GET" && path == "/probe") {
        int rb = atoi(query_str(query, "read").c_str());
        if (rb <= 0) rb = 64;
        out = probe_json(query_str(query, "addr"), rb);
    } else if (method == "GET" && path == "/callv") {
        int slotn = atoi(query_str(query, "slot").c_str());
        out = callv_json(query_str(query, "obj"), query_str(query, "func"),
                         query_str(query, "name"), slotn,
                         query_str(query, "arg1"), query_str(query, "arg2"), query_str(query, "arg3"),
                         query_str(query, "arg4"), query_str(query, "arg5"),
                         query_str(query, "coord"));
    } else if (method == "GET" && path == "/capabilities") {
        out = capabilities_json();
    } else if (method == "GET" && path == "/slot_policy") {
        out = slot_policy_json();
    } else if (method == "GET" && path == "/logs") {
        handle_logs(query, out);
    } else if (method == "GET" && path == "/stream") {
        handle_stream(query, out);
    } else if (method == "GET" && path == "/watch") {
        out = watch_list_json();
    } else if (method == "GET" && path == "/api") {
        handle_api(query, out, status);
    } else if (method == "POST" && path == "/lua") {
        handle_lua(body, out, status);
    } else if (method == "POST" && path == "/batch") {
        handle_batch(body, out, status);
    } else if (method == "POST" && path == "/block_write") {
        handle_block_write(body, out, status);
    } else if (method == "POST" && path == "/watch") {
        handle_watch_post(body, out, status);
    } else if (method == "POST" && path == "/unwatch") {
        handle_unwatch(body, out, status);
    } else if (method == "POST" && path == "/wait") {
        handle_wait(body, out, status);
    } else if (method == "POST" && path == "/log") {
        handle_log_post(body, out, status);
    } else if (method == "POST" && path == "/session/reset") {
        handle_session_reset(body, out, status);
    } else if (method == "POST" && path == "/logs/clear") {
        {
            std::lock_guard<std::mutex> lk(g_evt_mu);
            g_evt.clear();
            g_evt_seq = 0;
        }
        out = "{\"ok\":true}";
        record_event(LVL_INFO, "logs", "log ring cleared by client");
    } else if (path == "/config") {
        handle_config(method, body, out, status);
    } else {
        status = 404;
        out = "{\"ok\":false,\"error\":\"not found\"}";
    }
    send_json(s, out, status);
}

static DWORD WINAPI client_thread(LPVOID param) {
    SOCKET c = (SOCKET)(uintptr_t)param;
    DWORD tmo = 15000;
    setsockopt(c, SOL_SOCKET, SO_RCVTIMEO, (const char*)&tmo, sizeof(tmo));
    setsockopt(c, SOL_SOCKET, SO_SNDTIMEO, (const char*)&tmo, sizeof(tmo));
    handle_client(c);
    closesocket(c);
    g_active_conns.fetch_sub(1);
    return 0;
}

static DWORD WINAPI server_thread(LPVOID) {
    WSADATA wsa;
    if (WSAStartup(MAKEWORD(2, 2), &wsa) != 0) { record_event(LVL_ERROR, "net", "WSAStartup failed"); return 0; }
    SOCKET srv = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (srv == INVALID_SOCKET) { record_event(LVL_ERROR, "net", "socket failed"); WSACleanup(); return 0; }
    int opt = 1;
    setsockopt(srv, SOL_SOCKET, SO_REUSEADDR, (const char*)&opt, sizeof(opt));
    sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons(g_port);
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    if (bind(srv, (sockaddr*)&addr, sizeof(addr)) != 0) {
        record_event(LVL_ERROR, "net", "bind 127.0.0.1 failed err=" + std::to_string((unsigned long)WSAGetLastError()) + " port=" + std::to_string((unsigned)g_port));
        closesocket(srv);
        WSACleanup();
        return 0;
    }
    if (listen(srv, 32) != 0) { record_event(LVL_ERROR, "net", "listen failed"); closesocket(srv); WSACleanup(); return 0; }
    record_event(LVL_INFO, "net", "http listening on 127.0.0.1:" + std::to_string((unsigned)g_port));
    for (;;) {
        SOCKET c = accept(srv, nullptr, nullptr);
        if (c == INVALID_SOCKET) { Sleep(10); continue; }
        if (g_active_conns.load() >= MAX_ACTIVE_CONNS) {
            send_json(c, "{\"ok\":false,\"error\":\"too many concurrent connections\"}", 503);
            closesocket(c);
            continue;
        }
        g_active_conns.fetch_add(1);
        HANDLE th = CreateThread(nullptr, 0, client_thread, (LPVOID)(uintptr_t)c, 0, nullptr);
        if (th) CloseHandle(th);
        else { handle_client(c); closesocket(c); g_active_conns.fetch_sub(1); }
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
    FILE* f = open_file_any(cfg, L"rb", "rb");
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
    std::string tok, lpth;
    if (json_string_field(data, "token", tok) && !tok.empty()) {
        g_token = tok;
    }
    if (json_string_field(data, "log", lpth) && !lpth.empty()) {
        lstrcpynA(g_log_path, lpth.c_str(), MAX_PATH);
    }
    // Sidecar feature flags (v2.4): <dir of main config>/native_bridge_features.json.
    // Loaded at startup so toggled features survive game/bridge restarts; path is kept
    // even when the file does not exist yet so POST /config can persist later.
    {
        char dir[MAX_PATH] = {0};
        lstrcpynA(dir, cfg, MAX_PATH);
        char* slash = strrchr(dir, '\\');
        if (slash) { *slash = 0; snprintf(g_features_path, sizeof(g_features_path), "%s\\native_bridge_features.json", dir); }
        else lstrcpynA(g_features_path, "native_bridge_features.json", MAX_PATH);
        FILE* ff = open_file_any(g_features_path, L"rb", "rb");
        if (ff) {
            std::string fdata;
            fseek(ff, 0, SEEK_END);
            long fsz = ftell(ff);
            fseek(ff, 0, SEEK_SET);
            if (fsz > 0 && fsz < 65536) { fdata.resize((size_t)fsz); fread(&fdata[0], 1, (size_t)fsz, ff); }
            fclose(ff);
            apply_features_json(fdata);
        }
    }
    return true;
}

// Retries hook installation while lua51.dll is not yet loaded or no lua_State has been captured,
// so injection works without any external trigger (no 7800 dependency for state capture).
static DWORD WINAPI watch_thread(LPVOID) {
    for (int i = 0; i < 600; ++i) {
        if (g_L.load()) return 0;
        Sleep(500);
        if (!g_L.load()) install_hooks();
    }
    if (!g_L.load()) record_event(LVL_WARN, "capture", "lua_State not captured after 5 minutes; game did not execute lua?");
    return 0;
}

static DWORD WINAPI init_thread(LPVOID) {
    read_config();
    g_started_ms = GetTickCount64();
    record_event(LVL_INFO, "bridge", std::string("mw_bridge v") + BRIDGE_VERSION + " loaded pid=" + std::to_string((unsigned long)GetCurrentProcessId()) +
                                   " port=" + std::to_string((unsigned)g_port));
    install_hooks();
    setup_window_hook();
    if (!g_L.load()) {
        HANDLE wt = CreateThread(nullptr, 0, watch_thread, nullptr, 0, nullptr);
        if (wt) CloseHandle(wt);
    }
    ensure_default_watch();
    {
        HANDLE st = CreateThread(nullptr, 0, state_watch_thread, nullptr, 0, nullptr);
        if (st) CloseHandle(st);
    }
    server_thread(nullptr);
    return 0;
}

// Export for LoadLibrary fallback probes / Windows hook-based injection (kept for compatibility).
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
