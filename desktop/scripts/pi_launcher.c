/* Windows 启动器：让 Python subprocess 能直接拉起内嵌的 pi.exe。
 * 布局：runtime/pi/pi.exe 与 runtime/node/node.exe、runtime/pi/node_modules/...
 */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void dirname_inplace(char *path) {
    char *slash = strrchr(path, '\\');
    char *slash2 = strrchr(path, '/');
    if (slash2 && (!slash || slash2 > slash)) slash = slash2;
    if (slash) *slash = '\0';
}

int main(int argc, char **argv) {
    char exe[MAX_PATH];
    char pi_dir[MAX_PATH];
    char node[MAX_PATH];
    char cli[MAX_PATH];
    char cmdline[32768];
    STARTUPINFOA si;
    PROCESS_INFORMATION pi;
    DWORD code = 1;
    int i;

    if (!GetModuleFileNameA(NULL, exe, MAX_PATH)) return 1;
    strncpy(pi_dir, exe, MAX_PATH - 1);
    pi_dir[MAX_PATH - 1] = '\0';
    dirname_inplace(pi_dir);

    snprintf(node, MAX_PATH, "%s\\..\\node\\node.exe", pi_dir);
    snprintf(cli, MAX_PATH, "%s\\node_modules\\@earendil-works\\pi-coding-agent\\dist\\bundle\\cli.js", pi_dir);

    /* "node.exe" "cli.js" args... */
    snprintf(cmdline, sizeof(cmdline), "\"%s\" \"%s\"", node, cli);
    for (i = 1; i < argc; i++) {
        size_t used = strlen(cmdline);
        snprintf(cmdline + used, sizeof(cmdline) - used, " \"%s\"", argv[i]);
    }

    ZeroMemory(&si, sizeof(si));
    si.cb = sizeof(si);
    ZeroMemory(&pi, sizeof(pi));
    if (!CreateProcessA(node, cmdline, NULL, NULL, TRUE, 0, NULL, NULL, &si, &pi)) {
        fprintf(stderr, "failed to start bundled node/pi (%lu)\n", GetLastError());
        return 1;
    }
    WaitForSingleObject(pi.hProcess, INFINITE);
    GetExitCodeProcess(pi.hProcess, &code);
    CloseHandle(pi.hProcess);
    CloseHandle(pi.hThread);
    return (int)code;
}
