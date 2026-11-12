/* Minimal x64 Win32 launcher. No CRT, CLR, shell expansion or device access.
 * Win32 ABI declarations kept local so LLVM can build without a Windows SDK. */
typedef unsigned short WCHAR;
typedef unsigned long DWORD;
typedef int BOOL;
typedef void *HANDLE;
typedef struct { DWORD size; void *descriptor; BOOL inherit; } SECURITY_ATTRIBUTES;
typedef struct {
    DWORD size; WCHAR *reserved, *desktop, *title;
    DWORD x, y, width, height, chars_x, chars_y, fill, flags;
    unsigned short show, reserved_size;
    void *reserved_bytes;
    HANDLE input, output, error;
} STARTUPINFOW;
typedef struct { HANDLE process, thread; DWORD pid, tid; } PROCESS_INFORMATION;
#define API __declspec(dllimport)
API DWORD GetModuleFileNameW(HANDLE, WCHAR *, DWORD);
API WCHAR *GetCommandLineW(void);
API DWORD GetSystemDirectoryW(WCHAR *, DWORD);
API DWORD GetEnvironmentVariableW(const WCHAR *, WCHAR *, DWORD);
API BOOL SetEnvironmentVariableW(const WCHAR *, const WCHAR *);
API DWORD GetFileAttributesW(const WCHAR *);
API long BCryptOpenAlgorithmProvider(HANDLE *, const WCHAR *, const WCHAR *, DWORD);
API long BCryptCreateHash(HANDLE, HANDLE *, void *, DWORD, void *, DWORD, DWORD);
API long BCryptHashData(HANDLE, void *, DWORD, DWORD);
API long BCryptFinishHash(HANDLE, void *, DWORD, DWORD);
API long BCryptDestroyHash(HANDLE);
API long BCryptCloseAlgorithmProvider(HANDLE, DWORD);
API BOOL CreateDirectoryW(const WCHAR *, SECURITY_ATTRIBUTES *);
API HANDLE CreateFileW(const WCHAR *, DWORD, DWORD, SECURITY_ATTRIBUTES *, DWORD, DWORD, HANDLE);
API BOOL CreateProcessW(const WCHAR *, WCHAR *, void *, void *, BOOL, DWORD, void *, const WCHAR *, STARTUPINFOW *, PROCESS_INFORMATION *);
API DWORD WaitForSingleObject(HANDLE, DWORD);
API BOOL GetExitCodeProcess(HANDLE, DWORD *);
API BOOL CloseHandle(HANDLE);
API DWORD GetLastError(void);
API DWORD GetFileSize(HANDLE, DWORD *);
API DWORD SetFilePointer(HANDLE, long, long *, DWORD);
API BOOL ReadFile(HANDLE, void *, DWORD, DWORD *, void *);
API int MultiByteToWideChar(unsigned int, DWORD, const char *, int, WCHAR *, int);
API void ExitProcess(DWORD);
API int MessageBoxW(HANDLE, const WCHAR *, const WCHAR *, unsigned int);

#define CAP 32768
#define W(s) ((const WCHAR *)L##s)
static WCHAR root[CAP], shell[CAP], command[CAP], log_path[CAP], message[CAP];
static BOOL quiet;
static BOOL child_failed;
static char error_bytes[4096];
static WCHAR error_text[4096];
static WCHAR runtime_path[CAP], hash_path[CAP], digest_text[65];
static unsigned char hash_buffer[4096];
static DWORD length(const WCHAR *s) { DWORD n = 0; while (s[n]) ++n; return n; }
static BOOL append(WCHAR *target, const WCHAR *s) {
    DWORD a = length(target), b = length(s);
    if (a + b >= CAP) return 0;
    for (DWORD i = 0; i <= b; ++i) target[a+i] = s[i];
    return 1;
}
static BOOL contains(const WCHAR *s, const WCHAR *needle) {
    for (; *s; ++s) { DWORD i = 0; while (needle[i] && s[i] == needle[i]) ++i; if (!needle[i]) return 1; }
    return 0;
}
static void number(WCHAR *out, DWORD value) {
    WCHAR digits[10]; DWORD n = 0;
    do { digits[n++] = (WCHAR)('0' + value % 10); value /= 10; } while (value);
    DWORD pos = length(out); while (n) out[pos++] = digits[--n]; out[pos] = 0;
}
static BOOL prepared_python(void) {
    HANDLE algorithm = 0, hash = 0;
    unsigned char digest[32]; DWORD count;
    append(hash_path, root);
    if (!append(hash_path, W("\\tools\\desktop-requirements.lock"))) return 0;
    HANDLE file = CreateFileW(hash_path, 0x80000000, 1, 0, 3, 0x80, 0);
    if (file == (HANDLE)(long long)-1) return 0;
    BOOL ok = BCryptOpenAlgorithmProvider(&algorithm, W("SHA256"), 0, 0) == 0;
    if (ok) ok = BCryptCreateHash(algorithm, &hash, 0, 0, 0, 0, 0) == 0;
    while (ok) {
        if (!ReadFile(file, hash_buffer, sizeof(hash_buffer), &count, 0)) { ok = 0; break; }
        if (!count) break;
        ok = BCryptHashData(hash, hash_buffer, count, 0) == 0;
    }
    if (ok) ok = BCryptFinishHash(hash, digest, 32, 0) == 0;
    CloseHandle(file);
    if (hash) BCryptDestroyHash(hash);
    if (algorithm) BCryptCloseAlgorithmProvider(algorithm, 0);
    if (!ok) return 0;
    const WCHAR *hex = W("0123456789abcdef");
    for (DWORD i=0; i<32; ++i) { digest_text[2*i]=hex[digest[i]>>4]; digest_text[2*i+1]=hex[digest[i]&15]; }
    DWORD n = GetEnvironmentVariableW(W("LOCALAPPDATA"), runtime_path, CAP);
    if (!n || n>=CAP || !append(runtime_path,W("\\PerfCollect\\runtimes\\desktop-py312-"))) return 0;
    DWORD prefix=length(runtime_path);
    if (prefix+12>=CAP) return 0;
    for (DWORD i=0;i<12;++i) runtime_path[prefix+i]=digest_text[i];
    runtime_path[prefix+12]=0;
    hash_path[0]=0;
    append(hash_path,runtime_path);
    if (!append(hash_path,W("\\ready.sha256"))) return 0;
    file=CreateFileW(hash_path,0x80000000,1,0,3,0x80,0);
    if (file==(HANDLE)(long long)-1) return 0;
    ok=ReadFile(file,hash_buffer,65,&count,0) && count==64;
    CloseHandle(file);
    for(DWORD i=0;ok && i<64;++i) ok=hash_buffer[i]==digest_text[i];
    if (!ok || !append(runtime_path,W("\\Scripts\\pythonw.exe"))) return 0;
    DWORD attributes=GetFileAttributesW(runtime_path);
    return attributes!=0xffffffff && !(attributes&0x10);
}
static void fail(BOOL diagnose, DWORD error) {
    if (!diagnose && !quiet) {
        append(message, W("PerfCollect startup failed. Code: ")); number(message, error);
        append(message, W("\nDiagnostic log:\n")); append(message, log_path);
        if (child_failed) {
            HANDLE file = CreateFileW(log_path, 0x80000000, 3, 0, 3, 0x80, 0);
            if (file != (HANDLE)(long long)-1) {
                DWORD size = GetFileSize(file, 0), count = 0;
                if (size != 0xffffffff && size > sizeof(error_bytes)) SetFilePointer(file, -(long)sizeof(error_bytes), 0, 2);
                if (ReadFile(file, error_bytes, sizeof(error_bytes), &count, 0) && count) {
                    int chars = MultiByteToWideChar(65001, 0, error_bytes, (int)count, error_text, 4095);
                    error_text[chars] = 0;
                    append(message, W("\n\n")); append(message, error_text);
                }
                CloseHandle(file);
            }
        }
        MessageBoxW(0, message, W("PerfCollect"), 0x10);
    }
    ExitProcess(error ? error : 1);
}

void entry(void) {
    WCHAR quiet_value[2];
    quiet = GetEnvironmentVariableW(W("PERFCOLLECT_LAUNCHER_QUIET"), quiet_value, 2) == 1 && quiet_value[0] == '1';
    BOOL diagnose = contains(GetCommandLineW(), W("--diagnose"));
    DWORD n = GetModuleFileNameW(0, root, CAP);
    if (!n || n >= CAP) fail(diagnose, 206);
    while (n && root[n-1] != '\\') --n;
    if (!n) fail(diagnose, 3);
    root[n-1] = 0;
    if (diagnose) {
        append(log_path, root); append(log_path, W("\\docs-local"));
    } else {
        n = GetEnvironmentVariableW(W("LOCALAPPDATA"), log_path, CAP);
        if (!n || n >= CAP) fail(diagnose, 203);
        append(log_path, W("\\PerfCollect")); CreateDirectoryW(log_path, 0);
        append(log_path, W("\\desktop"));
    }
    CreateDirectoryW(log_path, 0);
    append(log_path, diagnose ? W("\\desktop-launcher-diagnostic.log") : W("\\launcher-process.log"));
    SECURITY_ATTRIBUTES security = {sizeof(security), 0, 1};
    HANDLE log = CreateFileW(log_path, 0x40000000, 3, &security, 2, 0x80, 0);
    if (log == (HANDLE)(long long)-1) fail(diagnose, GetLastError());
    BOOL fast = !diagnose && !contains(GetCommandLineW(), W("--prepare")) && prepared_python();
    if (fast) {
        append(shell,runtime_path);
        if (!append(command,W("\"")) || !append(command,shell) ||
            !append(command,W("\" collector/desktop.py"))) fail(diagnose,206);
        SetEnvironmentVariableW(W("PYTHONUTF8"),W("1"));
        SetEnvironmentVariableW(W("PYTHONIOENCODING"),W("utf-8"));
    } else {
        n = GetSystemDirectoryW(shell, CAP);
        if (!n || n >= CAP || !append(shell, W("\\WindowsPowerShell\\v1.0\\powershell.exe"))) fail(diagnose, 206);
        if (!append(command, W("\"")) || !append(command, shell) ||
        !append(command, W("\" -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File \"")) ||
        !append(command, root) || !append(command, W("\\tools\\start_desktop.ps1\"")) ||
        (diagnose && !append(command, W(" -Diagnose")))) fail(diagnose, 206);
    }
    STARTUPINFOW startup = {0}; PROCESS_INFORMATION process = {0};
    startup.size = sizeof(startup); startup.flags = fast ? 0x100 : 0x101;
    startup.output = log; startup.error = log;
    if (!CreateProcessW(shell, command, 0, 0, 1, 0x08000000, 0, root, &startup, &process)) {
        DWORD error = GetLastError(); CloseHandle(log); fail(diagnose, error);
    }
    CloseHandle(process.thread); CloseHandle(log);
    WaitForSingleObject(process.process, 0xffffffff);
    DWORD result = 1; GetExitCodeProcess(process.process, &result); CloseHandle(process.process);
    if (result) { child_failed = 1; fail(diagnose, result); }
    ExitProcess(0);
}
